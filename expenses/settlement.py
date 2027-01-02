"""Dual-leg transfer settlement, credit-card bill pairing, and feed leg collapsing."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import CardStatement, Expense, ExpenseCategory, StatementLine
from .parsing import brand_category, is_cc_bill_payment

if TYPE_CHECKING:
    from tracker.models import AccountGroup

SETTLE_WINDOW_DAYS = 5
EXACT_AMOUNT_TOLERANCE = Decimal('1.00')
CC_CASHBACK_MAX = Decimal('500.00')
CC_CASHBACK_MIN_CAP = Decimal('50.00')
CC_CASHBACK_RATIO = Decimal('0.05')
CC_NON_EXPLICIT_CASHBACK_MAX = Decimal('250.00')
CC_NON_EXPLICIT_CASHBACK_RATIO = Decimal('0.03')
CC_FEE_MAX = Decimal('25.00')

TRANSFER_CATEGORY_NAMES: tuple[str, ...] = ('Credit Card Payment', 'Transfers')
NON_RETAIL_CATEGORIES = frozenset({'Credit Card Payment', 'Transfers', 'Investments'})
NON_EXPLICIT_CC_CHANNELS = frozenset({'UPI', 'IMPS', 'NETBANKING', 'AUTO_DEBIT', 'OTHER'})

_COLLAPSE_WINDOW_DAYS = SETTLE_WINDOW_DAYS
_EXACT_TOLERANCE = EXACT_AMOUNT_TOLERANCE


def is_transfer_category(cat: ExpenseCategory | None) -> bool:
    """Return True when *cat* is a TRANSFER kind or protected transfer/CC-payment category."""
    return cat is not None and (cat.kind == 'TRANSFER' or cat.name in TRANSFER_CATEGORY_NAMES)


def transfer_category_q() -> Q:
    """ORM Q matching expenses filed under a transfer or credit-card-payment category."""
    return Q(category__kind='TRANSFER') | Q(category__name__in=TRANSFER_CATEGORY_NAMES)


def cc_cashback_cap(credit_amount: Decimal) -> Decimal:
    """Maximum plausible cashback/reward delta between a CC credit and the bank debit that paid it."""
    pct_cap = (credit_amount * CC_CASHBACK_RATIO).quantize(Decimal('0.01'))
    return min(CC_CASHBACK_MAX, max(CC_CASHBACK_MIN_CAP, pct_cap))


def is_card_refund_credit(credit: Expense) -> bool:
    """Return True when a CREDIT row is a merchant refund/cashback rather than a transfer or CC bill payment."""
    from .categories import has_refund_credit_cue

    if credit.refund_of_id is not None:
        return True
    is_explicit_cc = is_cc_bill_payment(
        credit.merchant_raw, credit.merchant, credit.merchant_key, credit.email_subject,
    )
    is_card = bool(credit.payment_source and credit.payment_source.kind == 'CREDIT_CARD')
    if credit.category_id and credit.category and credit.category.kind == 'INCOME':
        if credit.category_source == 'USER':
            return True
        if is_card and not is_explicit_cc:
            return True
    if (
        has_refund_credit_cue(
            credit.merchant, credit.merchant_raw, credit.email_subject, credit.notes,
            include_rewards=True,
        )
        and not is_explicit_cc
    ):
        return True
    if not is_explicit_cc:
        bcat = brand_category(credit.merchant_key, f'{credit.merchant} {credit.merchant_raw}')
        if bcat and bcat not in NON_RETAIL_CATEGORIES:
            return True
    return False


def is_strong_cc_expense(expense: Expense) -> bool:
    """Return True when an expense carries an explicit credit-card bill payment signal."""
    return (
        is_cc_bill_payment(
            expense.merchant_raw, expense.merchant, expense.merchant_key, expense.email_subject,
        )
        or (bool(expense.category_id) and expense.category is not None and expense.category.name == 'Credit Card Payment')
    )


def is_known_retail_merchant(expense: Expense) -> bool:
    """Return True if an expense's merchant matches a known non-transfer, non-investment retail brand."""
    if is_strong_cc_expense(expense):
        return False
    bcat = brand_category(expense.merchant_key, f'{expense.merchant} {expense.merchant_raw}')
    return bool(bcat and bcat not in NON_RETAIL_CATEGORIES)


