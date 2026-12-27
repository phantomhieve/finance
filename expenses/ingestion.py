"""Transaction ingestion pipeline, payment source resolution, and self-transfer reconciliation."""
from __future__ import annotations

import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from django.db import transaction
from django.utils import timezone

from .analytics import live
from .categories import categories_by_name, categorise_expense
from .models import CardStatement, Expense, ExpenseCategory, PaymentSource, StatementLine
from .parsing import (
    ParsedTransaction,
    brand_category,
    is_cc_bill_payment,
    mask_sensitive,
    normalize_merchant,
)

if TYPE_CHECKING:
    from tracker.models import AccountGroup, User

SETTLE_WINDOW_DAYS = 5
CC_CASHBACK_MAX = Decimal('500.00')
CC_CASHBACK_MIN_CAP = Decimal('50.00')
CC_CASHBACK_RATIO = Decimal('0.05')
CC_FEE_MAX = Decimal('25.00')

_REFUND_KW_RE = (
    'refund', 'reversal', 'reversed', 'chargeback', 'cashback', 'return', 'reward',
)


def cc_cashback_cap(credit_amount: Decimal) -> Decimal:
    """Maximum plausible cashback/reward delta between a CC credit and the bank debit that paid it."""
    pct_cap = (credit_amount * CC_CASHBACK_RATIO).quantize(Decimal('0.01'))
    return min(CC_CASHBACK_MAX, max(CC_CASHBACK_MIN_CAP, pct_cap))


def is_card_refund_credit(credit: Expense) -> bool:
    """Return True when a CREDIT row is a merchant refund/cashback rather than a transfer or CC bill payment."""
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
    combined = f'{credit.merchant} {credit.merchant_raw} {credit.email_subject} {credit.notes}'.lower()
    if any(kw in combined for kw in _REFUND_KW_RE) and not is_explicit_cc:
        return True
    if not is_explicit_cc:
        bcat = brand_category(credit.merchant_key, f'{credit.merchant} {credit.merchant_raw}')
        if bcat and bcat not in ('Credit Card Payment', 'Transfers'):
            return True
    return False


def _is_known_retail_merchant(expense: Expense) -> bool:
    """Return True if an expense's merchant matches a known non-transfer retail brand."""
    if is_cc_bill_payment(expense.merchant_raw, expense.merchant, expense.merchant_key, expense.email_subject):
        return False
    bcat = brand_category(expense.merchant_key, f'{expense.merchant} {expense.merchant_raw}')
    return bool(bcat and bcat not in ('Credit Card Payment', 'Transfers'))


def resolve_payment_source(
    group: AccountGroup,
    instrument: str,
    institution: str,
    last4: str,
    owner: User | None = None,
) -> PaymentSource | None:
    """Find or auto-create a PaymentSource matching the instrument, bank, and last 4 digits.

    Reuses an existing source with the same ``(group, kind, last4)`` even when an email omits
    the bank name, preventing duplicate card/account shells like ``Credit card ••2555`` alongside
    ``HDFC Bank credit card ••2555``.
    """
    if not (institution or last4):
        return None
    kind = instrument if instrument in dict(PaymentSource.KIND_CHOICES) else 'OTHER'
    inst = institution or ''
    l4 = last4 or ''
    if l4:
        qs = PaymentSource.objects.filter(group=group, kind=kind, last4=l4)
        if inst:
            exact = qs.filter(institution__iexact=inst).first()
            if exact:
                return exact
            blank = qs.filter(institution='').first()
            if blank:
                blank.institution = inst
                blank.save(update_fields=['institution'])
                return blank
        else:
            existing = qs.exclude(institution='').first() or qs.first()
            if existing:
                return existing
    source, _ = PaymentSource.objects.get_or_create(
        group=group,
        kind=kind,
        institution=inst,
        last4=l4,
        defaults={'owner': owner, 'is_auto': True},
    )
    return source


