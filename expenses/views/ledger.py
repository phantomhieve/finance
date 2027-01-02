"""Monthly/annual ledger views, expense CRUD, quick categorisation, bulk triage, EMI tenure & AI audit."""
from __future__ import annotations

import datetime
from decimal import Decimal
from itertools import groupby

from django.contrib import messages
from django.core.cache import cache
from django.db import transaction
from django.db.models import Count, Exists, OuterRef, Q
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from pftracker.utils import fy_start_year, safe_redirect
from tracker.services import parse_fy_param

from ..anomaly import ai_audit_expenses, apply_flags, audit_cooldown_status
from ..cash_park import (
    CashParkError,
    annotate_feed_cash_park,
    cleanup_allocations_for_soft_deleted_expense,
    cleanup_allocations_for_soft_deleted_expenses,
    get_or_create_cash_payment_source,
    link_existing_expense_to_cash_park,
    linkable_cash_expenses,
    lot_allocated_amount,
    trim_cash_park_allocations_to,
)
from ..categories import SYSTEM_CATEGORIES, categories_by_name, learn_category_detailed
from ..emi import emi_projection
from ..forms import ExpenseForm
from ..models import CardStatement, CashParkAllocation, Expense, GmailAccount, PaymentSource
from ..parsing import is_cc_bill_payment
from ..services import (
    _canonical_merchant_key,
    all_refunds_q,
    available_fys,
    ensure_default_categories,
    fy_summary,
    manual_merchant,
    merchant_key_variants,
    merchant_period_breakdown,
    month_summary,
    monthly_trend,
    range_summary,
    settle_internal_movements,
    shift_month,
    subscription_q,
)
from ..statements import auto_track_statement_payments, upcoming_dues
from ..subscriptions import (
    append_learned_keyword,
    pending_subscriptions_for_month,
    reconcile_manual_placeholder_for_month,
    subscription_month_progress,
    suggest_subscriptions_for_expenses,
)
from ._common import (
    _collapse_transfer_legs,
    _expense_payload,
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
    _wants_json,
)


def _category_payload(category) -> dict | None:
    """Serialize an ExpenseCategory for JSON triage / quick-category responses."""
    if category is None:
        return None
    return {
        'id': category.pk,
        'name': category.name,
        'icon': category.icon or 'category',
        'hue': category.hue,
        'kind': category.kind,
    }


def _json_error_or_redirect(request, error_msg: str, *, fallback: str = 'expenses_home', status: int = 400):
    """Return a JSON 4xx response for AJAX requests or flash + safe redirect for standard forms."""
    if _wants_json(request):
        return JsonResponse({'ok': False, 'error': error_msg}, status=status)
    messages.error(request, error_msg)
    return safe_redirect(request, fallback)