def is_card_payment_credit(credit: Expense) -> bool:
    """Return True when a CREDIT row represents a credit card bill payment (excluding merchant refunds)."""
    if credit.direction != 'CREDIT' or is_card_refund_credit(credit):
        return False
    return bool(
        (credit.payment_source and credit.payment_source.kind == 'CREDIT_CARD')
        or credit.merchant == 'Credit Card Bill Payment'
        or (credit.category_id and credit.category is not None and credit.category.name == 'Credit Card Payment')
        or is_cc_bill_payment(
            credit.merchant_raw, credit.merchant, credit.merchant_key, credit.email_subject,
        )
    )


def _is_excluded_atm_or_cash_park(debit: Expense, *, strong_cc: bool | None = None) -> bool:
    """Exclude Cash Park lots and ATM withdrawals from transfer/CC-bill debit pairing.

    Cash Park lots are always excluded so cash pool withdrawals never collide with bank credits.
    Non-Cash-Park ATM debits are excluded unless explicitly carrying a strong CC-bill signal
    or manually tagged by the user under a transfer category.
    """
    if getattr(debit, 'is_cash_park', False):
        return True
    if debit.channel != 'ATM':
        return False
    if strong_cc is None:
        strong_cc = is_strong_cc_expense(debit)
    if strong_cc:
        return False
    return not (debit.category_source == 'USER' and is_transfer_category(debit.category))


def is_cc_bill_debit_eligible(debit: Expense, *, strong_cc: bool | None = None) -> bool:
    """Return True if *debit* may pair with a transfer/CC-payment credit without swallowing user SPEND or ATM cash."""
    if debit.direction != 'DEBIT':
        return False
    if strong_cc is None:
        strong_cc = is_strong_cc_expense(debit)
    if _is_excluded_atm_or_cash_park(debit, strong_cc=strong_cc):
        return False
    if debit.category_source == 'USER' and debit.category_id and debit.category is not None and debit.category.kind != 'TRANSFER':
        return False
    is_user_transfer = bool(
        debit.category_source == 'USER' and debit.category_id and debit.category is not None and debit.category.kind == 'TRANSFER'
    )
    return not (
        debit.payment_source
        and debit.payment_source.kind == 'CREDIT_CARD'
        and not (is_user_transfer or (debit.channel == 'UPI' and strong_cc))
    )


def match_cc_bill_delta(
    debit_amt: Decimal,
    credit_amt: Decimal,
    *,
    gap_days: int,
    strong_cc: bool,
    channel: str = 'OTHER',
    is_transfer_debit: bool = False,
) -> tuple[bool, Decimal]:
    """Check whether (debit_amt, credit_amt) matches a CC bill cashback/reward or convenience-fee delta.

    Returns ``(matched, abs_delta)``. Does NOT handle exact ±₹1 matches (handled in Pass 1).
    """
    diff = credit_amt - debit_amt
    if diff > Decimal('0.00'):
        if strong_cc:
            cap = cc_cashback_cap(credit_amt)
            ok = diff <= cap and debit_amt >= credit_amt * Decimal('0.80')
            return ok, diff
        if gap_days <= 2 and (is_transfer_debit or channel in NON_EXPLICIT_CC_CHANNELS):
            cap = min(
                CC_NON_EXPLICIT_CASHBACK_MAX,
                (credit_amt * CC_NON_EXPLICIT_CASHBACK_RATIO).quantize(Decimal('0.01')),
            )
            ok = diff <= cap and debit_amt >= credit_amt * Decimal('0.90')
            return ok, diff
        return False, Decimal('0.00')
    if strong_cc and Decimal('0.00') < (-diff) <= CC_FEE_MAX:
        return True, -diff
    return False, Decimal('0.00')


def upgrade_paired_cc_debit(
    debit: Expense,
    target_cat: ExpenseCategory,
    *,
    transfer_cat: ExpenseCategory | None = None,
    source_tag: str = 'MATCH',
    confidence: float = 1.0,
    now: datetime.datetime | None = None,
) -> list[str]:
    """Mutate *debit* in memory to reflect a paired CC/transfer match and return changed field names."""
    changed: list[str] = []
    can_upgrade_user_transfer = (
        debit.category_source == 'USER'
        and target_cat.name == 'Credit Card Payment'
        and debit.category_id is not None
        and (
            (transfer_cat is not None and debit.category_id == transfer_cat.pk)
            or (debit.category is not None and debit.category.name == 'Transfers')
        )
    )
    if (debit.category_source != 'USER' or can_upgrade_user_transfer) and (
        debit.category_id != target_cat.pk or debit.category_source != source_tag
    ):
        debit.category = target_cat
        debit.category_source = source_tag
        debit.category_confidence = confidence
        changed.extend(['category', 'category_source', 'category_confidence'])
    if debit.review_reason:
        debit.review_reason = ''
        changed.append('review_reason')
    if source_tag == 'MATCH' and debit.is_flagged and not debit.flag_reviewed:
        debit.is_flagged = False
        debit.flag_reasons = []
        changed.extend(['is_flagged', 'flag_reasons'])
    if changed and now is not None:
        debit.updated_at = now
        changed.append('updated_at')
    return changed


