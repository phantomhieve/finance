"""Transaction ingestion pipeline and payment source resolution (settlement re-exported from .settlement)."""
from __future__ import annotations

import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from .categories import categories_by_name, categorise_expense
from .models import CardStatement, Expense, ExpenseCategory, PaymentSource
from .parsing import (
    ParsedTransaction,
    is_cc_bill_payment,
    mask_sensitive,
    normalize_merchant,
)
from .settlement import (
    CC_CASHBACK_MAX as CC_CASHBACK_MAX,
    CC_CASHBACK_MIN_CAP as CC_CASHBACK_MIN_CAP,
    CC_CASHBACK_RATIO as CC_CASHBACK_RATIO,
    CC_FEE_MAX as CC_FEE_MAX,
    CC_NON_EXPLICIT_CASHBACK_MAX as CC_NON_EXPLICIT_CASHBACK_MAX,
    CC_NON_EXPLICIT_CASHBACK_RATIO as CC_NON_EXPLICIT_CASHBACK_RATIO,
    EXACT_AMOUNT_TOLERANCE as EXACT_AMOUNT_TOLERANCE,
    NON_EXPLICIT_CC_CHANNELS as NON_EXPLICIT_CC_CHANNELS,
    NON_RETAIL_CATEGORIES as NON_RETAIL_CATEGORIES,
    SETTLE_WINDOW_DAYS as SETTLE_WINDOW_DAYS,
    TRANSFER_CATEGORY_NAMES as TRANSFER_CATEGORY_NAMES,
    _amount_matches_cc_bill as _amount_matches_cc_bill,
    _statement_paid_by as _statement_paid_by,
    cc_cashback_cap as cc_cashback_cap,
    is_card_payment_credit as is_card_payment_credit,
    is_card_refund_credit as is_card_refund_credit,
    is_cc_bill_debit_eligible as is_cc_bill_debit_eligible,
    is_known_retail_merchant as is_known_retail_merchant,
    is_strong_cc_expense as is_strong_cc_expense,
    is_transfer_category as is_transfer_category,
    match_cc_bill_delta as match_cc_bill_delta,
    score_cc_bill_candidates as score_cc_bill_candidates,
    settle_internal_movements as settle_internal_movements,
    upgrade_paired_cc_debit as upgrade_paired_cc_debit,
)

if TYPE_CHECKING:
    from tracker.models import AccountGroup, User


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
        merchant = 'ATM Cash Withdrawal'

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
    is_auto_cash_park = (
        expense.channel == 'ATM'
        and expense.direction == 'DEBIT'
        and expense.currency == 'INR'
    )
    if is_auto_cash_park:
        transfers_cat = cats.get('Transfers')
        if transfers_cat is None:
            from .cash_park import _get_transfers_category

            transfers_cat = _get_transfers_category(group)
        expense.is_cash_park = True
        expense.category = transfers_cat
        expense.category_source = 'MATCH'
        expense.category_confidence = 1.0
        expense.review_reason = ''
        matched_sub = None
    else:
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
        from .subscriptions import reconcile_manual_placeholder_for_month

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
