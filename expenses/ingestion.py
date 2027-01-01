"""Transaction ingestion pipeline, payment source resolution, and self-transfer reconciliation."""
from __future__ import annotations

import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from django.db import transaction
from django.utils import timezone

from .analytics import live
from .categories import categories_by_name, categorise_expense, has_refund_credit_cue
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
EXACT_AMOUNT_TOLERANCE = Decimal('1.00')
CC_CASHBACK_MAX = Decimal('500.00')
CC_CASHBACK_MIN_CAP = Decimal('50.00')
CC_CASHBACK_RATIO = Decimal('0.05')
CC_NON_EXPLICIT_CASHBACK_MAX = Decimal('250.00')
CC_NON_EXPLICIT_CASHBACK_RATIO = Decimal('0.03')
CC_FEE_MAX = Decimal('25.00')

NON_RETAIL_CATEGORIES = frozenset({'Credit Card Payment', 'Transfers', 'Investments'})
NON_EXPLICIT_CC_CHANNELS = frozenset({'UPI', 'IMPS', 'NETBANKING', 'AUTO_DEBIT', 'OTHER'})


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


_is_known_retail_merchant = is_known_retail_merchant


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


def is_cc_bill_debit_eligible(debit: Expense, *, strong_cc: bool | None = None) -> bool:
    """Return True if *debit* may pair with a transfer/CC-payment credit without swallowing user SPEND."""
    if debit.direction != 'DEBIT':
        return False
    if debit.category_source == 'USER' and debit.category_id and debit.category is not None and debit.category.kind != 'TRANSFER':
        return False
    is_user_transfer = bool(
        debit.category_source == 'USER' and debit.category_id and debit.category is not None and debit.category.kind == 'TRANSFER'
    )
    if strong_cc is None:
        strong_cc = is_strong_cc_expense(debit)
    if debit.payment_source and debit.payment_source.kind == 'CREDIT_CARD':
        if not (is_user_transfer or (debit.channel == 'UPI' and strong_cc)):
            return False
    return True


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
    subs: list[Any] | None = None,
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
    from .subscriptions import match_expense_to_subscription, reconcile_manual_placeholder_for_month

    matched_sub = match_expense_to_subscription(expense, subs=subs)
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
    if matched_sub and expense.source != 'MANUAL':
        reconcile_manual_placeholder_for_month(
            matched_sub, expense.txn_date.year, expense.txn_date.month, trigger_expense=expense,
        )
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

    Returns the primary keys of settled debits.
    """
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
    raw_debits = list(raw_debits_qs)

    # Respect explicit USER SPEND choices and manual SPEND rows (never refile them);
    # allow USER TRANSFER/CC debits, manual TRANSFER/CC/uncategorised debits, and
    # mis-tagged CREDIT_CARD bank UPI CC-bill/USER-transfer debits to pair with credits.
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
    raw_credits = list(raw_credits_qs)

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
            if debit.payment_source_id and c.payment_source_id and c.payment_source_id == debit.payment_source_id:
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
            if c.pk not in used_credits and is_card_payment_credit(c)
        ]
        delta_candidates: list[tuple[int, int, Decimal, int, int, Expense, Expense]] = []
        for debit in ordered_debits:
            if debit.pk in used_debits:
                continue
            strong_cc = is_strong_cc_expense(debit)
            if not strong_cc and is_known_retail_merchant(debit):
                continue
            for c in card_credits:
                if debit.payment_source_id and c.payment_source_id and c.payment_source_id == debit.payment_source_id:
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
        for _, _, _, _, _, debit, credit in delta_candidates:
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
