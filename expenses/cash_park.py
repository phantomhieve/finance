"""Cash Park domain service: ATM/cash withdrawal funding lots and FIFO/targeted spend allocation."""
from __future__ import annotations

import datetime
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any, Iterable

from django.db import connection, transaction
from django.db.models import F, Q, QuerySet, Sum
from django.utils import timezone

from .models import CashParkAllocation, Expense, ExpenseCategory, ManualSubscription, PaymentSource

if TYPE_CHECKING:
    from tracker.models import AccountGroup, User

ZERO = Decimal('0.00')
QUANT = Decimal('0.01')
MAX_AMOUNT = Decimal('9999999999.99')
INVESTMENT_CATEGORY = 'Investments'
CASH_WALLET_LABEL = 'Cash Wallet'


class CashParkError(ValueError):
    """Domain validation error raised on invalid Cash Park operations."""


def _gf(qs: QuerySet, group: AccountGroup | None) -> QuerySet:
    """Scope queryset strictly to `group`; fail closed when `group` is None."""
    if group is None:
        return qs.none()
    return qs.filter(group=group)


def _q2(value: Decimal | str | int | float, *, check_max: bool = True) -> Decimal:
    """Quantize a numeric value to 2 decimal places as Decimal."""
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value).strip())
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise CashParkError('Enter a valid amount.') from exc
    if not dec.is_finite():
        raise CashParkError('Enter a valid amount.')
    if check_max and abs(dec) > MAX_AMOUNT:
        raise CashParkError(f'Amount cannot exceed ₹{MAX_AMOUNT:,.2f}.')
    try:
        quantized = dec.quantize(QUANT)
    except InvalidOperation as exc:
        raise CashParkError('Enter a valid amount.') from exc
    if check_max and abs(quantized) > MAX_AMOUNT:
        raise CashParkError(f'Amount cannot exceed ₹{MAX_AMOUNT:,.2f}.')
    return quantized


def _maybe_lock(qs: QuerySet) -> QuerySet:
    """Acquire row locks inside atomic transactions on non-SQLite databases (PostgreSQL)."""
    if connection.vendor != 'sqlite':
        return qs.select_for_update()
    return qs


def _get_transfers_category(group: AccountGroup) -> ExpenseCategory:
    """Return the household's protected Transfers category, ensuring defaults exist."""
    cat = ExpenseCategory.objects.filter(group=group, name='Transfers').first()
    if cat is not None:
        return cat
    from .categories import ensure_default_categories

    ensure_default_categories(group)
    cat = ExpenseCategory.objects.filter(group=group, name='Transfers').first()
    if cat is not None:
        return cat
    cat, _ = ExpenseCategory.objects.get_or_create(
        group=group,
        name='Transfers',
        defaults={'kind': 'TRANSFER', 'icon': 'swap_horiz', 'hue': 215, 'sort_order': 210},
    )
    return cat


def _live_lots_qs(group: AccountGroup | None) -> QuerySet[Expense]:
    return _gf(
        Expense.objects.filter(
            is_deleted=False,
            refund_of__isnull=True,
            is_cash_park=True,
            direction='DEBIT',
            currency='INR',
        ),
        group,
    )


def _lot_source_label(lot: Expense) -> str:
    if lot.payment_source_id and lot.payment_source:
        return lot.payment_source.short_name
    if lot.channel == 'ATM':
        return 'ATM'
    if lot.channel == 'CASH':
        return 'Cash'
    return lot.get_channel_display() if lot.channel else 'Cash'


def _lot_dict(
    lot: Expense,
    allocated: Decimal,
    *,
    period_start: datetime.date | None = None,
) -> dict[str, Any]:
    net_amt = max(ZERO, lot.net_amount)
    alloc_val = _q2(max(ZERO, allocated))
    closed_val = _q2(max(ZERO, lot.cash_park_closed_amount or ZERO))
    remaining = _q2(max(ZERO, net_amt - alloc_val - closed_val))
    used = min(net_amt, alloc_val + closed_val)
    pct_val = min(100, max(0, round(used / net_amt * 100))) if net_amt > ZERO else 0
    return {
        'id': lot.pk,
        'merchant': lot.merchant,
        'txn_date': lot.txn_date,
        'txn_date_iso': lot.txn_date.isoformat(),
        'amount': net_amt,
        'allocated': alloc_val,
        'closed': closed_val,
        'remaining': remaining,
        'pct': pct_val,
        'is_carryover': bool(period_start is not None and lot.txn_date < period_start),
        'source_label': _lot_source_label(lot),
    }


def _fifo_ordered_lots(qs: QuerySet[Expense]) -> QuerySet[Expense]:
    """Order Cash Park lots deterministically FIFO (oldest txn_date, txn_time NULLS LAST, id)."""
    return qs.order_by('txn_date', F('txn_time').asc(nulls_last=True), 'id')