def build_expense(
    group: AccountGroup,
    parsed: ParsedTransaction,
    *,
    source: str,
    member: User | None = None,
    gmail_account: Any = None,
    message_id: str = '',
    subject: str = '',
    dedupe_key: str = '',
    statement: CardStatement | None = None,
    cats: dict[str, ExpenseCategory] | None = None,
) -> tuple[Expense, bool]:
    """Create (and categorise) an Expense from a ParsedTransaction. Returns (expense, created)."""
    if dedupe_key:
        existing = Expense.objects.filter(group=group, dedupe_key=dedupe_key).first()
        if existing:
            return existing, False

    payment_source = resolve_payment_source(group, parsed.instrument, parsed.institution, parsed.last4, member)
    merchant = parsed.merchant
    if not merchant and parsed.channel == 'ATM':
        merchant = 'Cash withdrawal'

    # Deduplicate recurring telecom/utility bill emails against their subsequent payment receipt
    # or bank/UPI debit (same biller + exact amount within ±20 days) so a bill is never counted twice.
    if source == 'EMAIL' and parsed.direction == 'DEBIT' and parsed.merchant_key:
        bill_prefixes = ('AIRTEL', 'JIO', 'ACTFIBERNET', 'TATAPLAY', 'HATHWAY', 'BESCOM', 'TATAPOWER')
        matched_prefix = next((p for p in bill_prefixes if parsed.merchant_key.startswith(p)), '')
        if matched_prefix:
            twin = (
                Expense.objects.filter(
                    group=group,
                    is_deleted=False,
                    direction='DEBIT',
                    amount=parsed.amount,
                    currency=parsed.currency,
                    merchant_key__startswith=matched_prefix,
                    txn_date__gte=parsed.txn_date - datetime.timedelta(days=20),
                    txn_date__lte=parsed.txn_date + datetime.timedelta(days=20),
                )
                .order_by('-txn_date')
                .first()
            )
            if twin and twin.gmail_message_id != message_id:
                updated_fields = []
                if payment_source and not twin.payment_source_id:
                    twin.payment_source = payment_source
                    updated_fields.append('payment_source')
                if parsed.reference and not twin.reference:
                    twin.reference = parsed.reference[:64]
                    updated_fields.append('reference')
                if updated_fields:
                    updated_fields.append('updated_at')
                    twin.save(update_fields=updated_fields)
                return twin, False

    # Deduplicate 3rd-party CC bill-pay confirmation emails (CRED/Cheq/Paytm/Amazon Pay/BharatPe/BillDesk)
    # against the corresponding bank/UPI debit email (in either arrival order) so a CC bill payment
    # never produces duplicate debit rows.
    if (
        source == 'EMAIL'
        and parsed.direction == 'DEBIT'
        and (not payment_source or payment_source.kind != 'CREDIT_CARD')
        and is_cc_bill_payment(parsed.merchant_raw, merchant, parsed.merchant_key, subject)
    ):
        is_bank_debit = bool(payment_source and payment_source.kind == 'BANK_ACCOUNT')
        bill_candidates = list(
            Expense.objects.filter(
                group=group,
                is_deleted=False,
                direction='DEBIT',
                currency=parsed.currency,
                source='EMAIL',
                txn_date__gte=parsed.txn_date - datetime.timedelta(days=3),
                txn_date__lte=parsed.txn_date + datetime.timedelta(days=3),
            )
            .exclude(payment_source__kind='CREDIT_CARD')
            .select_related('category', 'payment_source')
            .order_by('-txn_date', '-id')
        )
        for twin in bill_candidates:
            if twin.gmail_message_id == message_id:
                continue
            twin_is_cc = (
                (twin.category_id and twin.category.name == 'Credit Card Payment')
                or is_cc_bill_payment(twin.merchant_raw, twin.merchant, twin.merchant_key, twin.email_subject)
            )
            if not twin_is_cc:
                continue
            twin_is_bank = bool(twin.payment_source and twin.payment_source.kind == 'BANK_ACCOUNT')
            same_ref = bool(parsed.reference and twin.reference and parsed.reference == twin.reference)
            # Never swallow two distinct BANK_ACCOUNT debits unless they carry the exact same UTR/reference.
            if is_bank_debit and twin_is_bank and not same_ref:
                continue
            hi_amt = max(twin.amount, parsed.amount)
            delta = abs(twin.amount - parsed.amount)
            if delta > Decimal('1.00'):
                if not (delta <= cc_cashback_cap(hi_amt) and min(twin.amount, parsed.amount) >= hi_amt * Decimal('0.80')):
                    continue
            updated_fields: list[str] = []
            if is_bank_debit and not twin_is_bank:
                # Bank debit arrived after the 3rd-party confirmation receipt: upgrade row with true bank source & debit amount.
                twin.payment_source = payment_source
                updated_fields.append('payment_source')
                if twin.amount != parsed.amount:
                    twin.amount = parsed.amount
                    updated_fields.append('amount')
                if parsed.channel != 'OTHER' and twin.channel != parsed.channel:
                    twin.channel = parsed.channel
                    updated_fields.append('channel')
                if parsed.txn_time and not twin.txn_time:
                    twin.txn_time = parsed.txn_time
                    updated_fields.append('txn_time')
            if parsed.reference and not twin.reference:
                twin.reference = parsed.reference[:64]
                updated_fields.append('reference')
            if updated_fields:
                updated_fields.append('updated_at')
                twin.save(update_fields=updated_fields)
            return twin, False

    expense = Expense(
        group=group,
        amount=parsed.amount,
        currency=parsed.currency,
        direction=parsed.direction,
        txn_date=parsed.txn_date,
        txn_time=parsed.txn_time,
        merchant=merchant or 'Unknown merchant',
        merchant_raw=parsed.merchant_raw[:255],
        merchant_key=parsed.merchant_key,
        payment_source=payment_source,
        channel=parsed.channel,
        reference=parsed.reference[:64],
        source=source,
        gmail_account=gmail_account,
        gmail_message_id=message_id,
        email_subject=mask_sensitive(subject or '')[:255],
        dedupe_key=dedupe_key,
        statement=statement,
        member=member or (payment_source.owner if payment_source else None),
        is_emi=parsed.is_emi,
        emi_reference=parsed.emi_reference,
        emi_installment_num=parsed.emi_installment_num,
        emi_total_installments=parsed.emi_total_installments,
        emi_component=parsed.emi_component,
        refunded_amount=parsed.refunded_amount,
        refund_date=parsed.refund_date,
    )
    cats = cats or categories_by_name(group)
    from .subscriptions import match_expense_to_subscription

    matched_sub = match_expense_to_subscription(expense)
    if not matched_sub or not expense.category:
        categorise_expense(expense, cats)
    emi_cat = cats.get('Bills & Utilities') or cats.get('EMI & Loans')
    if (
        expense.is_emi
        and expense.direction == 'DEBIT'
        and not expense.category
        and expense.emi_component != 'PURCHASE'
        and emi_cat is not None
    ):
        expense.category = emi_cat
        expense.category_source = 'KEYWORD'
    expense.save()
    return expense, True


