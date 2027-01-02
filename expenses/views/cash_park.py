"""Cash Park endpoints: allocate splits, link existing cash spends, add lots, unlink, toggle, and close/reopen."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.http import Http404, JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_POST

from pftracker.utils import safe_redirect

from ..cash_park import (
    MAX_AMOUNT,
    ZERO,
    CashParkError,
    _get_transfers_category,
    allocate_new_expenses_from_cash_park,
    close_cash_park_remainder,
    link_existing_expense_to_cash_park,
    open_cash_park_lots,
    park_withdrawal,
    unlink_cash_park_allocation,
    unpark_withdrawal,
)
from ..ingestion import manual_merchant
from ..models import CashParkAllocation, Expense, PaymentSource
from ._common import (
    _expenses,
    _group,
    _parse_date,
    _require_expenses,
    _visible_categories,
    _visible_subscriptions,
    _wants_json,
)


def _clean_decimal(raw: str | None) -> Decimal | None:
    text = (raw or '').strip().replace(',', '').replace('₹', '').strip()
    if not text:
        return None
    try:
        dec = Decimal(text)
    except (InvalidOperation, ValueError) as exc:
        raise CashParkError('Enter a valid amount.') from exc
    if not dec.is_finite() or dec <= ZERO:
        raise CashParkError('Amount must be greater than zero.')
    if dec > MAX_AMOUNT:
        raise CashParkError(f'Amount cannot exceed ₹{MAX_AMOUNT:,.2f}.')
    try:
        val = dec.quantize(Decimal('0.01'))
    except InvalidOperation as exc:
        raise CashParkError('Enter a valid amount.') from exc
    if val <= ZERO:
        raise CashParkError('Amount must be greater than zero.')
    if val > MAX_AMOUNT:
        raise CashParkError(f'Amount cannot exceed ₹{MAX_AMOUNT:,.2f}.')
    return val


def _parse_withdrawal_id(raw: str | None) -> int | None:
    text = (raw or '').strip().lower()
    if not text or text == 'auto':
        return None
    if text.isdigit():
        return int(text)
    raise CashParkError('Choose a valid Cash Park withdrawal.')


def _is_truthy(raw: str | None) -> bool:
    return (raw or '').strip().lower() in ('1', 'true', 'on', 'yes')


def _available_balance(group) -> Decimal:
    return sum((lot['remaining'] for lot in open_cash_park_lots(group)), ZERO)


def _error_response(request, message: str, *, status: int = 400):
    if _wants_json(request):
        return JsonResponse({'ok': False, 'error': message}, status=status)
    messages.error(request, message)
    return safe_redirect(request, 'expenses_home')


def _ok_response(request, message: str, payload: dict):
    if _wants_json(request):
        return JsonResponse({'ok': True, 'message': message, **payload})
    messages.success(request, message)
    return safe_redirect(request, 'expenses_home')


@_require_expenses
@require_POST
def cash_park_allocate(request):
    """Atomically allocate 1+ new cash SPEND expenses from Cash Park (FIFO or targeted lot)."""
    group = _group(request)
    today = timezone.localdate()

    try:
        withdrawal_id = _parse_withdrawal_id(request.POST.get('withdrawal_id'))
        strict_lot = _is_truthy(request.POST.get('strict_lot'))

        raw_amounts = request.POST.getlist('split_amount')
        raw_merchants = request.POST.getlist('split_merchant')
        raw_cats = request.POST.getlist('split_category_id')
        raw_dates = request.POST.getlist('split_date')
        raw_notes = request.POST.getlist('split_notes')
        raw_subs = request.POST.getlist('split_manual_sub_id')

        has_split_arrays = any((v or '').strip() for v in raw_amounts) or any(
            (v or '').strip() for v in raw_merchants
        ) or any((v or '').strip() for v in raw_subs)

        if not has_split_arrays and any(
            (request.POST.get(k) or '').strip()
            for k in ('amount', 'merchant', 'manual_subscription_id')
        ):
            raw_amounts = [request.POST.get('amount', '')]
            raw_merchants = [request.POST.get('merchant', '')]
            raw_cats = [request.POST.get('category_id', '')]
            raw_dates = [request.POST.get('txn_date', '')]
            raw_notes = [request.POST.get('notes', '')]
            raw_subs = [request.POST.get('manual_subscription_id', '')]

        row_count = max(
            len(raw_amounts),
            len(raw_merchants),
            len(raw_cats),
            len(raw_dates),
            len(raw_notes),
            len(raw_subs),
            0,
        )

        def _at(arr: list[str], idx: int) -> str:
            return (arr[idx] if idx < len(arr) else '') or ''

        visible_spend_cats = {
            c.pk: c for c in _visible_categories(request, kind='SPEND')
        }
        visible_subs = {
            s.pk: s for s in _visible_subscriptions(request).select_related('category')
        }

        splits: list[dict] = []
        for idx in range(row_count):
            amt_s = _at(raw_amounts, idx).strip()
            merch_s = _at(raw_merchants, idx).strip()
            cat_s = _at(raw_cats, idx).strip()
            date_s = _at(raw_dates, idx).strip()
            notes_s = _at(raw_notes, idx).strip()
            sub_s = _at(raw_subs, idx).strip()

            if not (amt_s or merch_s or sub_s or notes_s):
                continue

            amt = _clean_decimal(amt_s)
            if amt is None:
                raise CashParkError('Enter an amount for each split row.')

            cat_obj = None
            if cat_s:
                if not cat_s.isdigit() or int(cat_s) not in visible_spend_cats:
                    raise CashParkError('Cash Park can only fund spending categories.')
                cat_obj = visible_spend_cats[int(cat_s)]

            sub_obj = None
            if sub_s:
                if not sub_s.isdigit() or int(sub_s) not in visible_subs:
                    raise CashParkError('Choose a valid recurring bill.')
                sub_obj = visible_subs[int(sub_s)]
                if sub_obj.category_id and sub_obj.category and sub_obj.category.kind != 'SPEND':
                    raise CashParkError('Cash Park can only fund spending subscriptions.')

            if date_s:
                parsed_dt = _parse_date(date_s)
                if parsed_dt is None:
                    raise CashParkError(f'Enter a valid date (YYYY-MM-DD) instead of "{date_s}".')
            else:
                parsed_dt = today

            splits.append({
                'merchant': merch_s,
                'amount': amt,
                'category': cat_obj,
                'txn_date': parsed_dt,
                'notes': notes_s,
                'manual_subscription': sub_obj,
                'member': request.user,
            })

        if not splits:
            raise CashParkError('Add at least one cash expense split.')

        res = allocate_new_expenses_from_cash_park(
            group,
            splits,
            preferred_withdrawal_id=withdrawal_id,
            strict_lot=strict_lot,
            user=request.user,
        )
    except CashParkError as exc:
        return _error_response(request, str(exc), status=400)

    created_exps = res['expenses']
    if len(created_exps) == 1:
        msg = f'Allocated ₹{res["allocated_total"]:,.0f} from Cash Park to {created_exps[0].merchant}.'
    else:
        msg = (
            f'Allocated ₹{res["allocated_total"]:,.0f} from Cash Park '
            f'across {len(created_exps)} expenses.'
        )
    return _ok_response(
        request,
        msg,
        {
            'available_balance': str(res['available_balance']),
            'allocated_total': str(res['allocated_total']),
            'created_ids': [e.pk for e in created_exps],
        },
    )


@_require_expenses
@require_POST
def cash_park_link(request):
    """Link an existing manual/cash SPEND expense to open Cash Park lots (FIFO or targeted)."""
    group = _group(request)
    exp_raw = (request.POST.get('expense_id') or '').strip()
    if not exp_raw.isdigit():
        return _error_response(request, 'Choose a valid cash expense to fund.', status=400)

    expense = _expenses(request).filter(pk=int(exp_raw), is_deleted=False).first()
    if expense is None:
        if _wants_json(request):
            return JsonResponse({'ok': False, 'error': 'Expense not found.'}, status=404)
        raise Http404

    try:
        withdrawal_id = _parse_withdrawal_id(request.POST.get('withdrawal_id'))
        strict_lot = _is_truthy(request.POST.get('strict_lot'))
        amount = _clean_decimal(request.POST.get('amount'))
        res = link_existing_expense_to_cash_park(
            group,
            expense,
            amount=amount,
            preferred_withdrawal_id=withdrawal_id,
            strict_lot=strict_lot,
            user=request.user,
        )
    except CashParkError as exc:
        return _error_response(request, str(exc), status=400)

    msg = f'Funded ₹{res["linked_amount"]:,.0f} of {expense.merchant} from Cash Park.'
    return _ok_response(
        request,
        msg,
        {
            'expense_id': expense.pk,
            'linked_amount': str(res['linked_amount']),
            'available_balance': str(res['available_balance']),
        },
    )


@_require_expenses
@require_POST
def cash_park_add_lot(request):
    """Add a manual cash withdrawal / deposit funding lot directly into Cash Park."""
    group = _group(request)
    today = timezone.localdate()

    try:
        amount = _clean_decimal(request.POST.get('amount'))
        if amount is None:
            raise CashParkError('Enter an amount greater than zero.')
        raw_date = (request.POST.get('txn_date') or '').strip()
        if raw_date:
            txn_date = _parse_date(raw_date)
            if txn_date is None:
                raise CashParkError('Enter a valid date (YYYY-MM-DD).')
        else:
            txn_date = today

        merchant = (request.POST.get('merchant') or '').strip() or 'Cash Withdrawal'
        notes = (request.POST.get('notes') or '').strip()[:255]
        ps_raw = (request.POST.get('payment_source_id') or '').strip()
        payment_source = None
        if ps_raw:
            if not ps_raw.isdigit():
                raise CashParkError('Invalid payment source.')
            payment_source = PaymentSource.objects.filter(group=group, pk=int(ps_raw)).first()
            if payment_source is None:
                raise CashParkError('Payment source not found.')
    except CashParkError as exc:
        return _error_response(request, str(exc), status=400)

    transfers_cat = _get_transfers_category(group)
    channel = (
        'ATM'
        if (payment_source is not None and payment_source.kind in ('DEBIT_CARD', 'BANK_ACCOUNT'))
        else 'CASH'
    )
    lot = Expense(
        group=group,
        amount=amount,
        currency='INR',
        direction='DEBIT',
        txn_date=txn_date,
        merchant=merchant[:120],
        notes=notes,
        payment_source=payment_source,
        channel=channel,
        source='MANUAL',
        is_cash_park=True,
        category=transfers_cat,
        category_source='MATCH',
        category_confidence=1.0,
        member=request.user,
        created_by=request.user,
    )
    manual_merchant(lot)
    lot.save()

    avail = _available_balance(group)
    msg = f'Added ₹{lot.amount:,.0f} ({lot.merchant}) to Cash Park.'
    return _ok_response(
        request,
        msg,
        {
            'id': lot.pk,
            'available_balance': str(avail),
        },
    )


@_require_expenses
@require_POST
def cash_park_unlink(request, pk: int):
    """Delete a CashParkAllocation link only (spend stays intact; Cash Park balance increases)."""
    group = _group(request)
    alloc = CashParkAllocation.objects.filter(group=group, pk=pk).first()
    if alloc is None:
        if _wants_json(request):
            return JsonResponse({'ok': False, 'error': 'Cash Park allocation not found.'}, status=404)
        raise Http404

    try:
        res = unlink_cash_park_allocation(group, alloc.pk)
    except CashParkError as exc:
        return _error_response(request, str(exc), status=400)

    avail = _available_balance(group)
    msg = f'Returned ₹{res["amount"]:,.0f} from {res["merchant"]} back to Cash Park.'
    return _ok_response(
        request,
        msg,
        {
            'allocation_id': pk,
            'amount': str(res['amount']),
            'available_balance': str(avail),
        },
    )


@_require_expenses
@require_POST
def cash_park_toggle(request, pk: int):
    """Park or unpark an expense in Cash Park ('unpark' fails with 400 when allocated > 0)."""
    group = _group(request)
    expense = _expenses(request).filter(pk=pk, is_deleted=False).first()
    if expense is None:
        if _wants_json(request):
            return JsonResponse({'ok': False, 'error': 'Expense not found.'}, status=404)
        raise Http404

    action = (request.POST.get('action') or '').strip().lower()
    if action not in ('park', 'unpark'):
        return _error_response(request, 'Choose a valid Cash Park action ("park" or "unpark").', status=400)

    try:
        if action == 'park':
            park_withdrawal(expense)
            msg = f'Moved {expense.merchant} (₹{expense.net_amount:,.0f}) to Cash Park.'
        else:
            unpark_withdrawal(expense)
            msg = f'Removed {expense.merchant} from Cash Park.'
    except CashParkError as exc:
        return _error_response(request, str(exc), status=400)

    avail = _available_balance(group)
    return _ok_response(
        request,
        msg,
        {
            'id': expense.pk,
            'is_cash_park': expense.is_cash_park,
            'available_balance': str(avail),
        },
    )


@_require_expenses
@require_POST
def cash_park_close(request, pk: int):
    """Reversibly close leftover balance on a Cash Park lot, or reopen a closed balance."""
    group = _group(request)
    withdrawal = _expenses(request).filter(pk=pk, is_deleted=False, is_cash_park=True).first()
    if withdrawal is None:
        if _wants_json(request):
            return JsonResponse({'ok': False, 'error': 'Cash Park withdrawal not found.'}, status=404)
        raise Http404

    action = (request.POST.get('action') or 'close').strip().lower()
    if action not in ('close', 'reopen'):
        return _error_response(request, 'Invalid Cash Park close action.', status=400)

    try:
        if action == 'reopen':
            close_cash_park_remainder(group, withdrawal, reopen=True)
            msg = f'Reopened closed Cash Park balance on {withdrawal.merchant}.'
        else:
            amount = _clean_decimal(request.POST.get('amount'))
            close_cash_park_remainder(group, withdrawal, amount=amount, reopen=False)
            msg = f'Closed remaining Cash Park balance on {withdrawal.merchant}.'
    except CashParkError as exc:
        return _error_response(request, str(exc), status=400)

    avail = _available_balance(group)
    return _ok_response(
        request,
        msg,
        {
            'id': withdrawal.pk,
            'closed_amount': str(withdrawal.cash_park_closed_amount),
            'available_balance': str(avail),
        },
    )