def get_or_create_cash_payment_source(group: AccountGroup | None) -> PaymentSource | None:
    """Find or create the household's Cash Wallet PaymentSource (kind='CASH')."""
    if group is None:
        return None
    existing = (
        PaymentSource.objects.filter(group=group, kind='CASH', nickname=CASH_WALLET_LABEL)
        .order_by('id')
        .first()
    )
    if existing is not None:
        return existing
    source, created = PaymentSource.objects.get_or_create(
        group=group,
        kind='CASH',
        institution='',
        last4='',
        defaults={'nickname': CASH_WALLET_LABEL, 'is_auto': True},
    )
    if not created and not source.nickname:
        source.nickname = CASH_WALLET_LABEL
        source.save(update_fields=['nickname'])
    return source


def lot_allocated_amount(group: AccountGroup | None, withdrawal_id: int) -> Decimal:
    """Total live Cash Park allocations drawn from a single withdrawal lot."""
    if group is None or not withdrawal_id:
        return ZERO
    res = _gf(
        CashParkAllocation.objects.filter(
            withdrawal_id=withdrawal_id,
            expense__is_deleted=False,
        ),
        group,
    ).aggregate(t=Sum('amount'))['t']
    return _q2(res or ZERO)


def park_withdrawal(expense: Expense) -> Expense:
    """Mark a live INR DEBIT expense as a Cash Park funding lot under Transfers."""
    if expense is None or expense.group_id is None:
        raise CashParkError('Invalid transaction.')
    with transaction.atomic():
        locked = (
            _maybe_lock(Expense.objects.filter(pk=expense.pk, group_id=expense.group_id))
            .first()
        )
        if locked is None or locked.is_deleted:
            raise CashParkError('Transaction not found.')
        if locked.direction != 'DEBIT' or locked.currency != 'INR':
            raise CashParkError('Only INR debit transactions can be moved into Cash Park.')
        if locked.refund_of_id is not None or locked.is_fully_refunded:
            raise CashParkError('Refunded transactions cannot be moved into Cash Park.')
        if CashParkAllocation.objects.filter(
            group_id=locked.group_id,
            expense_id=locked.pk,
            withdrawal__is_deleted=False,
        ).exists():
            raise CashParkError(
                'Unlink Cash Park funding on this expense before moving it to Cash Park.'
            )
        transfers_cat = _get_transfers_category(locked.group)
        if not locked.is_cash_park:
            locked.is_cash_park = True
            locked.cash_park_closed_amount = ZERO
        locked.category = transfers_cat
        locked.category_source = 'MATCH'
        locked.category_confidence = 1.0
        locked.review_reason = ''
        locked.manual_subscription = None
        locked.save(
            update_fields=[
                'is_cash_park',
                'cash_park_closed_amount',
                'category',
                'category_source',
                'category_confidence',
                'review_reason',
                'manual_subscription',
                'updated_at',
            ]
        )
        Expense.objects.filter(
            group_id=locked.group_id,
            paired_expense_id=locked.pk,
        ).update(paired_expense=None, updated_at=timezone.now())
        # Sync caller's in-memory instance
        expense.is_cash_park = locked.is_cash_park
        expense.cash_park_closed_amount = locked.cash_park_closed_amount
        expense.category = locked.category
        expense.category_source = locked.category_source
        expense.category_confidence = locked.category_confidence
        expense.review_reason = locked.review_reason
        expense.manual_subscription = None
        return locked


def unpark_withdrawal(expense: Expense) -> Expense:
    """Remove a withdrawal lot from Cash Park (strictly blocked while allocated > 0)."""
    if expense is None or expense.group_id is None:
        raise CashParkError('Invalid transaction.')
    with transaction.atomic():
        locked = (
            _maybe_lock(Expense.objects.filter(pk=expense.pk, group_id=expense.group_id))
            .first()
        )
        if locked is None or locked.is_deleted:
            raise CashParkError('Transaction not found.')
        if not locked.is_cash_park:
            return locked

        allocated = (
            CashParkAllocation.objects.filter(
                group_id=locked.group_id,
                withdrawal_id=locked.pk,
                expense__is_deleted=False,
            ).aggregate(t=Sum('amount'))['t']
            or ZERO
        )
        if allocated > ZERO:
            raise CashParkError(
                f'Unlink all ₹{allocated:,.0f} of Cash Park allocations before removing this withdrawal from Cash Park.'
            )

        # Clean up any dangling allocations pointing to soft-deleted expenses
        CashParkAllocation.objects.filter(
            group_id=locked.group_id,
            withdrawal_id=locked.pk,
        ).delete()

        locked.is_cash_park = False
        locked.cash_park_closed_amount = ZERO
        if locked.category_id:
            cat = ExpenseCategory.objects.filter(pk=locked.category_id).first()
            if cat is not None and cat.name == 'Transfers':
                locked.category = None
                locked.category_source = 'NONE'
                locked.category_confidence = None
        locked.save(
            update_fields=[
                'is_cash_park',
                'cash_park_closed_amount',
                'category',
                'category_source',
                'category_confidence',
                'updated_at',
            ]
        )
        expense.is_cash_park = False
        expense.cash_park_closed_amount = ZERO
        expense.category = locked.category
        expense.category_source = locked.category_source
        expense.category_confidence = locked.category_confidence
        return locked