def _same_payment_source(a: Expense, b: Expense) -> bool:
    return bool(a.payment_source_id and b.payment_source_id and a.payment_source_id == b.payment_source_id)


def _amount_matches_cc_bill(debit_amt: Decimal, target_amt: Decimal, *, strong_cc: bool) -> bool:
    if abs(target_amt - debit_amt) <= Decimal('1.00'):
        return True
    if not strong_cc:
        return False
    if target_amt > debit_amt:
        delta = target_amt - debit_amt
        return delta <= cc_cashback_cap(target_amt) and debit_amt >= target_amt * Decimal('0.80')
    return (debit_amt - target_amt) <= CC_FEE_MAX


def _statement_paid_by(
    statement: CardStatement,
    debit: Expense,
    window: datetime.timedelta,
    *,
    strong_cc: bool = False,
) -> bool:
    if (
        statement.paid_amount is not None
        and statement.paid_at
        and abs((statement.paid_at - debit.txn_date).days) <= window.days
        and _amount_matches_cc_bill(debit.amount, statement.paid_amount, strong_cc=strong_cc)
    ):
        return True
    issued = statement.statement_date or statement.created_at.date()
    due = statement.due_date or issued + datetime.timedelta(days=20)
    return (
        statement.total_due is not None
        and issued - window <= debit.txn_date <= due + window
        and _amount_matches_cc_bill(debit.amount, statement.total_due, strong_cc=strong_cc)
    )


def score_cc_bill_candidates(
    credit: Expense,
    debits: Iterable[Expense],
    *,
    used_debit_ids: set[int] | None = None,
    window_days: int = SETTLE_WINDOW_DAYS,
) -> list[tuple[int, Decimal, int, int, Expense]]:
    """Rank eligible debit rows that could represent Leg 1 of a credit-card payment *credit*.

    Returns tuples ``(tier, abs_delta, gap_days, debit.pk, debit)`` sorted best-first, where:
    - tiers 0/1: exact (±₹1) matches (strong CC signal vs generic eligible debit)
    - tiers 2/3: cashback/reward/convenience-fee delta matches (strong CC vs generic)
    """
    used = used_debit_ids or set()
    lo_dt = credit.txn_date - datetime.timedelta(days=window_days)
    hi_dt = credit.txn_date + datetime.timedelta(days=window_days)
    scored: list[tuple[int, Decimal, int, int, Expense]] = []
    for d in debits:
        if d.pk in used or d.currency != credit.currency:
            continue
        if d.txn_date < lo_dt or d.txn_date > hi_dt:
            continue
        if _same_payment_source(d, credit):
            continue
        strong_cc = is_strong_cc_expense(d)
        if not is_cc_bill_debit_eligible(d, strong_cc=strong_cc):
            continue
        is_retail = (not strong_cc) and is_known_retail_merchant(d)
        gap = abs((d.txn_date - credit.txn_date).days)
        diff = credit.amount - d.amount
        if abs(diff) <= EXACT_AMOUNT_TOLERANCE:
            if is_retail and not (d.category_id is None or d.category.kind == 'TRANSFER'):
                continue
            scored.append((0 if strong_cc else 1, abs(diff), gap, d.pk, d))
        elif not is_retail:
            is_transfer_debit = bool(d.category_id and d.category.kind == 'TRANSFER')
            ok, abs_delta = match_cc_bill_delta(
                d.amount,
                credit.amount,
                gap_days=gap,
                strong_cc=strong_cc,
                channel=d.channel,
                is_transfer_debit=is_transfer_debit,
            )
            if ok:
                scored.append((2 if strong_cc else 3, abs_delta, gap, d.pk, d))
    scored.sort(key=lambda item: item[:4])
    return scored