@_require_expenses
def expenses_home(request):
    group = _group(request)
    ensure_default_categories(group)
    today = timezone.localdate()
    hide_inv = _hides_investments(request)

    f_from_dt = _parse_date(request.GET.get('from'))
    f_to_dt = _parse_date(request.GET.get('to'))
    is_custom_range = bool(f_from_dt or f_to_dt)
    if is_custom_range:
        range_start = f_from_dt or f_to_dt.replace(day=1)
        range_end = f_to_dt or max(today, range_start)
        if range_start > range_end:
            range_start, range_end = range_end, range_start
        if (range_end - range_start).days > 3660:
            range_start = range_end - datetime.timedelta(days=3660)
        summary = range_summary(group, range_start, range_end, today=today, hide_investments=hide_inv)
        year, month = range_end.year, range_end.month
        f_from = range_start.isoformat()
        f_to = range_end.isoformat()
        period_query = f'from={f_from}&to={f_to}'
    else:
        year, month = _parse_month(request.GET.get('m'), today)
        summary = month_summary(group, year, month, today=today, hide_investments=hide_inv)
        f_from = summary['start'].isoformat()
        f_to = summary['end'].isoformat()
        period_query = f'm={year:04d}-{month:02d}'

    f_cat = request.GET.get('cat', '')
    f_merchant = _canonical_merchant_key(request.GET.get('merchant', ''))
    f_member = request.GET.get('member', '')
    f_source = request.GET.get('source', '')
    f_flagged = request.GET.get('flagged') == '1'
    f_triage = request.GET.get('triage') == '1'
    f_refunds = request.GET.get('refunds') == '1'
    f_emis = request.GET.get('emis') == '1'
    f_subs = request.GET.get('subs') == '1'
    cash_park_only = request.GET.get('cash_park') == '1'
    f_query = request.GET.get('q', '').strip()
    raw_sort = request.GET.get('sort', 'date').strip()
    f_sort = raw_sort if raw_sort in ('date', 'amount_desc', 'amount_asc') else 'date'

    period_qs = (
        _expenses(request)
        .filter(is_deleted=False, refund_of__isnull=True, txn_date__gte=summary['start'], txn_date__lte=summary['end'])
    )
    triage_stats = period_qs.aggregate(
        triage_count=Count('id', filter=~Q(review_reason='')),
        upi_triage_count=Count('id', filter=Q(review_reason='UPI_AMBIGUOUS')),
    )
    triage_count = triage_stats['triage_count'] or 0
    upi_triage_count = triage_stats['upi_triage_count'] or 0

    qs = period_qs.select_related('category', 'payment_source', 'member', 'manual_subscription', 'paired_expense')
    if f_cat == 'none':
        qs = qs.filter(category__isnull=True)
    elif f_cat.isdigit():
        qs = qs.filter(category_id=int(f_cat))
    if f_merchant:
        qs = qs.filter(merchant_key__in=merchant_key_variants(f_merchant))
    if f_member.isdigit():
        qs = qs.filter(member_id=int(f_member))
    if f_source in ('EMAIL', 'STATEMENT', 'MANUAL'):
        qs = qs.filter(source=f_source)
    if f_flagged:
        qs = qs.filter(is_flagged=True, flag_reviewed=False)
    if f_triage:
        qs = qs.exclude(review_reason='')
    if f_refunds:
        qs = qs.filter(all_refunds_q())
    if f_emis:
        qs = qs.filter(is_emi=True)
    if f_subs:
        qs = qs.filter(subscription_q())
    if cash_park_only:
        qs = qs.filter(
            Q(is_cash_park=True)
            | Exists(
                CashParkAllocation.objects.filter(
                    group=group,
                    expense_id=OuterRef('pk'),
                    withdrawal__is_deleted=False,
                )
            )
        )
    if f_query:
        qs = qs.filter(Q(merchant__icontains=f_query) | Q(notes__icontains=f_query) | Q(merchant_raw__icontains=f_query))

    rows = _collapse_transfer_legs(list(qs), group, summary['start'], summary['end'], hide_investments=hide_inv)
    annotate_feed_cash_park(rows, group)
    filtered_spend_rows = [e for e in rows if e.is_spend and e.currency == 'INR']
    filtered_spend_total = sum((e.net_amount for e in filtered_spend_rows), Decimal('0.00'))
    filtered_spend_count = len(filtered_spend_rows)
    merchant_summary = (
        merchant_period_breakdown(period_qs, f_merchant, period_total=summary['total'])
        if f_merchant
        else None
    )
    if f_sort in ('amount_desc', 'amount_asc'):
        rows.sort(key=lambda e: (e.net_amount, e.txn_date, e.pk), reverse=(f_sort == 'amount_desc'))
        direction_lbl = 'Highest amount first' if f_sort == 'amount_desc' else 'Lowest amount first'
        days = [{
            'date': None,
            'group_label': f'{direction_lbl} · {len(rows)} transaction{"s" if len(rows) != 1 else ""}',
            'items': rows,
            'spend': sum((e.net_amount for e in rows if e.is_spend and e.currency == 'INR'), Decimal('0.00')),
        }] if rows else []
    else:
        days = [{'date': d, 'group_label': '', 'items': list(items)} for d, items in groupby(rows, key=lambda e: e.txn_date)]
        for day in days:
            day['spend'] = sum((e.net_amount for e in day['items'] if e.is_spend and e.currency == 'INR'), Decimal('0.00'))

    py, pm = shift_month(year, month, -1)
    ny, nm = shift_month(year, month, 1)
    accounts = list(GmailAccount.objects.filter(group=group))
    categories = list(_visible_categories(request))
    dues = upcoming_dues(group, today)
    for st in dues:
        st.days_left = (st.due_date - today).days
    total_dues_amount = sum((getattr(st, 'remaining_due', st.total_due or st.min_due or Decimal('0.00')) for st in dues), Decimal('0.00'))
    context_reconnect = [a for a in accounts if a.needs_reconnect]
    pending_passwords = CardStatement.objects.filter(group=group, status='NEEDS_PASSWORD').count()
    trend = monthly_trend(group, year, month, today=today, hide_investments=hide_inv)
    edit_tmpl = reverse('expense_edit', args=[0])
    delete_tmpl = reverse('expense_delete', args=[0])
    review_tmpl = reverse('expense_review', args=[0])
    triage_tmpl = reverse('expense_triage', args=[0])
    emi_plan = emi_projection(
        group, summary['start'], summary['end'], today=today,
        ongoing=summary['emi_summary']['ongoing'], hide_investments=hide_inv,
    )
    is_filtered = bool(
        f_cat or f_merchant or f_member or f_source or f_flagged or f_triage
        or f_refunds or f_emis or f_subs or cash_park_only or f_query or f_sort != 'date'
    )

    active_manual_subs = list(
        _visible_subscriptions(request).filter(is_active=True).select_related('category', 'payment_source')
    )
    linked_month_rows: list[Expense] = []
    if active_manual_subs:
        linked_month_rows = list(
            _expenses(request)
            .filter(
                is_deleted=False,
                direction='DEBIT',
                is_cash_park=False,
                txn_date__year=year,
                txn_date__month=month,
            )
            .filter(
                Q(manual_subscription_id__in=[s.pk for s in active_manual_subs])
                | Q(dedupe_key__startswith='msub:')
            )
            .select_related('category', 'payment_source')
            .order_by('txn_date', 'id')
        )
    month_debits_for_subs = (
        [
            e for e in rows
            if e.direction == 'DEBIT'
            and e.source != 'MANUAL'
            and not e.is_cash_park
            and e.channel != 'ATM'
            and e.manual_subscription_id is None
        ]
        if (not is_custom_range and not is_filtered)
        else None
    )
    pending_subs = (
        pending_subscriptions_for_month(
            group,
            year,
            month,
            hide_investments=hide_inv,
            active_subs=active_manual_subs,
            linked_rows=linked_month_rows,
            month_debits=month_debits_for_subs,
        )
        if not is_custom_range
        else []
    )
    sub_suggestions = suggest_subscriptions_for_expenses(
        group,
        rows,
        hide_investments=hide_inv,
        active_subs=active_manual_subs,
        linked_rows=(linked_month_rows if not is_custom_range else None),
    )
    sub_progress_by_id: dict[int, dict] = {}
    manual_subs_meta: dict[str, dict] = {}
    for s in active_manual_subs:
        prog = subscription_month_progress(
            s, year, month, linked_expenses=linked_month_rows, hide_investments=hide_inv,
        )
        sub_progress_by_id[s.pk] = prog
        manual_subs_meta[str(s.pk)] = {
            'id': s.pk,
            'name': s.name,
            'amount': str(s.amount),
            'category_id': str(s.category_id or ''),
            'category_name': s.category.name if s.category_id and s.category else '',
            'paid_total': str(prog['paid_total']),
            'remaining': str(prog['remaining']),
            'status': prog['status'],
            'has_manual_placeholder': prog['has_manual_placeholder'],
            'payment_count': prog['payment_count'],
        }
    for e in rows:
        e.suggested_sub = sub_suggestions.get(e.pk)
        e.sub_month_progress = (
            sub_progress_by_id.get(e.manual_subscription_id)
            if (e.manual_subscription_id and e.txn_date.year == year and e.txn_date.month == month)
            else None
        )
    unlinked_month_expenses = [
        e for e in rows
        if e.direction == 'DEBIT'
        and e.source != 'MANUAL'
        and e.manual_subscription_id is None
        and not e.is_cash_park
        and e.channel != 'ATM'
    ][:25]
    cash_park_linkable_expenses = linkable_cash_expenses(
        group, summary['start'], summary['end'], limit=25, hide_investments=hide_inv,
    )
    linkable_unfunded_by_id = {item['id']: item['unfunded'] for item in cash_park_linkable_expenses}
    cash_park_pending_subs: list[dict] = []
    if not is_custom_range:
        for s in active_manual_subs:
            if not s.due_in_month(year, month):
                continue
            prog = sub_progress_by_id[s.pk]
            placeholder = prog['placeholder']
            placeholder_unfunded = (
                linkable_unfunded_by_id.get(placeholder.pk, Decimal('0.00'))
                if placeholder is not None
                else Decimal('0.00')
            )
            if prog['status'] in ('PENDING', 'PARTIAL'):
                rem_amt = prog['remaining'] if prog['remaining'] > Decimal('0.00') else s.amount
                has_unfunded_placeholder = bool(
                    prog['has_manual_placeholder']
                    and placeholder is not None
                    and placeholder_unfunded > Decimal('0.00')
                )
                cash_park_pending_subs.append({
                    'id': s.pk,
                    'name': s.name,
                    'category_id': s.category_id,
                    'category_name': s.category.name if s.category_id and s.category else '',
                    'remaining_amount': rem_amt,
                    'monthly_amount': s.amount,
                    'has_manual_placeholder': has_unfunded_placeholder,
                    'placeholder_expense_id': placeholder.pk if has_unfunded_placeholder else None,
                    'payment_mode': s.payment_mode,
                })
            elif prog['status'] == 'CASH' and prog['has_manual_placeholder'] and placeholder_unfunded > Decimal('0.00'):
                cash_park_pending_subs.append({
                    'id': s.pk,
                    'name': s.name,
                    'category_id': s.category_id,
                    'category_name': s.category.name if s.category_id and s.category else '',
                    'remaining_amount': placeholder_unfunded,
                    'monthly_amount': s.amount,
                    'has_manual_placeholder': True,
                    'placeholder_expense_id': placeholder.pk,
                    'payment_mode': s.payment_mode,
                })
    spend_categories = [c for c in categories if c.kind == 'SPEND']
    payload = {}
    for e in rows:
        item = _expense_payload(e, edit_tmpl, delete_tmpl, review_tmpl, triage_tmpl)
        item.update({
            'is_cash_park': bool(e.is_cash_park),
            'cp_allocated': str(e.cp_allocated),
            'cp_remaining': str(e.cp_remaining),
            'cp_closed': str(e.cp_closed),
            'cp_funded_amount': str(e.cp_funded_amount),
        })
        payload[str(e.pk)] = item
    context = {
        'summary': summary,
        'cash_park': summary['cash_park'],
        'cash_park_only': cash_park_only,
        'cash_park_linkable_expenses': cash_park_linkable_expenses,
        'cash_park_pending_subs': cash_park_pending_subs,
        'spend_categories': spend_categories,
        'emi_plan': emi_plan,
        'pending_subs': pending_subs,
        'active_manual_subs': active_manual_subs,
        'manual_subs_meta': manual_subs_meta,
        'unlinked_month_expenses': unlinked_month_expenses,
        'days': days,
        'row_count': len(rows),
        'payload': payload,
        'month_param': f'{year:04d}-{month:02d}',
        'period_query': period_query,
        'is_custom_range': is_custom_range,
        'f_from': f_from,
        'f_to': f_to,
        'preset_7d_from': (today - datetime.timedelta(days=6)).isoformat(),
        'preset_30d_from': (today - datetime.timedelta(days=29)).isoformat(),
        'today_iso': today.isoformat(),
        'prev_month': f'{py:04d}-{pm:02d}',
        'next_month': f'{ny:04d}-{nm:02d}' if (ny, nm) <= (today.year, today.month) else '',
        'is_current_month': (not is_custom_range) and (year, month) == (today.year, today.month),
        'fy_start': fy_start_year(summary['start']),
        'categories': categories,
        'payment_sources': PaymentSource.objects.filter(group=group),
        'members': group.members.filter(user_type__in=('PRIMARY', 'ACCOUNT_HOLDER')),
        'accounts': accounts,
        'reconnect_needed': context_reconnect,
        'dues': dues,
        'total_dues_amount': total_dues_amount,
        'pending_passwords': pending_passwords,
        'f_cat': f_cat, 'f_merchant': f_merchant, 'f_member': f_member, 'f_source': f_source, 'f_flagged': f_flagged, 'f_triage': f_triage,
        'f_refunds': f_refunds, 'f_emis': f_emis, 'f_subs': f_subs, 'f_query': f_query, 'f_sort': f_sort,
        'merchant_summary': merchant_summary,
        'filtered_spend_total': filtered_spend_total,
        'filtered_spend_count': filtered_spend_count,
        'is_filtered': is_filtered,
        'triage_count': triage_count,
        'upi_triage_count': upi_triage_count,
        'quick_categories': [
            {
                'id': c.pk,
                'name': c.name,
                'icon': c.icon or 'category',
                'hue': c.hue,
                'kind': c.kind,
                'is_system': c.name in SYSTEM_CATEGORIES,
            }
            for c in categories
        ],
        'today': today,
        'trend': trend,
        'open_flags': sum(1 for e in summary['flagged'] if not e.flag_reviewed),
        'attention_count': len(context_reconnect) + (1 if pending_passwords else 0),
        'audit_status': audit_cooldown_status(group),
        'chart': {
            'daily': summary['daily'], 'prev_daily': summary['prev_daily'],
            'upto': summary['pace']['day'] if summary['pace'] else len(summary['daily']),
            'label': summary['label'] if is_custom_range else summary['start'].strftime('%b'),
            'prev_label': summary['prev_label'] if is_custom_range else summary['prev_label'][:3],
        },
        'trend_chart': {
            'labels': [t['label'] for t in trend['months']],
            'values': [float(t['total']) for t in trend['months']],
            'params': [t['param'] for t in trend['months']],
            'selected': next(i for i, t in enumerate(trend['months']) if t['selected']),
            'partial': [t['partial'] for t in trend['months']],
            'avg': float(trend['avg']),
        },
    }
    return render(request, 'expenses/home.html', context)