def open_cash_park_lots(
    group: AccountGroup | None,
    period_start: datetime.date | None = None,
) -> list[dict[str, Any]]:
    """Return all live Cash Park lots with remaining > 0 in FIFO order."""
    if group is None:
        return []
    lots = list(_fifo_ordered_lots(_live_lots_qs(group)).select_related('payment_source'))
    if not lots:
        return []
    lot_ids = [w.pk for w in lots]
    alloc_map: dict[int, Decimal] = {
        wid: (tot or ZERO)
        for wid, tot in _gf(
            CashParkAllocation.objects.filter(
                withdrawal_id__in=lot_ids,
                expense__is_deleted=False,
            ),
            group,
        )
        .values('withdrawal_id')
        .annotate(t=Sum('amount'))
        .values_list('withdrawal_id', 't')
    }
    open_lots: list[dict[str, Any]] = []
    for lot in lots:
        info = _lot_dict(lot, alloc_map.get(lot.pk, ZERO), period_start=period_start)
        if info['remaining'] > ZERO:
            open_lots.append(info)
    return open_lots


def cash_park_summary(
    group: AccountGroup | None,
    start: datetime.date,
    end: datetime.date,
) -> dict[str, Any]:
    """Compute cumulative open Cash Park pool + period metrics for [start, end]."""
    empty: dict[str, Any] = {
        'available_balance': ZERO,
        'total_open_withdrawn': ZERO,
        'total_open_allocated': ZERO,
        'open_lot_count': 0,
        'period_withdrawn': ZERO,
        'period_allocated': ZERO,
        'period_spent_from_cash_park': ZERO,
        'period_closed': ZERO,
        'period_remaining': ZERO,
        'allocated_pct': 0,
        'open_lots': [],
        'has_activity': False,
    }
    if group is None:
        return empty

    lots = list(_fifo_ordered_lots(_live_lots_qs(group)).select_related('payment_source'))
    if not lots:
        return empty

    lot_ids = [w.pk for w in lots]
    alloc_map: dict[int, Decimal] = {
        wid: (tot or ZERO)
        for wid, tot in _gf(
            CashParkAllocation.objects.filter(
                withdrawal_id__in=lot_ids,
                expense__is_deleted=False,
            ),
            group,
        )
        .values('withdrawal_id')
        .annotate(t=Sum('amount'))
        .values_list('withdrawal_id', 't')
    }

    open_lots: list[dict[str, Any]] = []
    period_lots: list[dict[str, Any]] = []
    relevant_lots: dict[int, dict[str, Any]] = {}

    for lot in lots:
        info = _lot_dict(lot, alloc_map.get(lot.pk, ZERO), period_start=start)
        in_period = start <= lot.txn_date <= end
        if info['remaining'] > ZERO:
            open_lots.append(info)
            relevant_lots[lot.pk] = info
        if in_period:
            period_lots.append(info)
            relevant_lots[lot.pk] = info

    available_balance = _q2(sum((l['remaining'] for l in open_lots), ZERO), check_max=False)
    total_open_withdrawn = _q2(sum((l['amount'] for l in open_lots), ZERO), check_max=False)
    total_open_allocated = _q2(sum((l['allocated'] for l in open_lots), ZERO), check_max=False)

    period_withdrawn = _q2(sum((l['amount'] for l in period_lots), ZERO), check_max=False)
    period_allocated = _q2(sum((l['allocated'] for l in period_lots), ZERO), check_max=False)
    period_closed = _q2(sum((l['closed'] for l in period_lots), ZERO), check_max=False)
    period_remaining = _q2(sum((l['remaining'] for l in period_lots), ZERO), check_max=False)

    period_spent = (
        _gf(
            CashParkAllocation.objects.filter(
                withdrawal__is_deleted=False,
                withdrawal__is_cash_park=True,
                expense__is_deleted=False,
                expense__refund_of__isnull=True,
                expense__txn_date__gte=start,
                expense__txn_date__lte=end,
            ),
            group,
        ).aggregate(t=Sum('amount'))['t']
        or ZERO
    )
    period_spent = _q2(period_spent, check_max=False)

    rel_withdrawn = sum((l['amount'] for l in relevant_lots.values()), ZERO)
    rel_used = sum((l['allocated'] + l['closed'] for l in relevant_lots.values()), ZERO)
    allocated_pct = (
        min(100, max(0, round(rel_used / rel_withdrawn * 100)))
        if rel_withdrawn > ZERO
        else 0
    )

    open_lot_count = len(open_lots)
    return {
        'available_balance': available_balance,
        'total_open_withdrawn': total_open_withdrawn,
        'total_open_allocated': total_open_allocated,
        'open_lot_count': open_lot_count,
        'period_withdrawn': period_withdrawn,
        'period_allocated': period_allocated,
        'period_spent_from_cash_park': period_spent,
        'period_closed': period_closed,
        'period_remaining': period_remaining,
        'allocated_pct': allocated_pct,
        'open_lots': open_lots,
        'has_activity': bool(available_balance > ZERO or period_withdrawn > ZERO or open_lot_count > 0),
    }