def _eligible_settlement_debits(
    raw_debits: list[Expense],
    already_paired_debit_ids: set[int],
) -> list[Expense]:
    """Filter debits eligible for transfer/CC settlement (excluding user SPEND, ATM, and Cash Park)."""
    debits: list[Expense] = []
    for d in raw_debits:
        if d.pk in already_paired_debit_ids:
            continue
        strong_cc = is_strong_cc_expense(d)
        if not is_cc_bill_debit_eligible(d, strong_cc=strong_cc):
            continue
        if d.source == 'MANUAL' and d.category_id and d.category.kind != 'TRANSFER' and not strong_cc:
            continue
        debits.append(d)
    return debits


def _eligible_settlement_credits(raw_credits: list[Expense]) -> list[Expense]:
    """Filter incoming credits eligible to pair as Leg 2 of an internal transfer or CC bill payment."""
    credits: list[Expense] = []
    for c in raw_credits:
        if is_card_refund_credit(c):
            continue
        if c.category_source == 'USER' and c.category_id and c.category.kind != 'TRANSFER':
            continue
        is_cc_credit = is_card_payment_credit(c)
        if not c.payment_source_id and not is_cc_credit:
            continue
        if c.source == 'MANUAL':
            is_transfer_cat = bool(c.category_id and c.category.kind == 'TRANSFER')
            if not (is_transfer_cat or is_cc_credit):
                continue
        credits.append(c)
    return credits


def _best_exact_credit_for_debit(
    debit: Expense,
    credits: list[Expense],
    used_credits: set[int],
    *,
    strong_cc: bool,
    bill: ExpenseCategory | None,
    transfer: ExpenseCategory | None,
) -> tuple[Expense, ExpenseCategory] | None:
    """Select the highest-priority exact (±₹1) matching credit for *debit* within SETTLE_WINDOW_DAYS."""
    candidates: list[tuple[int, Decimal, int, int, Expense, ExpenseCategory]] = []
    for c in credits:
        if c.pk in used_credits:
            continue
        gap = abs((c.txn_date - debit.txn_date).days)
        if gap > SETTLE_WINDOW_DAYS:
            continue
        amt_diff = abs(c.amount - debit.amount)
        if amt_diff > EXACT_AMOUNT_TOLERANCE:
            continue
        if _same_payment_source(debit, c):
            continue
        is_card_credit = is_card_payment_credit(c)
        if debit.source == 'MANUAL' and debit.category_id is None and not strong_cc and not is_card_credit:
            continue
        if not debit.payment_source_id:
            # Without a debit payment source, allow explicit TRANSFER debits or clean CC-signal pairs.
            is_transfer_debit = bool(debit.category_id and debit.category.kind == 'TRANSFER')
            if not is_transfer_debit and not (is_card_credit and (strong_cc or debit.category_id is None)):
                continue
        target_cat = bill if (bill and is_card_credit) else transfer
        if not target_cat:
            continue
        priority = 0 if (is_card_credit and strong_cc) else (1 if is_card_credit else 2)
        candidates.append((priority, amt_diff, gap, c.pk, c, target_cat))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[:4])
    _, _, _, _, best_credit, target_cat = candidates[0]
    return best_credit, target_cat


def _score_cc_delta_pairs(
    ordered_debits: list[Expense],
    card_credits: list[Expense],
    used_debits: set[int],
) -> list[tuple[int, int, Decimal, int, int, Expense, Expense]]:
    """Build globally sorted (debit, card_credit) cashback/reward/convenience-fee delta candidates."""
    delta_candidates: list[tuple[int, int, Decimal, int, int, Expense, Expense]] = []
    for debit in ordered_debits:
        if debit.pk in used_debits:
            continue
        strong_cc = is_strong_cc_expense(debit)
        if not strong_cc and is_known_retail_merchant(debit):
            continue
        for c in card_credits:
            if _same_payment_source(debit, c):
                continue
            gap = abs((c.txn_date - debit.txn_date).days)
            if gap > SETTLE_WINDOW_DAYS:
                continue
            ok, delta = match_cc_bill_delta(
                debit.amount,
                c.amount,
                gap_days=gap,
                strong_cc=strong_cc,
                channel=debit.channel,
            )
            if ok:
                delta_candidates.append((0 if strong_cc else 1, gap, delta, debit.pk, c.pk, debit, c))
    delta_candidates.sort(key=lambda item: item[:5])
    return delta_candidates