@_require_expenses
def expenses_year(request):
    group = _group(request)
    hide_inv = _hides_investments(request)
    today = timezone.localdate()
    current = fy_start_year(today)
    fy_start = parse_fy_param(request.GET.get('fy'), current)
    ensure_default_categories(group)
    summary = fy_summary(group, fy_start, today=today, hide_investments=hide_inv)
    categories = list(_visible_categories(request, kind='SPEND'))
    manual_subs = summary['subscriptions'].get('manual_subscriptions', [])
    return render(request, 'expenses/year.html', {
        'summary': summary,
        'cash_park': summary['cash_park'],
        'fy_start': fy_start,
        'fy_options': available_fys(group, hide_investments=hide_inv),
        'today': today,
        'categories': categories,
        'payment_sources': PaymentSource.objects.filter(group=group),
        'manual_subs': manual_subs,
        'manual_subs_payload': _manual_subs_payload(manual_subs),
        'chart': {
            'labels': [m['label'] for m in summary['months']],
            'params': [m['param'] for m in summary['months']],
            'totals': [float(m['total']) for m in summary['months']],
            'partial': [m['partial'] for m in summary['months']],
            'stack': summary['stack'],
            'avg': float(summary['avg_month']),
        },
    })


def _settle_if_transfer_or_credit(expense: Expense) -> list[int]:
    """Run scoped internal-movement settlement immediately when a user adds/edits/triages a transfer, CC payment, or credit."""
    is_transfer_cat = bool(
        expense.category_id
        and (expense.category.kind == 'TRANSFER' or expense.category.name in ('Credit Card Payment', 'Transfers'))
    )
    if not (
        expense.direction == 'CREDIT'
        or is_transfer_cat
        or is_cc_bill_payment(expense.merchant_raw, expense.merchant, expense.merchant_key, expense.email_subject)
    ):
        return []
    settled = settle_internal_movements(expense.group, expense.txn_date, until=expense.txn_date)
    auto_track_statement_payments(expense.group)
    return settled