def _locked_open_lots(
    group: AccountGroup,
    *,
    preferred_withdrawal_id: int | None = None,
    strict_lot: bool = False,
) -> tuple[list[list[Any]], Decimal]:
    """Lock live Cash Park lots inside an active transaction and return ([[lot, remaining], ...], total)."""
    # Lock plain Expense rows without nullable select_related joins (PostgreSQL FOR UPDATE safe)
    lots = list(_maybe_lock(_fifo_ordered_lots(_live_lots_qs(group))))
    if preferred_withdrawal_id is not None:
        preferred = next((w for w in lots if w.pk == preferred_withdrawal_id), None)
        if preferred is None:
            raise CashParkError('Selected Cash Park withdrawal was not found.')
        if strict_lot:
            lots = [preferred]
        else:
            lots = [preferred] + [w for w in lots if w.pk != preferred_withdrawal_id]

    if not lots:
        return [], ZERO

    lot_ids = [w.pk for w in lots]
    alloc_map: dict[int, Decimal] = {
        wid: (tot or ZERO)
        for wid, tot in _gf(
            CashParkAllocation.objects.filter(
                withdrawal_id__in=lot_ids,
                expense__is_deleted=False,
            ),
            group,
        )
        .values('withdrawal_id')
        .annotate(t=Sum('amount'))
        .values_list('withdrawal_id', 't')
    }

    available_lots: list[list[Any]] = []
    total_available = ZERO
    for lot in lots:
        allocated = _q2(alloc_map.get(lot.pk, ZERO))
        closed = _q2(max(ZERO, lot.cash_park_closed_amount or ZERO))
        rem = _q2(max(ZERO, lot.net_amount - allocated - closed))
        if rem > ZERO:
            available_lots.append([lot, rem])
            total_available += rem
    return available_lots, _q2(total_available, check_max=False)


def _parse_split_date(raw: Any, fallback: datetime.date) -> datetime.date:
    if raw is None or raw == '':
        return fallback
    if isinstance(raw, datetime.datetime):
        return raw.date()
    if isinstance(raw, datetime.date):
        return raw
    if isinstance(raw, str):
        raw_s = raw.strip()
        if not raw_s:
            return fallback
        try:
            d = datetime.date.fromisoformat(raw_s)
        except ValueError as exc:
            raise CashParkError(f'Invalid date "{raw_s}".') from exc
        if not (2000 <= d.year <= 2099):
            raise CashParkError(f'Date "{raw_s}" is out of range.')
        return d
    raise CashParkError('Invalid date.')


def _resolve_spend_category(
    group: AccountGroup,
    cat_or_id: ExpenseCategory | int | str | None,
) -> ExpenseCategory | None:
    if cat_or_id is None or cat_or_id == '':
        return None
    if isinstance(cat_or_id, ExpenseCategory):
        if cat_or_id.group_id != group.pk:
            raise CashParkError('Invalid spending category.')
        cat = cat_or_id
    else:
        try:
            cid = int(cat_or_id)
        except (TypeError, ValueError) as exc:
            raise CashParkError('Invalid spending category.') from exc
        cat = ExpenseCategory.objects.filter(group=group, pk=cid).first()
        if cat is None:
            raise CashParkError('Invalid spending category.')
    if cat.kind != 'SPEND':
        raise CashParkError(
            f'Cash Park can only fund spending categories (not "{cat.name}").'
        )
    return cat


def _resolve_manual_sub(
    group: AccountGroup,
    sub_or_id: ManualSubscription | int | str | None,
) -> ManualSubscription | None:
    if sub_or_id is None or sub_or_id == '':
        return None
    if isinstance(sub_or_id, ManualSubscription):
        if sub_or_id.group_id != group.pk:
            raise CashParkError('Invalid recurring bill.')
        sub = sub_or_id
    else:
        try:
            sid = int(sub_or_id)
        except (TypeError, ValueError) as exc:
            raise CashParkError('Invalid recurring bill.') from exc
        sub = (
            ManualSubscription.objects.filter(group=group, pk=sid)
            .select_related('category', 'payment_source')
            .first()
        )
        if sub is None:
            raise CashParkError('Invalid recurring bill.')
    if sub.category_id and sub.category and sub.category.kind != 'SPEND':
        raise CashParkError(
            f'Cash Park can only fund spending subscriptions (not "{sub.category.name}").'
        )
    return sub