def _match_debit_to_statement(
    debit: Expense,
    statements: list[CardStatement],
    skip_payment_lines: list[StatementLine],
    window: datetime.timedelta,
    *,
    strong_cc: bool,
) -> CardStatement | None:
    """Match an unpaired debit against a CardStatement due/paid figure or SKIP payment line."""
    matching_st = next(
        (st for st in statements if _statement_paid_by(st, debit, window, strong_cc=strong_cc)),
        None,
    )
    if matching_st or not skip_payment_lines:
        return matching_st
    matching_line = next(
        (
            ln for ln in skip_payment_lines
            if abs((ln.txn_date - debit.txn_date).days) <= SETTLE_WINDOW_DAYS
            and _amount_matches_cc_bill(debit.amount, ln.amount, strong_cc=strong_cc)
        ),
        None,
    )
    return matching_line.statement if matching_line else None


@transaction.atomic
def settle_internal_movements(
    group: AccountGroup,
    since: datetime.date,
    until: datetime.date | None = None,
) -> list[int]:
    """Re-file money that only moved between the household's own accounts, so it is never counted as spend.

    3-pass settlement:
    - Pass 1 (Exact ±₹1): pair bank/UPI/manual debit with matching credit into another household account
      (or credit card), persisting ``credit.paired_expense = debit``.
    - Pass 2 (CC cashback/reward/fee delta): pair remaining non-card debits against unpaired
      ``CREDIT_CARD`` payment credits when ``0 < credit - debit <= min(500, max(50, 5%))`` (or
      convenience fee ``<= ₹25`` for explicit CC bill payees like CRED/Cheq/Paytm/BillDesk).
    - Pass 3 (Statement / CC-payee fallback): match remaining debits against statement total/paid
      amounts or ``SKIP`` statement payment lines, and file explicit CC bill payees under
      ``Credit Card Payment`` so they never fall through to AI as spend.

    Excludes ATM cash withdrawals and Cash Park lots from transfer/CC-bill debit pairing.
    Returns the primary keys of settled debits.
    """
    from .analytics import live
    from .categories import categories_by_name

    cats = categories_by_name(group)
    bill, transfer = cats.get('Credit Card Payment'), cats.get('Transfers')
    window = datetime.timedelta(days=SETTLE_WINDOW_DAYS)

    paired_qs = Expense.objects.filter(
        group=group,
        is_deleted=False,
        paired_expense__isnull=False,
        paired_expense__txn_date__gte=since - window,
    )
    if until is not None:
        paired_qs = paired_qs.filter(paired_expense__txn_date__lte=until + window)
    already_paired_debit_ids = set(paired_qs.values_list('paired_expense_id', flat=True))

    raw_debits_qs = (
        live(group)
        .filter(txn_date__gte=since - window, currency='INR', direction='DEBIT')
        .select_related('category', 'payment_source')
    )
    if until is not None:
        raw_debits_qs = raw_debits_qs.filter(txn_date__lte=until + window)
    debits = _eligible_settlement_debits(list(raw_debits_qs), already_paired_debit_ids)
    if not debits:
        return []

    raw_credits_qs = (
        live(group)
        .filter(
            txn_date__gte=since - window * 2,
            currency='INR',
            direction='CREDIT',
            paired_expense__isnull=True,
        )
        .select_related('category', 'payment_source')
    )
    if until is not None:
        raw_credits_qs = raw_credits_qs.filter(txn_date__lte=until + window * 2)
    credits = _eligible_settlement_credits(list(raw_credits_qs))

    statements = list(
        CardStatement.objects.filter(group=group, created_at__date__gte=since - datetime.timedelta(days=60))
        .exclude(status='DUPLICATE')
        .defer('pdf_blob')
        .select_related('payment_source')
    )
    skip_payment_lines = list(
        StatementLine.objects.filter(
            statement__in=statements,
            is_credit=True,
            match_method='SKIP',
        ).select_related('statement', 'statement__payment_source')
    ) if statements else []

    settled: list[int] = []
    used_debits: set[int] = set()
    used_credits: set[int] = set()
    modified: dict[int, Expense] = {}
    now = timezone.now()

    def refile(expense: Expense, category: ExpenseCategory, *, source_tag: str = 'MATCH', confidence: float = 1.0) -> None:
        if upgrade_paired_cc_debit(
            expense, category, transfer_cat=transfer, source_tag=source_tag, confidence=confidence, now=now,
        ):
            modified[expense.pk] = expense

    def pair_legs(debit: Expense, credit: Expense, target_cat: ExpenseCategory) -> None:
        refile(debit, target_cat, source_tag='MATCH', confidence=1.0)
        refile(credit, target_cat, source_tag='MATCH', confidence=1.0)
        if credit.paired_expense_id != debit.pk:
            credit.paired_expense = debit
            credit.updated_at = now
            modified[credit.pk] = credit
        if target_cat == bill and (not credit.merchant or credit.merchant in ('Unknown merchant', 'Unknown')):
            credit.merchant = 'Credit Card Bill Payment'
            credit.updated_at = now
            modified[credit.pk] = credit
        used_debits.add(debit.pk)
        used_credits.add(credit.pk)
        if debit.category_source != 'USER' or debit.pk in modified or credit.pk in modified:
            settled.append(debit.pk)

    # Order debits so explicit CC bill payments claim matching card credits first.
    ordered_debits = sorted(debits, key=lambda d: (0 if is_strong_cc_expense(d) else 1, d.txn_date, d.pk))

    # Pass 1 — Exact amount (±₹1) dual-leg pairing within ±SETTLE_WINDOW_DAYS.
    for debit in ordered_debits:
        if debit.pk in used_debits:
            continue
        strong_cc = is_strong_cc_expense(debit)
        if not strong_cc and is_known_retail_merchant(debit):
            continue
        match = _best_exact_credit_for_debit(
            debit, credits, used_credits, strong_cc=strong_cc, bill=bill, transfer=transfer,
        )
        if match:
            pair_legs(debit, match[0], match[1])

    # Pass 2 — Credit Card cashback / reward / convenience-fee delta pairing.
    if bill:
        card_credits = [c for c in credits if c.pk not in used_credits and is_card_payment_credit(c)]
        for _, _, _, _, _, debit, credit in _score_cc_delta_pairs(ordered_debits, card_credits, used_debits):
            if debit.pk in used_debits or credit.pk in used_credits:
                continue
            pair_legs(debit, credit, bill)

    # Pass 3 — Statement total/paid/SKIP-line matching & explicit CC bill-pay fallback.
    if bill:
        for debit in ordered_debits:
            if debit.pk in used_debits or debit.category_source in ('USER', 'MATCH'):
                continue
            strong_cc = is_strong_cc_expense(debit)
            if debit.source == 'MANUAL' and not strong_cc:
                continue
            if _match_debit_to_statement(debit, statements, skip_payment_lines, window, strong_cc=strong_cc):
                refile(debit, bill, source_tag='MATCH', confidence=1.0)
                used_debits.add(debit.pk)
                settled.append(debit.pk)
                continue
            if strong_cc and (
                debit.category_id != bill.pk
                or debit.review_reason
                or (debit.is_flagged and not debit.flag_reviewed)
            ):
                refile(debit, bill, source_tag='KEYWORD', confidence=0.95)
                if debit.is_flagged and not debit.flag_reviewed:
                    debit.is_flagged = False
                    debit.flag_reasons = []
                    debit.updated_at = now
                    modified[debit.pk] = debit
                used_debits.add(debit.pk)
                settled.append(debit.pk)

    if modified:
        Expense.objects.bulk_update(
            list(modified.values()),
            [
                'category', 'category_source', 'category_confidence', 'merchant',
                'paired_expense', 'review_reason', 'is_flagged', 'flag_reasons', 'updated_at',
            ],
        )

    return settled