def _unlink_stale_pair_if_non_transfer(expense: Expense) -> None:
    """Clear stale paired_expense links when the user explicitly moves a leg out of Transfers / CC Payment."""
    if expense.direction == 'DEBIT' and expense.category_id and expense.category.kind == 'SPEND':
        Expense.objects.filter(group=expense.group, paired_expense=expense).update(
            paired_expense=None, updated_at=timezone.now(),
        )
    elif (
        expense.direction == 'CREDIT'
        and expense.category_id
        and expense.category.kind == 'INCOME'
        and expense.paired_expense_id
    ):
        expense.paired_expense = None
        expense.save(update_fields=['paired_expense', 'updated_at'])


def _save_expense(request, form, previous_category=None, creating=False, previous_sub_id=None):
    remember = form.cleaned_data.get('remember')
    learn_sub_kw = form.cleaned_data.get('learn_sub_keyword')
    adjust_placeholder = (
        form.cleaned_data.get('adjust_sub_placeholder')
        if 'adjust_sub_placeholder' in request.POST
        else True
    )
    obj = form.save(commit=False)
    obj.group = _group(request)
    if creating:
        obj.source = 'MANUAL'
        obj.created_by = request.user
        obj.member = obj.member or request.user
    if not creating and 'manual_subscription' not in request.POST:
        obj.manual_subscription_id = previous_sub_id
    if obj.direction != 'DEBIT':
        obj.manual_subscription = None
    linked_sub = obj.manual_subscription
    if linked_sub and not obj.category_id and linked_sub.category_id:
        obj.category = linked_sub.category
    if linked_sub and obj.review_reason:
        obj.review_reason = ''
    if 'merchant' in form.changed_data or creating:
        manual_merchant(obj)
    if 'is_emi' in form.changed_data:
        if obj.is_emi and not obj.emi_component:
            obj.emi_component = 'PURCHASE'
        elif not obj.is_emi:
            obj.emi_component = ''
    new_category = obj.category
    if not creating and obj.is_cash_park:
        if obj.direction != 'DEBIT':
            raise CashParkError(
                'Unpark this Cash Park withdrawal before changing its direction.'
            )
        if new_category is None or new_category.name != 'Transfers':
            raise CashParkError(
                'Unpark this Cash Park withdrawal before recategorising.'
            )
        obj.manual_subscription = None
        allocated = lot_allocated_amount(obj.group, obj.pk)
        closed = max(Decimal('0.00'), obj.cash_park_closed_amount or Decimal('0.00'))
        if obj.net_amount < allocated + closed:
            raise CashParkError(
                f'Amount cannot be less than ₹{allocated + closed:,.0f} already allocated or closed from this Cash Park withdrawal.'
            )
    obj.save()
    if linked_sub and obj.direction == 'DEBIT':
        sub_linked_now = creating or linked_sub.pk != previous_sub_id
        if obj.source != 'MANUAL' and adjust_placeholder:
            action = reconcile_manual_placeholder_for_month(
                linked_sub, obj.txn_date.year, obj.txn_date.month, trigger_expense=obj,
            )
            if action == 'removed':
                messages.info(
                    request,
                    f'Replaced manual "{linked_sub.name}" cash entry to prevent double-counting.',
                )
            elif action == 'adjusted':
                prog = subscription_month_progress(
                    linked_sub, obj.txn_date.year, obj.txn_date.month, hide_investments=_hides_investments(request),
                )
                messages.info(
                    request,
                    f'Adjusted manual "{linked_sub.name}" cash balance to ₹{prog["manual_total"]:,.0f}.',
                )
        if learn_sub_kw and obj.source != 'MANUAL':
            if append_learned_keyword(
                linked_sub, obj, promote_online=obj.amount >= linked_sub.amount,
            ):
                messages.info(
                    request,
                    f'Saved "{linked_sub.match_keyword}" to auto-match future "{linked_sub.name}" payments.',
                )
        elif sub_linked_now:
            prog = subscription_month_progress(
                linked_sub, obj.txn_date.year, obj.txn_date.month, hide_investments=_hides_investments(request),
            )
            if prog['status'] == 'PARTIAL':
                messages.info(
                    request,
                    f'Tracked ₹{obj.amount:,.0f} as partial payment for "{linked_sub.name}" '
                    f'(₹{prog["paid_total"]:,.0f} / ₹{linked_sub.amount:,.0f} · ₹{prog["remaining"]:,.0f} left).',
                )
    if obj.is_emi and obj.emi_reference and obj.emi_total_installments:
        _expenses(request).filter(
            is_emi=True, emi_reference=obj.emi_reference
        ).exclude(pk=obj.pk).update(emi_total_installments=obj.emi_total_installments)
    if new_category and not obj.is_cash_park and (creating or new_category.pk != previous_category or remember):
        res = learn_category_detailed(obj, new_category, request.user, apply_to_similar=bool(remember), learn_rule=True)
        if res.rule_status == 'conflicted':
            cats_str = ' / '.join(res.conflict_categories[:4])
            detail = f' ({cats_str})' if cats_str else ''
            messages.info(
                request,
                f'Mixed categories for {obj.merchant}{detail} — auto-categorisation paused; future transactions will ask you.',
            )
        elif res.refiled:
            messages.info(
                request,
                f'Learned: {obj.merchant} → {new_category.name} (re-filed {res.refiled} past '
                f'transaction{"s" if res.refiled != 1 else ""}).',
            )
        elif res.rule_status == 'learned':
            messages.info(request, f'Remembered: {obj.merchant} → {new_category.name} for future transactions.')
        elif res.rule_status == 'txn_only':
            messages.info(
                request,
                f'Moved {obj.merchant} → {new_category.name} (this order only — future orders keep default).',
            )
    elif new_category and (obj.category_source == 'NONE' or obj.review_reason):
        obj.category_source = 'USER'
        obj.category_confidence = 1.0
        obj.review_reason = ''
        obj.save(update_fields=['category_source', 'category_confidence', 'review_reason', 'updated_at'])
    elif not new_category and not creating and previous_category:
        obj.category_source = 'USER'
        obj.category_confidence = None
        obj.review_reason = ''
        obj.save(update_fields=['category_source', 'category_confidence', 'review_reason', 'updated_at'])
    if not creating and not obj.is_cash_park:
        if (
            obj.direction != 'DEBIT'
            or obj.currency != 'INR'
            or (obj.category_id and obj.category and obj.category.kind != 'SPEND')
        ):
            trimmed = trim_cash_park_allocations_to(obj, Decimal('0.00'))
        else:
            trimmed = trim_cash_park_allocations_to(obj, obj.net_amount)
        if trimmed > Decimal('0.00'):
            messages.info(request, f'Returned ₹{trimmed:,.0f} back to Cash Park.')
    apply_flags(obj, hide_investments=_hides_investments(request))
    _unlink_stale_pair_if_non_transfer(obj)
    if _settle_if_transfer_or_credit(obj):
        obj.refresh_from_db()
    return obj


