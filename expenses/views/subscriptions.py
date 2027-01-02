"""Dedicated Subscriptions hub and ManualSubscription CRUD, logging, linking, and toggling views."""
from __future__ import annotations

import datetime
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from pftracker.utils import fy_label, fy_start_year, safe_redirect
from tracker.services import parse_fy_param

from ..analytics import ZERO, _spend, _sum, subscription_summary
from ..cash_park import (
    MAX_AMOUNT,
    CashParkError,
    cash_park_summary,
    get_or_create_cash_payment_source,
    link_existing_expense_to_cash_park,
)
from ..forms import ManualSubscriptionForm
from ..models import ManualSubscription, PaymentSource
from ..services import available_fys, ensure_default_categories
from ..subscriptions import (
    link_expense_to_subscription,
    log_manual_subscription_expense,
    reconcile_manual_subscriptions,
    subscription_month_progress,
    unlink_expense_from_subscription,
)
from ._common import (
    _expenses,
    _form_errors,
    _group,
    _hides_investments,
    _manual_subs_payload,
    _parse_date,
    _parse_month,
    _require_expenses,
    _visible_categories,
    _visible_subscriptions,
)


@_require_expenses
def expenses_subscriptions(request):
    """Dedicated Subscriptions & Recurring Bills hub (manual/offline + auto-detected digital/telecom)."""
    group = _group(request)
    hide_inv = _hides_investments(request)
    today = timezone.localdate()
    current = fy_start_year(today)
    fy_start = parse_fy_param(request.GET.get('fy'), current)
    ensure_default_categories(group)
    start, end = datetime.date(fy_start, 4, 1), datetime.date(fy_start + 1, 3, 31)
    qs = _spend(group, start, end, mail_only=False, hide_investments=hide_inv)
    subs = subscription_summary(group, fy_start, qs=qs, today=today, hide_investments=hide_inv)
    fy_total = _sum(qs)
    subs['share_pct'] = round(float(subs['total'] / fy_total * 100), 1) if fy_total > ZERO else 0
    summary = {'label': fy_label(fy_start), 'fy_start': fy_start, 'total': fy_total}
    manual_subs = subs.get('manual_subscriptions', [])
    return render(request, 'expenses/subscriptions.html', {
        'summary': summary,
        'cash_park': cash_park_summary(group, start, end),
        'subs': subs,
        'fy_start': fy_start,
        'fy_options': available_fys(group, hide_investments=hide_inv),
        'today': today,
        'month_param': f'{today.year:04d}-{today.month:02d}',
        'categories': list(_visible_categories(request, kind='SPEND')),
        'payment_sources': PaymentSource.objects.filter(group=group),
        'manual_subs': manual_subs,
        'manual_subs_payload': _manual_subs_payload(manual_subs),
        'unlinked_month_expenses': subs.get('unlinked_month_expenses', []),
    })


@_require_expenses
@require_POST
def subscription_save(request, pk=None):
    group = _group(request)
    hide_inv = _hides_investments(request)
    instance = get_object_or_404(_visible_subscriptions(request), pk=pk) if pk else ManualSubscription(group=group, created_by=request.user)
    form = ManualSubscriptionForm(request.POST, instance=instance, group=group, hide_investments=hide_inv)
    if form.is_valid():
        sub = form.save(commit=False)
        sub.group = group
        if not sub.start_date:
            sub.start_date = timezone.localdate()
        if sub.payment_mode != 'CASH':
            sub.auto_log = False
        if pk is None:
            sub.is_active = True
            sub.created_by = request.user
        sub.save()
        extra_msg = ''
        if sub.match_keyword and sub.is_active:
            matched = reconcile_manual_subscriptions(group, since=sub.start_date, hide_investments=hide_inv)
            if matched:
                extra_msg = f' Auto-linked {matched} matching online transaction{"s" if matched != 1 else ""}.'
        if pk is None and sub.payment_mode == 'CASH' and form.cleaned_data.get('log_current_month') and sub.is_active:
            today = timezone.localdate()
            if sub.due_in_month(today.year, today.month):
                _, created = log_manual_subscription_expense(sub, request.user, today.year, today.month)
                if created:
                    extra_msg += f' Logged ₹{sub.amount:,.0f} into {today.strftime("%B")} expenses.'
        messages.success(request, f'Saved subscription "{sub.name}".{extra_msg}')
    else:
        messages.error(request, 'Could not save subscription — ' + _form_errors(form))
    return safe_redirect(request, 'expenses_subscriptions')