def _is_transfer_row(e: Expense) -> bool:
    if is_transfer_category(e.category):
        return True
    if e.direction == 'CREDIT' and e.merchant == 'Credit Card Bill Payment':
        return True
    if e.payment_source and e.payment_source.kind == 'CREDIT_CARD' and e.merchant == 'Credit Card Bill Payment':
        return True
    return bool(getattr(e, 'paired_expense_id', None))


def _is_cc_payment_credit(e: Expense) -> bool:
    return is_card_payment_credit(e)


def _is_cc_bill_debit_candidate(e: Expense) -> bool:
    if e.direction != 'DEBIT':
        return False
    is_card_source = bool(e.payment_source and e.payment_source.kind == 'CREDIT_CARD')
    if is_card_source and e.channel != 'UPI' and not (e.category and e.category.name == 'Credit Card Payment'):
        return False
    return is_strong_cc_expense(e)


def _can_pair_debit(d: Expense, *, is_bill_debit: bool) -> bool:
    """Prevent collapsing a transfer/CC credit onto ATM/Cash Park, user-confirmed SPEND, or known retail debits."""
    if _is_excluded_atm_or_cash_park(d, strong_cc=is_bill_debit):
        return False
    if d.category_source == 'USER' and d.category and d.category.kind != 'TRANSFER':
        return False
    if not is_bill_debit and not _is_transfer_row(d):
        if d.category and d.category.kind == 'SPEND':
            return False
        if is_known_retail_merchant(d):
            return False
    return True