def allocate_new_expenses_from_cash_park(
    group: AccountGroup | None,
    splits: Iterable[dict[str, Any]],
    *,
    preferred_withdrawal_id: int | None = None,
    strict_lot: bool = False,
    user: User | None = None,
) -> dict[str, Any]:
    """Atomically create 1+ cash SPEND expenses and allocate them FIFO (or from preferred lot) out of Cash Park."""
    if group is None:
        raise CashParkError('Household group is required.')

    raw_splits = list(splits or [])
    if not raw_splits:
        raise CashParkError('Add at least one cash expense split.')

    today = timezone.localdate()
    validated: list[dict[str, Any]] = []
    total_requested = ZERO

    for item in raw_splits:
        amt = _q2(item.get('amount'))
        if amt <= ZERO:
            raise CashParkError('Each split amount must be greater than zero.')

        sub = _resolve_manual_sub(
            group,
            item.get('manual_subscription') or item.get('manual_subscription_id'),
        )
        cat = _resolve_spend_category(
            group,
            item.get('category') if item.get('category') is not None else item.get('category_id'),
        )
        if cat is None and sub is not None and sub.category_id:
            cat = _resolve_spend_category(group, sub.category)

        merchant = (item.get('merchant') or '').strip()
        if not merchant and sub is not None:
            merchant = sub.name
        if not merchant:
            raise CashParkError('Enter a merchant or description for each split.')

        txn_date = _parse_split_date(item.get('txn_date'), today)
        notes = (item.get('notes') or '').strip()[:255]
        member = item.get('member') or user

        validated.append({
            'merchant': merchant[:120],
            'amount': amt,
            'category': cat,
            'txn_date': txn_date,
            'notes': notes,
            'sub': sub,
            'member': member,
        })
        total_requested += amt

    total_requested = _q2(total_requested, check_max=False)

    from .ingestion import manual_merchant
    from .subscriptions import log_manual_subscription_expense

    with transaction.atomic():
        available_lots, total_available = _locked_open_lots(
            group,
            preferred_withdrawal_id=preferred_withdrawal_id,
            strict_lot=strict_lot,
        )
        if total_available <= ZERO:
            raise CashParkError('No unallocated balance remaining in Cash Park.')
        if total_requested > total_available:
            raise CashParkError(
                f'Requested ₹{total_requested:,.2f} exceeds available Cash Park balance (₹{total_available:,.2f}).'
            )

        cash_source = get_or_create_cash_payment_source(group)
        created_expenses: list[Expense] = []
        pending_allocs: list[CashParkAllocation] = []

        for row in validated:
            sub: ManualSubscription | None = row['sub']
            cat: ExpenseCategory | None = row['category']
            amt: Decimal = row['amount']
            txn_date: datetime.date = row['txn_date']

            if sub is not None:
                exp, _ = log_manual_subscription_expense(
                    sub,
                    user,
                    txn_date.year,
                    txn_date.month,
                    amount=amt,
                    notes=row['notes'],
                    txn_date=txn_date,
                )
                update_fields = ['channel', 'payment_source', 'updated_at']
                exp.channel = 'CASH'
                exp.payment_source = cash_source
                if row['merchant'] and row['merchant'] != exp.merchant:
                    exp.merchant = row['merchant']
                    manual_merchant(exp)
                    update_fields.extend(['merchant', 'merchant_key', 'merchant_raw'])
                if cat is not None and exp.category_id != cat.pk:
                    exp.category = cat
                    exp.category_source = 'USER'
                    exp.category_confidence = 1.0
                    update_fields.extend(['category', 'category_source', 'category_confidence'])
                exp.save(update_fields=update_fields)
            else:
                exp = Expense(
                    group=group,
                    amount=amt,
                    currency='INR',
                    direction='DEBIT',
                    txn_date=txn_date,
                    merchant=row['merchant'],
                    category=cat,
                    category_source='USER' if cat is not None else 'NONE',
                    category_confidence=1.0 if cat is not None else None,
                    payment_source=cash_source,
                    channel='CASH',
                    notes=row['notes'],
                    source='MANUAL',
                    member=row['member'],
                    created_by=user,
                )
                manual_merchant(exp)
                exp.save()

            created_expenses.append(exp)

            need = amt
            for slot in available_lots:
                if need <= ZERO:
                    break
                lot_obj, lot_rem = slot[0], slot[1]
                if lot_rem <= ZERO:
                    continue
                take = min(need, lot_rem)
                pending_allocs.append(
                    CashParkAllocation(
                        group=group,
                        withdrawal=lot_obj,
                        expense=exp,
                        amount=take,
                        created_by=user,
                    )
                )
                slot[1] = _q2(lot_rem - take)
                need = _q2(need - take)

            if need > ZERO:
                raise CashParkError('Insufficient Cash Park balance to complete allocation.')

        CashParkAllocation.objects.bulk_create(pending_allocs)

    return {
        'expenses': created_expenses,
        'allocations': pending_allocs,
        'allocated_total': total_requested,
        'available_balance': _q2(total_available - total_requested, check_max=False),
    }