@_require_expenses
@require_POST
def subscription_log(request, pk):
    sub = get_object_or_404(_visible_subscriptions(request), pk=pk)
    today = timezone.localdate()
    year, month = _parse_month(request.POST.get('m'), today)

    raw_amount = (request.POST.get('amount') or '').strip().replace(',', '').replace('₹', '').strip()
    custom_amount: Decimal | None = None
    if raw_amount:
        try:
            dec_amount = Decimal(raw_amount)
        except (InvalidOperation, ValueError):
            messages.error(request, 'Enter a valid payment amount.')
            return safe_redirect(request, 'expenses_subscriptions')
        if not dec_amount.is_finite():
            messages.error(request, 'Enter a valid payment amount.')
            return safe_redirect(request, 'expenses_subscriptions')
        if dec_amount > MAX_AMOUNT:
            messages.error(request, f'Payment amount cannot exceed ₹{MAX_AMOUNT:,.2f}.')
            return safe_redirect(request, 'expenses_subscriptions')
        try:
            custom_amount = dec_amount.quantize(Decimal('0.01'))
        except InvalidOperation:
            messages.error(request, 'Enter a valid payment amount.')
            return safe_redirect(request, 'expenses_subscriptions')
        if custom_amount <= Decimal('0.00'):
            messages.error(request, 'Payment amount must be greater than zero.')
            return safe_redirect(request, 'expenses_subscriptions')
        if custom_amount > MAX_AMOUNT:
            messages.error(request, f'Payment amount cannot exceed ₹{MAX_AMOUNT:,.2f}.')
            return safe_redirect(request, 'expenses_subscriptions')

    custom_date = _parse_date(request.POST.get('txn_date'))
    if custom_date is not None:
        year, month = custom_date.year, custom_date.month
    notes = (request.POST.get('notes') or '').strip()[:255]

    expense, created = log_manual_subscription_expense(
        sub,
        request.user,
        year,
        month,
        amount=custom_amount,
        notes=notes,
        txn_date=custom_date,
    )
    mo_lbl = datetime.date(year, month, 1).strftime('%B %Y')
    if created:
        deduct_cp = (request.POST.get('deduct_cash_park') or '').strip().lower() in ('1', 'true', 'on', 'yes')
        cp_linked = Decimal('0.00')
        if deduct_cp and expense.is_spend and expense.currency == 'INR':
            group = _group(request)
            try:
                cp_res = link_existing_expense_to_cash_park(group, expense, user=request.user)
                cp_linked = cp_res['linked_amount']
            except CashParkError:
                cp_linked = Decimal('0.00')
            if cp_linked > Decimal('0.00'):
                update_fields = ['channel', 'updated_at']
                expense.channel = 'CASH'
                if not expense.payment_source_id:
                    expense.payment_source = get_or_create_cash_payment_source(group)
                    update_fields.append('payment_source')
                expense.save(update_fields=update_fields)
        cp_suffix = f' (₹{cp_linked:,.0f} deducted from Cash Park)' if cp_linked > Decimal('0.00') else ''
        prog = subscription_month_progress(sub, year, month, hide_investments=_hides_investments(request))
        if prog['status'] == 'PARTIAL':
            messages.success(
                request,
                f'Logged partial payment ₹{expense.amount:,.0f} for "{sub.name}" '
                f'(₹{prog["paid_total"]:,.0f} / ₹{sub.amount:,.0f} paid · ₹{prog["remaining"]:,.0f} remaining in {mo_lbl}){cp_suffix}.',
            )
        elif prog['payment_count'] > 1:
            messages.success(
                request,
                f'Logged ₹{expense.amount:,.0f} for "{sub.name}" — settled for {mo_lbl} '
                f'(₹{prog["paid_total"]:,.0f} across {prog["payment_count"]} payments){cp_suffix}.',
            )
        else:
            messages.success(request, f'Logged "{sub.name}" (₹{expense.amount:,.0f}) into {mo_lbl} expenses{cp_suffix}.')
    else:
        messages.info(request, f'"{sub.name}" is already fully tracked for {mo_lbl}.')
    return safe_redirect(request, 'expenses_subscriptions')