def _attach_pair_meta(debit: Expense, credit: Expense) -> None:
    if credit.payment_source and not getattr(debit, 'paired_source', None):
        debit.paired_source = credit.payment_source
    delta = credit.amount - debit.amount
    if delta > Decimal('0.00') and not getattr(debit, 'cashback_delta', None):
        debit.cashback_delta = delta


def _load_collapse_debits(
    rows: list[Expense],
    credit_legs: list[Expense],
    group: Any,
    start: datetime.date,
    end: datetime.date,
    hide_investments: bool,
) -> tuple[list[Expense], dict[int, Expense]]:
    """Gather visible, boundary-window, and explicitly paired debits for feed transfer leg collapsing."""
    from .analytics import INVESTMENT_CATEGORY

    row_debits = [e for e in rows if e.direction == 'DEBIT']
    row_debit_ids = {e.pk for e in row_debits}
    explicit_ids = {
        getattr(c, 'paired_expense_id', None)
        for c in credit_legs
        if getattr(c, 'paired_expense_id', None)
    } - row_debit_ids

    boundary_qs = (
        Expense.objects.filter(
            group=group,
            is_deleted=False,
            refund_of__isnull=True,
            direction='DEBIT',
            txn_date__gte=start - datetime.timedelta(days=_COLLAPSE_WINDOW_DAYS),
            txn_date__lte=end + datetime.timedelta(days=_COLLAPSE_WINDOW_DAYS),
        )
        .exclude(pk__in=row_debit_ids)
    )
    if hide_investments:
        boundary_qs = boundary_qs.exclude(category__name=INVESTMENT_CATEGORY)
    boundary_debits = list(boundary_qs.select_related('category', 'payment_source'))
    all_debits = row_debits + boundary_debits
    debits_by_pk = {d.pk: d for d in all_debits}

    missing_explicit = explicit_ids - set(debits_by_pk)
    if missing_explicit:
        extra_qs = Expense.objects.filter(
            group=group,
            is_deleted=False,
            direction='DEBIT',
            pk__in=missing_explicit,
        )
        if hide_investments:
            extra_qs = extra_qs.exclude(category__name=INVESTMENT_CATEGORY)
        for d in extra_qs.select_related('category', 'payment_source'):
            all_debits.append(d)
            debits_by_pk[d.pk] = d

    return all_debits, debits_by_pk


def _best_collapse_debit_match(
    credit: Expense,
    currency_debits: list[Expense],
    used_debits: set[int],
    *,
    fuzzy_cc: bool,
) -> Expense | None:
    """Return the highest-ranked debit leg matching *credit* for exact or fuzzy-CC feed collapsing."""
    is_cc = _is_cc_payment_credit(credit)
    candidates: list[Expense] = []
    for d in currency_debits:
        if d.pk in used_debits:
            continue
        gap = abs((d.txn_date - credit.txn_date).days)
        if gap > _COLLAPSE_WINDOW_DAYS:
            continue
        if _same_payment_source(d, credit):
            continue
        is_bill_debit = _is_cc_bill_debit_candidate(d)
        if not fuzzy_cc:
            if abs(d.amount - credit.amount) > _EXACT_TOLERANCE:
                continue
            if (
                is_cc
                and d.payment_source
                and d.payment_source.kind == 'CREDIT_CARD'
                and not (_is_transfer_row(d) or is_bill_debit)
            ):
                continue
            if not _can_pair_debit(d, is_bill_debit=is_bill_debit):
                continue
            candidates.append(d)
        else:
            if not is_cc_bill_debit_eligible(d, strong_cc=is_bill_debit) and not (
                d.payment_source and d.payment_source.kind == 'CREDIT_CARD' and _is_transfer_row(d)
            ):
                continue
            if not _can_pair_debit(d, is_bill_debit=is_bill_debit):
                continue
            ok, _ = match_cc_bill_delta(
                d.amount,
                credit.amount,
                gap_days=gap,
                strong_cc=is_bill_debit,
                channel=d.channel,
                is_transfer_debit=_is_transfer_row(d),
            )
            if ok:
                candidates.append(d)

    if not candidates:
        return None
    candidates.sort(key=lambda d: (
        0 if _is_cc_bill_debit_candidate(d) else 1,
        0 if _is_transfer_row(d) else 1,
        abs((d.txn_date - credit.txn_date).days),
        abs(credit.amount - d.amount),
        d.pk,
    ))
    return candidates[0]