@_require_expenses
@require_POST
def expense_add(request):
    group = _group(request)
    form = ExpenseForm(request.POST, group=group, hide_investments=_hides_investments(request))
    if form.is_valid():
        obj = _save_expense(request, form, creating=True)
        deduct_cp = (request.POST.get('deduct_cash_park') or '').strip().lower() in ('1', 'true', 'on', 'yes')
        cp_linked = Decimal('0.00')
        if deduct_cp and obj.is_spend and obj.currency == 'INR':
            try:
                res = link_existing_expense_to_cash_park(group, obj, user=request.user)
                cp_linked = res['linked_amount']
            except CashParkError:
                cp_linked = Decimal('0.00')
            if cp_linked > Decimal('0.00'):
                update_fields = ['updated_at']
                if not obj.channel or obj.channel == 'OTHER':
                    obj.channel = 'CASH'
                    update_fields.append('channel')
                if not obj.payment_source_id:
                    obj.payment_source = get_or_create_cash_payment_source(group)
                    update_fields.append('payment_source')
                if len(update_fields) > 1:
                    obj.save(update_fields=update_fields)
        if cp_linked > Decimal('0.00'):
            messages.success(
                request,
                f'Added ₹{obj.amount:,.0f} at {obj.merchant} (₹{cp_linked:,.0f} deducted from Cash Park).',
            )
        else:
            messages.success(request, f'Added ₹{obj.amount:,.0f} at {obj.merchant}.')
    else:
        messages.error(request, 'Could not add expense — ' + _form_errors(form))
    return safe_redirect(request, 'expenses_home')