@_require_expenses
@require_POST
def subscription_link(request, pk):
    """Link an existing online/statement Expense to a ManualSubscription (full, replacement, or partial)."""
    sub = get_object_or_404(_visible_subscriptions(request), pk=pk)
    exp_raw = (request.POST.get('expense_id') or '').strip()
    if not exp_raw.isdigit():
        messages.error(request, 'Choose a valid transaction to link.')
        return safe_redirect(request, 'expenses_subscriptions')
    expense = get_object_or_404(_expenses(request), pk=int(exp_raw), is_deleted=False, direction='DEBIT')
    learn_kw = request.POST.get('learn_keyword') in ('1', 'true', 'on', 'yes')
    adjust_raw = (request.POST.get('adjust_placeholder') or '').strip().lower()
    adjust_placeholder = adjust_raw not in ('0', 'false', 'off', 'no')

    link_expense_to_subscription(
        sub, expense, learn_keyword=learn_kw, adjust_placeholder=adjust_placeholder,
    )
    placeholder_action = getattr(expense, '_placeholder_action', 'none')
    prog = subscription_month_progress(
        sub, expense.txn_date.year, expense.txn_date.month, hide_investments=_hides_investments(request),
    )

    extras = []
    if placeholder_action == 'removed':
        extras.append('Replaced manual cash entry (zero double-counting).')
    elif placeholder_action == 'adjusted':
        extras.append(f'Adjusted manual cash balance to ₹{prog["manual_total"]:,.0f}.')
    elif prog['status'] == 'PARTIAL':
        extras.append(
            f'Tracked as partial payment (₹{prog["paid_total"]:,.0f} / ₹{sub.amount:,.0f} · ₹{prog["remaining"]:,.0f} left).'
        )
    if learn_kw and sub.match_keyword:
        extras.append(f'Saved "{sub.match_keyword}" to auto-match future payments.')

    suffix = (' ' + ' '.join(extras)) if extras else ''
    messages.success(request, f'Linked {expense.merchant} (₹{expense.amount:,.0f}) to "{sub.name}".{suffix}')
    return safe_redirect(request, 'expenses_subscriptions')


@_require_expenses
@require_POST
def expense_unlink_subscription(request, pk):
    """Remove a ManualSubscription link from an Expense without deleting the transaction."""
    expense = get_object_or_404(_expenses(request), pk=pk, is_deleted=False)
    sub_name = expense.manual_subscription.name if expense.manual_subscription_id and expense.manual_subscription else ''
    unlink_expense_from_subscription(expense)
    if sub_name:
        messages.success(request, f'Unlinked {expense.merchant} from "{sub_name}".')
    else:
        messages.info(request, f'{expense.merchant} was not linked to a subscription.')
    return safe_redirect(request, 'expenses_home')


@_require_expenses
@require_POST
def subscription_toggle(request, pk):
    sub = get_object_or_404(_visible_subscriptions(request), pk=pk)
    sub.is_active = not sub.is_active
    sub.save(update_fields=['is_active', 'updated_at'])
    messages.success(request, f'{"Resumed" if sub.is_active else "Paused"} subscription "{sub.name}".')
    return safe_redirect(request, 'expenses_subscriptions')


@_require_expenses
@require_POST
def subscription_delete(request, pk):
    sub = get_object_or_404(_visible_subscriptions(request), pk=pk)
    name = sub.name
    sub.delete()
    messages.success(request, f'Deleted subscription "{name}". Already-logged ledger expenses were kept.')
    return safe_redirect(request, 'expenses_subscriptions')