def _collapse_transfer_legs(rows: list[Expense], group, start, end, hide_investments: bool = False) -> list[Expense]:
    """Suppress redundant CREDIT legs (Leg 2) of internal transfers and credit card bill payments.

    Pass 1 honours persisted ``paired_expense`` links; Pass 2 pairs exact (±₹1) legs within ±5 days;
    Pass 3 pairs CC bill payments with cashback/reward deltas (e.g. CRED ₹1,43,858 vs ₹1,43,878);
    Pass 4 suppresses duplicate credit legs matching an already-paired debit.
    Attaches ``paired_source`` and ``cashback_delta`` onto Leg 1 for feed rendering.
    Excludes ATM withdrawals and Cash Park lots from unpaired debit matching.
    """
    credit_legs = [
        e for e in rows
        if e.direction == 'CREDIT' and (_is_transfer_row(e) or getattr(e, 'paired_expense_id', None))
    ]
    if not credit_legs:
        return rows

    all_debits, debits_by_pk = _load_collapse_debits(rows, credit_legs, group, start, end, hide_investments)

    used_debits: set[int] = set()
    hidden_credits: set[int] = set()
    paired_credit_by_debit: dict[int, Expense] = {}

    # Pass 1: persisted DB pairing link (paired_expense on Leg 2 CREDIT -> Leg 1 DEBIT)
    for c in credit_legs:
        pid = getattr(c, 'paired_expense_id', None)
        if not pid:
            continue
        match_d = debits_by_pk.get(pid)
        if not match_d:
            continue
        hidden_credits.add(c.pk)
        used_debits.add(match_d.pk)
        paired_credit_by_debit.setdefault(match_d.pk, c)
        _attach_pair_meta(match_d, c)

    debits_by_currency: dict[str, list[Expense]] = defaultdict(list)
    for d in all_debits:
        debits_by_currency[d.currency].append(d)

    # Pass 2: exact / ±₹1 amount match within ±5 days
    for c in credit_legs:
        if c.pk in hidden_credits:
            continue
        match_d = _best_collapse_debit_match(c, debits_by_currency.get(c.currency, []), used_debits, fuzzy_cc=False)
        if match_d is None:
            continue
        used_debits.add(match_d.pk)
        hidden_credits.add(c.pk)
        paired_credit_by_debit[match_d.pk] = c
        _attach_pair_meta(match_d, c)

    # Pass 3: fuzzy CC bill payment cashback/reward delta fallback
    for c in credit_legs:
        if c.pk in hidden_credits or not _is_cc_payment_credit(c):
            continue
        match_d = _best_collapse_debit_match(c, debits_by_currency.get(c.currency, []), used_debits, fuzzy_cc=True)
        if match_d is None:
            continue
        used_debits.add(match_d.pk)
        hidden_credits.add(c.pk)
        paired_credit_by_debit[match_d.pk] = c
        _attach_pair_meta(match_d, c)

    # Pass 4: suppress duplicate credit legs corresponding to an already-paired debit
    for c in credit_legs:
        if c.pk in hidden_credits:
            continue
        is_cc = _is_cc_payment_credit(c)
        for debit_pk, primary_c in paired_credit_by_debit.items():
            d = debits_by_pk[debit_pk]
            if c.currency != primary_c.currency:
                continue
            if abs((c.txn_date - d.txn_date).days) > _COLLAPSE_WINDOW_DAYS:
                continue
            if abs(c.amount - primary_c.amount) > _EXACT_TOLERANCE:
                continue
            if (c.payment_source_id == primary_c.payment_source_id) or (is_cc and _is_cc_payment_credit(primary_c)):
                hidden_credits.add(c.pk)
                break

    if not hidden_credits:
        return rows
    return [e for e in rows if e.pk not in hidden_credits]