@_require_expenses
@require_POST
def expense_edit(request, pk):
    group = _group(request)
    expense = get_object_or_404(_expenses(request), pk=pk, is_deleted=False)
    previous_category = expense.category_id  # is_valid() copies the POSTed values onto the instance
    previous_sub_id = expense.manual_subscription_id
    form = ExpenseForm(request.POST, instance=expense, group=group, hide_investments=_hides_investments(request))
    if form.is_valid():
        try:
            obj = _save_expense(request, form, previous_category, previous_sub_id=previous_sub_id)
        except CashParkError as exc:
            messages.error(request, str(exc))
            return safe_redirect(request, 'expenses_home')
        messages.success(request, f'Updated {obj.merchant}.')
    else:
        messages.error(request, 'Could not update expense — ' + _form_errors(form))
    return safe_redirect(request, 'expenses_home')


@_require_expenses
@require_POST
def expense_quick_category(request, pk):
    """Inline 1-tap category reassignment for fast ledger triage (AJAX JSON or redirect)."""
    expense = get_object_or_404(_expenses(request), pk=pk, is_deleted=False)
    if expense.is_cash_park:
        return _json_error_or_redirect(
            request,
            'Unpark this Cash Park withdrawal before recategorising.',
            status=400,
        )
    cat_raw = (request.POST.get('category') or '').strip()
    remember = request.POST.get('remember') in ('1', 'true', 'on', 'yes')
    wants_json = _wants_json(request)

    learned = 0
    rule_status = 'unchanged'
    conflict_categories: list[str] = []
    settled_ids: list[int] = []
    if not cat_raw:
        expense.category = None
        expense.category_source = 'USER'
        expense.category_confidence = None
        expense.review_reason = ''
        expense.save(update_fields=['category', 'category_source', 'category_confidence', 'review_reason', 'updated_at'])
        cat_payload = None
    else:
        if not cat_raw.isdigit():
            return _json_error_or_redirect(request, 'Invalid category.')
        category = get_object_or_404(_visible_categories(request), pk=int(cat_raw))
        res = learn_category_detailed(expense, category, request.user, apply_to_similar=remember, learn_rule=True)
        learned = res.refiled
        rule_status = res.rule_status
        conflict_categories = list(res.conflict_categories or [])
        if not expense.is_cash_park and category.kind != 'SPEND':
            trim_cash_park_allocations_to(expense, Decimal('0.00'))
        _unlink_stale_pair_if_non_transfer(expense)
        settled_ids = _settle_if_transfer_or_credit(expense)
        if settled_ids:
            expense.refresh_from_db()
            if expense.category is not None:
                category = expense.category
        cat_payload = _category_payload(category)

    if wants_json:
        return JsonResponse({
            'ok': True,
            'id': expense.pk,
            'category': cat_payload,
            'category_source': expense.get_category_source_display(),
            'learned_count': learned,
            'settled': bool(settled_ids),
            'rule_status': rule_status,
            'conflict_categories': conflict_categories,
            'review_reason': expense.review_reason,
            'needs_review': expense.needs_review,
            'merchant': expense.merchant,
        })
    if cat_payload:
        msg = f'Moved {expense.merchant} to {cat_payload["name"]}.'
        if rule_status == 'conflicted':
            msg += ' Mixed categories detected — auto-categorisation paused for this merchant.'
        elif rule_status == 'txn_only':
            msg += ' This order only — future orders keep default.'
        elif learned:
            msg += f' Also updated {learned} matching transaction{"s" if learned != 1 else ""}.'
        messages.success(request, msg)
    else:
        messages.success(request, f'Cleared category on {expense.merchant}.')
    return safe_redirect(request, 'expenses_home')