def manual_merchant(expense: Expense) -> None:
    """Recompute display name and deduplication merchant key after a manual user edit."""
    display, key = normalize_merchant(expense.merchant)
    expense.merchant_key = key
    if not expense.merchant_raw:
        expense.merchant_raw = expense.merchant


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


@transaction.atomic
def settle_internal_movements(group: AccountGroup, since: datetime.date) -> list[int]:
    """Re-file money that only moved between the household's own accounts, so it is never counted as spend.

    3-pass settlement:
    - Pass 1 (Exact ±₹1): pair bank/UPI debit with matching credit into another household account
      (or credit card), persisting ``credit.paired_expense = debit``.
    - Pass 2 (CC cashback/reward/fee delta): pair remaining non-card debits against unpaired
      ``CREDIT_CARD`` payment credits when ``0 < credit - debit <= min(500, max(50, 5%))`` (or
      convenience fee ``<= ₹25`` for explicit CC bill payees like CRED/Cheq/Paytm/BillDesk).
    - Pass 3 (Statement / CC-payee fallback): match remaining debits against statement total/paid
      amounts or ``SKIP`` statement payment lines, and file explicit CC bill payees under
      ``Credit Card Payment`` so they never fall through to AI as spend.

    Returns the primary keys of settled debits.
    """
    cats = categories_by_name(group)
    bill, transfer = cats.get('Credit Card Payment'), cats.get('Transfers')
    window = datetime.timedelta(days=SETTLE_WINDOW_DAYS)

    already_paired_debit_ids = set(
        Expense.objects.filter(
            group=group,
            is_deleted=False,
            paired_expense__isnull=False,
            paired_expense__txn_date__gte=since - window,
        ).values_list('paired_expense_id', flat=True)
    )

    raw_debits = list(
        live(group)
        .filter(txn_date__gte=since - window, currency='INR', direction='DEBIT')
        .exclude(source='MANUAL')
        .exclude(payment_source__kind='CREDIT_CARD')
        .select_related('category', 'payment_source')
    )
    # Respect explicit USER SPEND choices (never refile them); allow USER TRANSFER/CC debits to claim orphan credits.
    debits = [
        d for d in raw_debits
        if d.pk not in already_paired_debit_ids
        and not (d.category_source == 'USER' and d.category_id and d.category.kind != 'TRANSFER')
    ]
    if not debits:
        return []

    raw_credits = list(
        live(group)
        .filter(
            txn_date__gte=since - window * 2,
            currency='INR',
            direction='CREDIT',
            payment_source__isnull=False,
            paired_expense__isnull=True,
        )
        .exclude(source='MANUAL')
        .select_related('category', 'payment_source')
    )
    credits = [
        c for c in raw_credits
        if not is_card_refund_credit(c)
        and not (c.category_source == 'USER' and c.category_id and c.category.kind != 'TRANSFER')
    ]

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

    def _is_strong_cc(expense: Expense) -> bool:
        return (
            is_cc_bill_payment(expense.merchant_raw, expense.merchant, expense.merchant_key, expense.email_subject)
            or (bool(expense.category_id) and expense.category.name == 'Credit Card Payment')
        )

    def refile(expense: Expense, category: ExpenseCategory, *, source_tag: str = 'MATCH', confidence: float = 1.0) -> None:
        changed = False
        if expense.category_source != 'USER':
            if expense.category_id != category.pk or expense.category_source != source_tag:
                expense.category = category
                expense.category_source = source_tag
                expense.category_confidence = confidence
                changed = True
        if expense.review_reason:
            expense.review_reason = ''
            changed = True
        if source_tag == 'MATCH' and expense.is_flagged and not expense.flag_reviewed:
            expense.is_flagged = False
            expense.flag_reasons = []
            changed = True
        if changed:
            expense.updated_at = now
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
        if debit.category_source != 'USER' or debit.pk in modified:
            settled.append(debit.pk)

    # Order debits so explicit CC bill payments claim matching card credits first.
    ordered_debits = sorted(debits, key=lambda d: (0 if _is_strong_cc(d) else 1, d.txn_date, d.pk))

    # Pass 1 — Exact amount (±₹1) dual-leg pairing within ±SETTLE_WINDOW_DAYS.
    for debit in ordered_debits:
        if debit.pk in used_debits:
            continue
        strong_cc = _is_strong_cc(debit)
        if not strong_cc and _is_known_retail_merchant(debit):
            continue
        candidates: list[tuple[int, Decimal, int, int, Expense, ExpenseCategory]] = []
        for c in credits:
            if c.pk in used_credits:
                continue
            gap = abs((c.txn_date - debit.txn_date).days)
            if gap > SETTLE_WINDOW_DAYS:
                continue
            amt_diff = abs(c.amount - debit.amount)
            if amt_diff > Decimal('1.00'):
                continue
            if debit.payment_source_id and c.payment_source_id == debit.payment_source_id:
                continue
            is_card_credit = c.payment_source.kind == 'CREDIT_CARD'
            if not debit.payment_source_id:
                # Without a debit payment source, only pair against a CREDIT_CARD credit with a clean CC signal.
                if not is_card_credit or not (
                    strong_cc or debit.category_id is None or debit.category.kind == 'TRANSFER'
                ):
                    continue
            target_cat = bill if (bill and is_card_credit) else transfer
            if not target_cat:
                continue
            # Prefer card credits for CC-bill debits and exact matches with smallest date gap.
            priority = 0 if (is_card_credit and strong_cc) else (1 if is_card_credit else 2)
            candidates.append((priority, amt_diff, gap, c.pk, c, target_cat))
        if candidates:
            candidates.sort(key=lambda item: item[:4])
            _, _, _, _, best_credit, target_cat = candidates[0]
            pair_legs(debit, best_credit, target_cat)

    # Pass 2 — Credit Card cashback / reward / convenience-fee delta pairing.
    if bill:
        card_credits = [
            c for c in credits
            if c.pk not in used_credits and c.payment_source and c.payment_source.kind == 'CREDIT_CARD'
        ]
        delta_candidates: list[tuple[int, int, Decimal, int, int, Expense, Expense]] = []
        for debit in ordered_debits:
            if debit.pk in used_debits:
                continue
            strong_cc = _is_strong_cc(debit)
            if not strong_cc:
                if _is_known_retail_merchant(debit):
                    continue
                if debit.channel not in ('UPI', 'IMPS', 'NETBANKING', 'AUTO_DEBIT', 'OTHER'):
                    continue
            for c in card_credits:
                if debit.payment_source_id and c.payment_source_id == debit.payment_source_id:
                    continue
                gap = abs((c.txn_date - debit.txn_date).days)
                if gap > SETTLE_WINDOW_DAYS:
                    continue
                diff = c.amount - debit.amount
                if diff > Decimal('0.00'):
                    if strong_cc:
                        cap = cc_cashback_cap(c.amount)
                        ok = diff <= cap and debit.amount >= c.amount * Decimal('0.80')
                    else:
                        cap = min(Decimal('250.00'), (c.amount * Decimal('0.03')).quantize(Decimal('0.01')))
                        ok = gap <= 2 and diff <= cap and debit.amount >= c.amount * Decimal('0.90')
                    if ok:
                        delta_candidates.append((0 if strong_cc else 1, gap, diff, debit.pk, c.pk, debit, c))
                elif strong_cc and Decimal('0.00') < (-diff) <= CC_FEE_MAX:
                    delta_candidates.append((0, gap, -diff, debit.pk, c.pk, debit, c))

        delta_candidates.sort(key=lambda item: item[:5])
        for _, _, _, _, _, debit, credit in delta_candidates:
            if debit.pk in used_debits or credit.pk in used_credits:
                continue
            pair_legs(debit, credit, bill)

    # Pass 3 — Statement total/paid/SKIP-line matching & explicit CC bill-pay fallback.
    if bill:
        for debit in ordered_debits:
            if debit.pk in used_debits or debit.category_source in ('USER', 'MATCH'):
                continue
            strong_cc = _is_strong_cc(debit)
            matching_st = next(
                (st for st in statements if _statement_paid_by(st, debit, window, strong_cc=strong_cc)),
                None,
            )
            if not matching_st and skip_payment_lines:
                matching_line = next(
                    (
                        ln for ln in skip_payment_lines
                        if abs((ln.txn_date - debit.txn_date).days) <= SETTLE_WINDOW_DAYS
                        and _amount_matches_cc_bill(debit.amount, ln.amount, strong_cc=strong_cc)
                    ),
                    None,
                )
                if matching_line:
                    matching_st = matching_line.statement
            if matching_st:
                refile(debit, bill, source_tag='MATCH', confidence=1.0)
                used_debits.add(debit.pk)
                settled.append(debit.pk)
                continue
            if strong_cc and (debit.category_id != bill.pk or debit.review_reason):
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