def link_existing_expense_to_cash_park(
    group: AccountGroup | None,
    expense: Expense,
    *,
    amount: Decimal | str | int | None = None,
    preferred_withdrawal_id: int | None = None,
    strict_lot: bool = False,
    user: User | None = None,
) -> dict[str, Any]:
    """Fund an existing live DEBIT SPEND expense from open Cash Park lots (up to min(unfunded, available))."""
    if group is None or expense is None or expense.group_id != group.pk:
        raise CashParkError('Expense not found in this household.')

    with transaction.atomic():
        locked_exp = (
            _maybe_lock(Expense.objects.filter(pk=expense.pk, group_id=group.pk))
            .first()
        )
        if locked_exp is None or locked_exp.is_deleted or locked_exp.refund_of_id is not None:
            raise CashParkError('Expense not found.')
        if locked_exp.is_cash_park:
            raise CashParkError('Cannot fund a Cash Park withdrawal from Cash Park.')
        if locked_exp.direction != 'DEBIT' or locked_exp.currency != 'INR':
            raise CashParkError('Only INR debit expenses can be funded from Cash Park.')
        if locked_exp.category_id is not None:
            cat = ExpenseCategory.objects.filter(pk=locked_exp.category_id).first()
            if cat is not None and cat.kind != 'SPEND':
                raise CashParkError(
                    f'Cash Park can only fund spending expenses (not "{cat.name}").'
                )

        existing_allocs = {
            a.withdrawal_id: a
            for a in _maybe_lock(
                CashParkAllocation.objects.filter(
                    group=group,
                    expense=locked_exp,
                    withdrawal__is_deleted=False,
                )
            )
        }
        already_funded = _q2(sum((a.amount for a in existing_allocs.values()), ZERO))
        unfunded = _q2(max(ZERO, locked_exp.net_amount - already_funded))
        if unfunded <= ZERO:
            raise CashParkError('This expense is already fully funded from Cash Park.')

        available_lots, total_available = _locked_open_lots(
            group,
            preferred_withdrawal_id=preferred_withdrawal_id,
            strict_lot=strict_lot,
        )
        if total_available <= ZERO:
            raise CashParkError('No unallocated balance remaining in Cash Park.')

        if amount is None or amount == '':
            target = min(unfunded, total_available)
        else:
            target = _q2(amount)
            if target <= ZERO:
                raise CashParkError('Amount must be greater than zero.')
            if target > unfunded:
                raise CashParkError(
                    f'Amount ₹{target:,.2f} exceeds unfunded portion of this expense (₹{unfunded:,.2f}).'
                )
            if target > total_available:
                raise CashParkError(
                    f'Amount ₹{target:,.2f} exceeds available Cash Park balance (₹{total_available:,.2f}).'
                )

        need = target
        touched: list[CashParkAllocation] = []
        new_allocs: list[CashParkAllocation] = []
        for slot in available_lots:
            if need <= ZERO:
                break
            lot_obj, lot_rem = slot[0], slot[1]
            if lot_rem <= ZERO:
                continue
            take = min(need, lot_rem)
            prev = existing_allocs.get(lot_obj.pk)
            if prev is not None:
                prev.amount = _q2(prev.amount + take)
                prev.save(update_fields=['amount'])
                touched.append(prev)
            else:
                alloc = CashParkAllocation(
                    group=group,
                    withdrawal=lot_obj,
                    expense=locked_exp,
                    amount=take,
                    created_by=user,
                )
                new_allocs.append(alloc)
                touched.append(alloc)
            slot[1] = _q2(lot_rem - take)
            need = _q2(need - take)

        if new_allocs:
            CashParkAllocation.objects.bulk_create(new_allocs)

    return {
        'expense': locked_exp,
        'allocations': touched,
        'linked_amount': target,
        'available_balance': _q2(total_available - target, check_max=False),
    }


def unlink_cash_park_allocation(group: AccountGroup | None, allocation_id: int) -> dict[str, Any]:
    """Delete a CashParkAllocation link only (spend expense stays intact; Cash Park balance increases)."""
    if group is None:
        raise CashParkError('Household group is required.')
    with transaction.atomic():
        alloc = (
            _gf(
                CashParkAllocation.objects.select_related('withdrawal', 'expense'),
                group,
            )
            .filter(pk=allocation_id)
            .first()
        )
        if alloc is None:
            raise CashParkError('Cash Park allocation not found.')
        info = {
            'allocation_id': alloc.pk,
            'amount': alloc.amount,
            'withdrawal_id': alloc.withdrawal_id,
            'expense_id': alloc.expense_id,
            'merchant': alloc.expense.merchant if alloc.expense_id else '',
        }
        alloc.delete()
        return info


def trim_cash_park_allocations_to(expense: Expense, max_amount: Decimal) -> Decimal:
    """LIFO-trim or delete CashParkAllocations on `expense` so funded total <= max_amount. Returns returned amount."""
    if expense is None or expense.pk is None or expense.group_id is None:
        return ZERO
    cap = _q2(max(ZERO, max_amount))
    with transaction.atomic():
        allocs = list(
            _maybe_lock(
                CashParkAllocation.objects.filter(
                    group_id=expense.group_id,
                    expense_id=expense.pk,
                )
            ).order_by('-created_at', '-id')
        )
        if not allocs:
            return ZERO
        current_total = _q2(sum((a.amount for a in allocs), ZERO))
        if current_total <= cap:
            return ZERO
        excess = _q2(current_total - cap)
        returned = ZERO
        for alloc in allocs:
            if excess <= ZERO:
                break
            if alloc.amount <= excess:
                returned += alloc.amount
                excess = _q2(excess - alloc.amount)
                alloc.delete()
            else:
                alloc.amount = _q2(alloc.amount - excess)
                alloc.save(update_fields=['amount'])
                returned += excess
                excess = ZERO
        return _q2(returned)