@_require_expenses
@require_POST
def expense_triage(request, pk):
    """1-tap triage for ambiguous UPI outflows and review-flagged rows (Expense vs Transfer vs CC Payment)."""
    expense = get_object_or_404(_expenses(request), pk=pk, is_deleted=False)
    if expense.is_cash_park:
        return _json_error_or_redirect(
            request,
            'Unpark this Cash Park withdrawal before recategorising.',
            status=400,
        )
    decision = (request.POST.get('decision') or '').strip().lower()
    cat_raw = (request.POST.get('category') or '').strip()
    remember = request.POST.get('remember') in ('1', 'true', 'on', 'yes')
    wants_json = _wants_json(request)

    if decision not in ('expense', 'transfer', 'cc_payment'):
        return _json_error_or_redirect(request, 'Invalid triage decision.')

    prev_is_spend = expense.is_spend
    category = None
    if decision == 'transfer':
        cats = categories_by_name(expense.group)
        category = cats.get('Transfers') or _visible_categories(request, kind='TRANSFER').filter(name='Transfers').first()
        if category is None:
            return _json_error_or_redirect(request, 'Transfers category is not configured.')
    elif decision == 'cc_payment':
        cats = categories_by_name(expense.group)
        category = cats.get('Credit Card Payment') or _visible_categories(request, kind='TRANSFER').filter(name='Credit Card Payment').first()
        if category is None:
            return _json_error_or_redirect(request, 'Credit Card Payment category is not configured.')
    elif cat_raw:
        if not cat_raw.isdigit():
            return _json_error_or_redirect(request, 'Invalid category.')
        category = get_object_or_404(_visible_categories(request), pk=int(cat_raw))

    learned = 0
    rule_status = 'unchanged'
    conflict_categories: list[str] = []
    if category is not None:
        res = learn_category_detailed(
            expense,
            category,
            request.user,
            apply_to_similar=remember,
            learn_rule=remember,
        )
        learned = res.refiled
        rule_status = res.rule_status
        conflict_categories = list(res.conflict_categories or [])
        if expense.review_reason:
            expense.review_reason = ''
            expense.save(update_fields=['review_reason', 'updated_at'])
    else:
        # Marked as Expense without choosing a specific category yet: clear triage & non-spend tag
        if expense.category and expense.category.kind != 'SPEND':
            expense.category = None
        expense.category_source = 'USER'
        expense.category_confidence = None
        expense.review_reason = ''
        expense.save(update_fields=['category', 'category_source', 'category_confidence', 'review_reason', 'updated_at'])

    if not expense.is_cash_park and category is not None and category.kind != 'SPEND':
        trim_cash_park_allocations_to(expense, Decimal('0.00'))

    _unlink_stale_pair_if_non_transfer(expense)
    settled_ids: list[int] = []
    if decision in ('transfer', 'cc_payment') or (
        category and (category.kind == 'TRANSFER' or category.name in ('Credit Card Payment', 'Transfers'))
    ):
        settled_ids = _settle_if_transfer_or_credit(expense)
        if settled_ids:
            expense.refresh_from_db()
            if expense.category is not None:
                category = expense.category

    cat_payload = _category_payload(category)
    spend_changed = prev_is_spend != expense.is_spend

    if wants_json:
        return JsonResponse({
            'ok': True,
            'id': expense.pk,
            'decision': decision,
            'category': cat_payload,
            'category_source': expense.get_category_source_display(),
            'learned_count': learned,
            'settled': bool(settled_ids),
            'rule_status': rule_status,
            'conflict_categories': conflict_categories,
            'review_reason': expense.review_reason,
            'needs_review': expense.needs_review,
            'spend_changed': spend_changed,
            'merchant': expense.merchant,
        })

    if decision == 'transfer':
        msg = f'Marked {expense.merchant} as Transfer (excluded from spend).'
    elif decision == 'cc_payment':
        msg = f'Marked {expense.merchant} as Credit Card Payment.'
    elif cat_payload:
        msg = f'Marked {expense.merchant} as Expense ({cat_payload["name"]}).'
    else:
        msg = f'Marked {expense.merchant} as Expense.'
    if learned:
        msg += f' Updated {learned} similar transaction{"s" if learned != 1 else ""}.'
    messages.success(request, msg)
    return safe_redirect(request, 'expenses_home')


@_require_expenses
@require_POST
def expense_bulk_action(request):
    """Bulk categorise, review, or remove selected expenses inside the household."""
    action = (request.POST.get('action') or '').strip().lower()
    raw_ids = request.POST.getlist('ids')
    if len(raw_ids) == 1 and ',' in raw_ids[0]:
        raw_ids = [x.strip() for x in raw_ids[0].split(',') if x.strip()]
    ids = [int(raw) for raw in raw_ids[:200] if str(raw).isdigit()]
    if not ids or action not in ('categorise', 'review', 'delete'):
        messages.error(request, 'Select one or more transactions and choose a valid action.')
        return safe_redirect(request, 'expenses_home')

    qs = _expenses(request).filter(pk__in=ids, is_deleted=False)
    items = list(qs.select_related('category'))
    if not items:
        messages.info(request, 'No matching transactions were updated.')
        return safe_redirect(request, 'expenses_home')

    if action == 'categorise':
        cat_raw = (request.POST.get('category') or '').strip()
        if not cat_raw.isdigit():
            messages.error(request, 'Choose a category for the selected transactions.')
            return safe_redirect(request, 'expenses_home')
        category = get_object_or_404(_visible_categories(request), pk=int(cat_raw))
        non_park_items = [e for e in items if not e.is_cash_park]
        skipped_park = len(items) - len(non_park_items)
        if not non_park_items:
            messages.error(
                request,
                'Unpark Cash Park withdrawals before recategorising.',
            )
            return safe_redirect(request, 'expenses_home')
        non_park_ids = [e.pk for e in non_park_items]
        updated = qs.filter(is_cash_park=False).update(
            category=category,
            category_source='USER',
            category_confidence=1.0,
            review_reason='',
            updated_at=timezone.now(),
        )
        group = _group(request)
        if category.kind != 'SPEND':
            CashParkAllocation.objects.filter(group=group, expense_id__in=non_park_ids).delete()
        if category.kind == 'TRANSFER' or category.name in ('Credit Card Payment', 'Transfers'):
            dates = [e.txn_date for e in non_park_items]
            settle_internal_movements(group, min(dates), until=max(dates))
            auto_track_statement_payments(group)
        elif category.kind == 'SPEND':
            Expense.objects.filter(group=group, paired_expense_id__in=non_park_ids).update(
                paired_expense=None, updated_at=timezone.now(),
            )
        msg = f'Categorised {updated} transaction{"s" if updated != 1 else ""} as {category.name}.'
        if skipped_park:
            msg += (
                f' Skipped {skipped_park} Cash Park withdrawal'
                f'{"s" if skipped_park != 1 else ""} (unpark first to recategorise).'
            )
        messages.success(request, msg)
    elif action == 'review':
        updated = qs.update(flag_reviewed=True, review_reason='', updated_at=timezone.now())
        messages.success(
            request,
            f'Marked {updated} transaction{"s" if updated != 1 else ""} as reviewed.',
        )
    elif action == 'delete':
        manual_ids = [e.pk for e in items if e.source == 'MANUAL']
        imported_ids = [e.pk for e in items if e.source != 'MANUAL']
        removed = 0
        with transaction.atomic():
            if manual_ids:
                deleted_cnt, _ = _expenses(request).filter(pk__in=manual_ids, source='MANUAL').delete()
                removed += deleted_cnt
            if imported_ids:
                removed += _expenses(request).filter(pk__in=imported_ids).update(
                    is_deleted=True, updated_at=timezone.now(),
                )
                cleanup_allocations_for_soft_deleted_expenses(_group(request), imported_ids)
        messages.success(
            request,
            f'Removed {removed} transaction{"s" if removed != 1 else ""}.',
        )
    return safe_redirect(request, 'expenses_home')


