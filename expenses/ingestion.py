"""Transaction ingestion pipeline, payment source resolution, and self-transfer reconciliation."""
from __future__ import annotations

from collections import defaultdict
import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from django.db import transaction
from django.utils import timezone

from .analytics import live
from .categories import categories_by_name, categorise_expense
from .models import CardStatement, Expense, ExpenseCategory, PaymentSource
from .parsing import ParsedTransaction, mask_sensitive, normalize_merchant

if TYPE_CHECKING:
    from tracker.models import AccountGroup, User

SETTLE_WINDOW_DAYS = 3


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
    if (
        expense.is_emi
        and expense.direction == 'DEBIT'
        and not expense.category
        and expense.emi_component != 'PURCHASE'
        and 'EMI & Loans' in cats
    ):
        expense.category = cats['EMI & Loans']
        expense.category_source = 'KEYWORD'
    expense.save()
    return expense, True


def manual_merchant(expense: Expense) -> None:
    """Recompute display name and deduplication merchant key after a manual user edit."""
    display, key = normalize_merchant(expense.merchant)
    expense.merchant_key = key
    if not expense.merchant_raw:
        expense.merchant_raw = expense.merchant


def _statement_paid_by(statement: CardStatement, debit: Expense, window: datetime.timedelta) -> bool:
    if (
        statement.paid_amount is not None
        and abs(statement.paid_amount - debit.amount) <= Decimal('1.00')
        and statement.paid_at
        and abs((statement.paid_at - debit.txn_date).days) <= window.days
    ):
        return True
    issued = statement.statement_date or statement.created_at.date()
    due = statement.due_date or issued + datetime.timedelta(days=20)
    return (
        statement.total_due is not None
        and abs(statement.total_due - debit.amount) <= Decimal('1.00')
        and issued - window <= debit.txn_date <= due + window
    )


@transaction.atomic
def settle_internal_movements(group: AccountGroup, since: datetime.date) -> list[int]:
    """Re-file money that only moved between the household's own accounts, so it is never counted as spend.

    - A bank debit equal to a card statement's paid / total amount is that card's bill payment
      (the purchases on the card are already counted);
    - A debit matched by an equal credit into another of the household's accounts is a self-transfer.
    Returns the primary keys of re-filed debits.
    """
    cats = categories_by_name(group)
    bill, transfer = cats.get('Credit Card Payment'), cats.get('Transfers')
    window = datetime.timedelta(days=SETTLE_WINDOW_DAYS)
    open_rows = (
        live(group)
        .filter(txn_date__gte=since - window, currency='INR')
        .exclude(source='MANUAL')
        .exclude(category_source__in=('USER', 'MATCH'))
    )
    debits = list(open_rows.filter(direction='DEBIT').exclude(payment_source__kind='CREDIT_CARD'))
    if not debits:
        return []

    statements = list(
        CardStatement.objects.filter(group=group, created_at__date__gte=since - datetime.timedelta(days=60))
        .exclude(status='DUPLICATE')
        .defer('pdf_blob')
    )
    credits = list(
        open_rows.filter(direction='CREDIT', payment_source__isnull=False)
        .select_related('payment_source')
    )
    credits_by_amount: dict[Decimal, list[Expense]] = defaultdict(list)
    for c in credits:
        credits_by_amount[c.amount].append(c)

    settled: list[int] = []
    used_credits: set[int] = set()
    modified: dict[int, Expense] = {}
    now = timezone.now()

    def refile(expense: Expense, category: ExpenseCategory) -> None:
        expense.category = category
        expense.category_source = 'MATCH'
        expense.category_confidence = 1.0
        expense.updated_at = now
        modified[expense.pk] = expense

    for debit in debits:
        matching_st = next((st for st in statements if _statement_paid_by(st, debit, window)), None)
        if bill and matching_st:
            refile(debit, bill)
            settled.append(debit.pk)
            card_credit = next(
                (
                    c for c in credits_by_amount.get(debit.amount, ())
                    if c.pk not in used_credits
                    and c.payment_source_id == matching_st.payment_source_id
                    and abs((c.txn_date - debit.txn_date).days) <= 3
                ),
                None,
            )
            if card_credit:
                used_credits.add(card_credit.pk)
                refile(card_credit, bill)
                if not card_credit.merchant or card_credit.merchant == 'Unknown merchant':
                    card_credit.merchant = 'Credit Card Bill Payment'
            continue
        if not transfer or not debit.payment_source_id:
            continue
        twin = next(
            (
                c for c in credits_by_amount.get(debit.amount, ())
                if c.pk not in used_credits
                and c.payment_source_id != debit.payment_source_id
                and abs((c.txn_date - debit.txn_date).days) <= 3
            ),
            None,
        )
        if twin:
            used_credits.add(twin.pk)
            target_cat = bill if (bill and twin.payment_source and twin.payment_source.kind == 'CREDIT_CARD') else transfer
            refile(debit, target_cat)
            refile(twin, target_cat)
            if target_cat == bill:
                if not twin.merchant or twin.merchant in ('Unknown merchant', 'Unknown'):
                    twin.merchant = 'Credit Card Bill Payment'
            settled.append(debit.pk)

    if modified:
        Expense.objects.bulk_update(
            list(modified.values()),
            ['category', 'category_source', 'category_confidence', 'merchant', 'updated_at'],
        )

    return settled