def cleanup_allocations_for_soft_deleted_expense(expense: Expense) -> int:
    """Delete CashParkAllocation links for a soft-deleted expense (child spend OR parent ATM lot).

    When a child spend is soft-deleted, its parent ATM lot(s) recover their balance.
    When a parent ATM lot is soft-deleted, only the allocation links are removed — real spend rows stay intact.
    """
    if expense is None or expense.pk is None or expense.group_id is None:
        return 0
    deleted_cnt, _ = (
        CashParkAllocation.objects.filter(group_id=expense.group_id)
        .filter(Q(expense_id=expense.pk) | Q(withdrawal_id=expense.pk))
        .delete()
    )
    return deleted_cnt


def cleanup_allocations_for_soft_deleted_expenses(
    group: AccountGroup | None,
    expense_ids: Iterable[int],
) -> int:
    """Batch delete CashParkAllocation links for multiple soft-deleted expenses in O(1) queries."""
    ids = [int(i) for i in expense_ids if i]
    if group is None or not ids:
        return 0
    deleted_cnt, _ = (
        _gf(CashParkAllocation.objects, group)
        .filter(Q(expense_id__in=ids) | Q(withdrawal_id__in=ids))
        .delete()
    )
    return deleted_cnt


def close_cash_park_remainder(
    group: AccountGroup | None,
    withdrawal: Expense,
    *,
    amount: Decimal | str | int | None = None,
    reopen: bool = False,
) -> Expense:
    """Reversibly close leftover cash (e.g. CDM redeposit) on a Cash Park lot, or reopen closed balance."""
    if group is None or withdrawal is None or withdrawal.group_id != group.pk:
        raise CashParkError('Cash Park withdrawal not found.')

    with transaction.atomic():
        locked = (
            _maybe_lock(Expense.objects.filter(pk=withdrawal.pk, group_id=group.pk))
            .first()
        )
        if locked is None or locked.is_deleted or not locked.is_cash_park:
            raise CashParkError('Cash Park withdrawal not found.')

        if reopen:
            locked.cash_park_closed_amount = ZERO
            locked.save(update_fields=['cash_park_closed_amount', 'updated_at'])
            withdrawal.cash_park_closed_amount = ZERO
            return locked

        allocated = (
            CashParkAllocation.objects.filter(
                group=group,
                withdrawal=locked,
                expense__is_deleted=False,
            ).aggregate(t=Sum('amount'))['t']
            or ZERO
        )
        current_closed = _q2(max(ZERO, locked.cash_park_closed_amount or ZERO))
        remaining = _q2(max(ZERO, locked.net_amount - allocated - current_closed))
        if remaining <= ZERO:
            raise CashParkError('This Cash Park withdrawal has no remaining balance to close.')

        if amount is None or amount == '':
            close_delta = remaining
        else:
            close_delta = _q2(amount)
            if close_delta <= ZERO:
                raise CashParkError('Close amount must be greater than zero.')
            if close_delta > remaining:
                raise CashParkError(
                    f'Close amount ₹{close_delta:,.2f} exceeds remaining balance (₹{remaining:,.2f}).'
                )

        locked.cash_park_closed_amount = _q2(current_closed + close_delta)
        locked.save(update_fields=['cash_park_closed_amount', 'updated_at'])
        withdrawal.cash_park_closed_amount = locked.cash_park_closed_amount
        return locked


def _format_funded_tooltip(sources: list[dict[str, Any]]) -> str:
    if not sources:
        return ''
    if len(sources) == 1:
        s = sources[0]
        dt: datetime.date = s['withdrawal_date']
        date_str = f'{dt.day} {dt.strftime("%b")}'
        merch = (s['withdrawal_merchant'] or '').strip()
        if not merch or merch.lower() in ('atm cash withdrawal', 'cash withdrawal'):
            return f'Funded from {date_str} ATM withdrawal'
        return f'Funded from {date_str} {merch}'
    parts = [f'{s["withdrawal_date"].day} {s["withdrawal_date"].strftime("%b")}' for s in sources[:3]]
    suffix = '…' if len(sources) > 3 else ''
    return f'Funded from {len(sources)} Cash Park lots ({", ".join(parts)}{suffix})'