@_require_expenses
@require_POST
def expense_delete(request, pk):
    expense = get_object_or_404(_expenses(request), pk=pk, is_deleted=False)
    with transaction.atomic():
        if expense.source == 'MANUAL':
            expense.delete()
        else:
            expense.is_deleted = True
            expense.save(update_fields=['is_deleted', 'updated_at'])
            cleanup_allocations_for_soft_deleted_expense(expense)
    messages.success(request, f'Removed {expense.merchant}.')
    return safe_redirect(request, 'expenses_home')


@_require_expenses
@require_POST
def expense_review(request, pk):
    expense = get_object_or_404(_expenses(request), pk=pk)
    expense.flag_reviewed = request.POST.get('action') != 'reopen'
    update_fields = ['flag_reviewed', 'updated_at']
    if expense.flag_reviewed and expense.review_reason:
        expense.review_reason = ''
        update_fields.append('review_reason')
    expense.save(update_fields=update_fields)
    messages.success(request, 'Marked as fine.' if expense.flag_reviewed else 'Flag reopened.')
    return safe_redirect(request, 'expenses_home')


@_require_expenses
@require_POST
def expense_set_emi_tenure(request):
    visible_qs = _expenses(request)
    ref = request.POST.get('ref', '').strip()
    expense_id_raw = (request.POST.get('expense_id') or '').strip()
    expense_id = int(expense_id_raw) if expense_id_raw.isdigit() else None
    total_raw = request.POST.get('total_installments', '').strip()
    num_raw = request.POST.get('installment_num', '').strip()

    total_val = int(total_raw) if total_raw.isdigit() and 1 <= int(total_raw) <= 360 else None
    num_val = int(num_raw) if num_raw.isdigit() and 1 <= int(num_raw) <= 360 else None

    if total_val is not None:
        if ref:
            updated = visible_qs.filter(is_emi=True, emi_reference=ref).update(emi_total_installments=total_val)
            if not updated:
                raise Http404
            if num_val is not None:
                if expense_id:
                    target = visible_qs.filter(pk=expense_id).first()
                    if target:
                        visible_qs.filter(
                            is_emi=True, emi_reference=ref, txn_date=target.txn_date
                        ).update(emi_installment_num=num_val)
                else:
                    visible_qs.filter(is_emi=True, emi_reference=ref).update(emi_installment_num=num_val)
            messages.success(request, f"Updated tenure for Loan ••{ref} to {total_val} installments.")
        elif expense_id:
            exp = get_object_or_404(visible_qs, pk=expense_id)
            exp.emi_total_installments = total_val
            if num_val is not None:
                exp.emi_installment_num = num_val
            exp.save(update_fields=['emi_total_installments', 'emi_installment_num', 'updated_at'])
            if exp.emi_reference:
                visible_qs.filter(is_emi=True, emi_reference=exp.emi_reference).update(emi_total_installments=total_val)
            messages.success(request, f"Updated tenure to {total_val} installments.")

    if _wants_json(request):
        return JsonResponse({'ok': True, 'total': total_val, 'num': num_val})
    return safe_redirect(request, 'expenses_home')


@_require_expenses
@require_POST
def expenses_ai_audit(request):
    """Run an on-demand Gemini AI forensic audit across recent transactions with rate-limiting guardrails."""
    group = _group(request)
    status = audit_cooldown_status(group)
    if not status['can_audit']:
        rem_msg = f"{status['remaining_days']}d {status['remaining_hours']}h" if status['remaining_days'] else f"{status['remaining_hours']}h"
        messages.warning(
            request,
            f"AI audit can only be run once a week. "
            f"Next audit is available in {rem_msg} (on {status['next_available']:%d %b at %I:%M %p})."
        )
        return safe_redirect(request, 'expenses_home')

    lock_key = f'exp_ai_audit_lock:{group.pk}'
    if not cache.add(lock_key, 1, timeout=180):
        messages.warning(request, 'An AI forensic audit is already running for your household. Please wait a moment.')
        return safe_redirect(request, 'expenses_home')
    try:
        flagged_count = ai_audit_expenses(group, limit=60, user=request.user, hide_investments=_hides_investments(request))
    finally:
        cache.delete(lock_key)
    if flagged_count > 0:
        messages.warning(
            request,
            f'AI forensic audit completed: flagged {flagged_count} suspicious transaction{"s" if flagged_count != 1 else ""} for review.'
        )
        return redirect(reverse('expenses_home') + '?flagged=1')
    messages.success(request, 'AI forensic audit completed: all recent transactions look healthy with no anomalies detected.')
    return safe_redirect(request, 'expenses_home')