def annotate_feed_cash_park(rows: list[Expense], group: AccountGroup | None) -> list[Expense]:
    """Attach cp_* Cash Park display attributes onto ledger feed rows in at most 2 batched queries."""
    for e in rows:
        e.cp_allocated = ZERO
        e.cp_closed = ZERO
        e.cp_remaining = ZERO
        e.cp_pct = 0
        e.cp_allocations = []
        e.cp_funded_amount = ZERO
        e.cp_is_funded = False
        e.cp_funded_sources = []
        e.cp_funded_tooltip = ''

    if not rows or group is None:
        return rows

    lot_ids = [e.pk for e in rows if e.is_cash_park and e.pk]
    spend_ids = [e.pk for e in rows if not e.is_cash_park and e.direction == 'DEBIT' and e.pk]

    out_by_wdl: dict[int, list[CashParkAllocation]] = defaultdict(list)
    if lot_ids:
        for alloc in (
            _gf(
                CashParkAllocation.objects.filter(
                    withdrawal_id__in=lot_ids,
                    expense__is_deleted=False,
                ),
                group,
            )
            .select_related('expense', 'expense__category')
            .order_by('expense__txn_date', 'id')
        ):
            out_by_wdl[alloc.withdrawal_id].append(alloc)

    in_by_exp: dict[int, list[CashParkAllocation]] = defaultdict(list)
    if spend_ids:
        for alloc in (
            _gf(
                CashParkAllocation.objects.filter(
                    expense_id__in=spend_ids,
                    withdrawal__is_deleted=False,
                ),
                group,
            )
            .select_related('withdrawal')
            .order_by('withdrawal__txn_date', 'id')
        ):
            in_by_exp[alloc.expense_id].append(alloc)

    for e in rows:
        if e.is_cash_park:
            alloc_list = out_by_wdl.get(e.pk, [])
            allocated = _q2(sum((a.amount for a in alloc_list), ZERO))
            closed = _q2(max(ZERO, e.cash_park_closed_amount or ZERO))
            net_amt = max(ZERO, e.net_amount)
            remaining = _q2(max(ZERO, net_amt - allocated - closed))
            used = min(net_amt, allocated + closed)
            e.cp_allocated = allocated
            e.cp_closed = closed
            e.cp_remaining = remaining
            e.cp_pct = min(100, max(0, round(used / net_amt * 100))) if net_amt > ZERO else 0
            e.cp_allocations = [
                {
                    'id': a.pk,
                    'expense_id': a.expense_id,
                    'merchant': a.expense.merchant,
                    'txn_date': a.expense.txn_date,
                    'amount': a.amount,
                    'category_name': (
                        a.expense.category.name
                        if a.expense.category_id and a.expense.category
                        else 'Uncategorised'
                    ),
                }
                for a in alloc_list
            ]
        elif e.direction == 'DEBIT':
            src_list = in_by_exp.get(e.pk, [])
            if src_list:
                funded = _q2(sum((a.amount for a in src_list), ZERO))
                sources_payload = [
                    {
                        'allocation_id': a.pk,
                        'withdrawal_id': a.withdrawal_id,
                        'withdrawal_date': a.withdrawal.txn_date,
                        'withdrawal_merchant': a.withdrawal.merchant,
                        'amount': a.amount,
                    }
                    for a in src_list
                ]
                e.cp_funded_amount = funded
                e.cp_is_funded = funded > ZERO
                e.cp_funded_sources = sources_payload
                e.cp_funded_tooltip = _format_funded_tooltip(sources_payload)

    return rows


def linkable_cash_expenses(
    group: AccountGroup | None,
    start: datetime.date,
    end: datetime.date,
    *,
    limit: int = 25,
    hide_investments: bool = False,
) -> list[dict[str, Any]]:
    """Return up to `limit` recent unlinked/partially-funded manual/cash SPEND debits for Tab 2."""
    if group is None:
        return []
    qs = (
        _gf(
            Expense.objects.filter(
                is_deleted=False,
                refund_of__isnull=True,
                direction='DEBIT',
                currency='INR',
                is_cash_park=False,
                txn_date__gte=start,
                txn_date__lte=end,
            ),
            group,
        )
        .filter(Q(category__isnull=True) | Q(category__kind='SPEND'))
        .filter(Q(source='MANUAL') | Q(channel='CASH') | Q(payment_source__kind='CASH'))
        .select_related('category', 'manual_subscription')
        .order_by('-txn_date', '-id')
    )
    if hide_investments:
        qs = qs.exclude(category__name=INVESTMENT_CATEGORY)

    candidates = list(qs[: max(limit * 3, 75)])
    if not candidates:
        return []

    cand_ids = [e.pk for e in candidates]
    funded_map: dict[int, Decimal] = {
        eid: _q2(tot or ZERO)
        for eid, tot in _gf(
            CashParkAllocation.objects.filter(
                expense_id__in=cand_ids,
                withdrawal__is_deleted=False,
            ),
            group,
        )
        .values('expense_id')
        .annotate(t=Sum('amount'))
        .values_list('expense_id', 't')
    }

    out: list[dict[str, Any]] = []
    for e in candidates:
        net = max(ZERO, e.net_amount)
        if net <= ZERO:
            continue
        funded = funded_map.get(e.pk, ZERO)
        unfunded = _q2(max(ZERO, net - funded))
        if unfunded <= ZERO:
            continue
        out.append({
            'id': e.pk,
            'merchant': e.merchant,
            'txn_date': e.txn_date,
            'txn_date_iso': e.txn_date.isoformat(),
            'amount': net,
            'funded': funded,
            'unfunded': unfunded,
            'category_name': e.category.name if e.category_id and e.category else 'Uncategorised',
            'category_id': e.category_id,
            'manual_sub_name': (
                e.manual_subscription.name
                if e.manual_subscription_id and e.manual_subscription
                else ''
            ),
        })
        if len(out) >= limit:
            break
    return out
