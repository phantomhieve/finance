import datetime
from decimal import Decimal
from functools import wraps
from itertools import groupby
import logging
import secrets
import time
from urllib.parse import quote

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Count, Q
from django.http import Http404, HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from pftracker.utils import feature_enabled, fy_start_year, safe_redirect
from portfolio.emails import app_url
from tracker.services import parse_fy_param

from . import crypto, gmail
from .anomaly import ai_audit_expenses, apply_flags, audit_cooldown_status
from .emi import emi_projection
from .forms import CategoryForm, ExpenseForm, ManualSubscriptionForm, PaymentSourceForm, StatementUploadForm
from .models import (
    CardStatement, Expense, ExpenseCategory, GmailAccount, ManualSubscription,
    MerchantRule, PaymentSource, StatementLine,
)
from .services import (
    INVESTMENT_CATEGORY, ai_categorise_pending, all_refunds_q, available_fys, ensure_default_categories,
    fy_summary, learn_category, manual_merchant, month_summary, monthly_trend, range_summary,
    reconcile_refunds, shift_month, subscription_q,
)
from .statements import card_family_ids, read_pdf, reconcile, resolve_line, retry_locked_statements, upcoming_dues
from .subscriptions import (
    link_expense_to_subscription,
    log_manual_subscription_expense,
    pending_subscriptions_for_month,
    reconcile_manual_subscriptions,
)
from .sync import sync_account

logger = logging.getLogger(__name__)

INLINE_SYNC_SECONDS = 20
_OAUTH_STATE_KEY = 'expenses_gmail_oauth_state'
_OAUTH_STATE_TTL = 600  # 10 minutes
_VAULT_UNLOCK_KEY = 'portfolio_unlocked_at'  # shared with portfolio/jewellery (portfolio_unlock view)
_MAX_STATEMENT_UNLOCK_ATTEMPTS = 5
_MAX_STATEMENT_GROUP_UNLOCK_ATTEMPTS = 10
_STATEMENT_LOCKOUT_SECONDS = 300


def _require_expenses(view_func):
    @login_required
    @wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        if not getattr(request.user, 'can_view_expenses', False):
            return HttpResponseForbidden('You do not have permission to view this page.')
        if request.user.group is None or not feature_enabled(request.user, 'expenses'):
            raise Http404
        locked = _expenses_locked(request)
        if locked:
            if request.headers.get('x-requested-with') == 'XMLHttpRequest' or 'application/json' in request.headers.get('accept', ''):
                return JsonResponse({'ok': False, 'locked': True, 'error': 'Expenses are locked. Unlock to continue.'}, status=403)
            nxt = request.get_full_path() if request.method == 'GET' else reverse('expenses_home')
            return redirect(reverse('portfolio_unlock') + '?next=' + quote(nxt))
        return view_func(request, *args, **kwargs)
    return _wrapped


def _expenses_locked(request):
    """Second factor: when the household has set a vault password, expenses need the same
    password / passkey unlock as the portfolio (the unlock session is shared). The unlock stays
    valid for EXPENSES_UNLOCK_TTL seconds. Households without a vault password are not gated."""
    group = request.user.group
    if not group or not group.portfolio_password:
        return False
    from portfolio.views import is_vault_session_valid
    return not is_vault_session_valid(request.session, group, ttl=settings.EXPENSES_UNLOCK_TTL)


def _group(request):
    return request.user.group


def _hides_investments(request):
    return not getattr(request.user, 'can_view_portfolio', False)


def _expenses(request):
    """The household's expenses this user may see (investment debits are portfolio-only)."""
    qs = Expense.objects.filter(group=_group(request))
    if _hides_investments(request):
        qs = qs.exclude(category__name=INVESTMENT_CATEGORY)
    return qs


def _form_errors(form):
    return '; '.join(
        f"{(form.fields[f].label or f.replace('_', ' ').capitalize()) if f in form.fields else 'Form'}: {', '.join(e)}"
        for f, e in form.errors.items()
    )


def _parse_month(raw, today):
    try:
        y, m = (int(x) for x in (raw or '').split('-'))
        if 2000 <= y <= 2099 and 1 <= m <= 12:
            return y, m
    except ValueError:
        pass
    return today.year, today.month


def _parse_date(raw):
    raw = (raw or '').strip()
    if not raw or len(raw) != 10:
        return None
    try:
        d = datetime.date.fromisoformat(raw)
    except ValueError:
        return None
    return d if 2000 <= d.year <= 2099 else None


def _expense_payload(e, edit_tmpl=None, delete_tmpl=None, review_tmpl=None):
    return {
        'id': e.pk, 'amount': str(e.amount), 'direction': e.direction, 'txn_date': e.txn_date.isoformat(),
        'merchant': e.merchant, 'category': e.category_id or '', 'payment_source': e.payment_source_id or '',
        'member': e.member_id or '', 'notes': e.notes, 'source': e.get_source_display(),
        'category_source': e.get_category_source_display(), 'raw': e.merchant_raw,
        'subject': e.email_subject, 'flag_reasons': e.flag_reasons or [],
        'flagged': e.needs_review, 'reviewed': e.flag_reviewed,
        'is_refunded': e.is_refunded, 'is_fully_refunded': e.is_fully_refunded,
        'refunded_amount': str(e.refunded_amount),
        'refund_date': e.refund_date.isoformat() if e.refund_date else '',
        'net_amount': str(e.net_amount),
        'is_emi': e.is_emi, 'emi_reference': e.emi_reference,
        'emi_installment_num': e.emi_installment_num,
        'emi_total_installments': e.emi_total_installments,
        'emi_component': e.emi_component,
        'edit_url': edit_tmpl.replace('0', str(e.pk)) if edit_tmpl else reverse('expense_edit', args=[e.pk]),
        'delete_url': delete_tmpl.replace('0', str(e.pk)) if delete_tmpl else reverse('expense_delete', args=[e.pk]),
        'review_url': review_tmpl.replace('0', str(e.pk)) if review_tmpl else reverse('expense_review', args=[e.pk]),
    }


def _is_transfer_row(e: Expense) -> bool:
    if e.category and (e.category.kind == 'TRANSFER' or e.category.name in ('Credit Card Payment', 'Transfers')):
        return True
    if e.payment_source and e.payment_source.kind == 'CREDIT_CARD' and e.merchant == 'Credit Card Bill Payment':
        return True
    return False


def _collapse_transfer_legs(rows: list[Expense], group, start, end, hide_investments: bool = False) -> list[Expense]:
    """Suppress the redundant CREDIT leg (Leg 2) of internal transfers and credit card bill payments
    when a matching DEBIT leg (Leg 1) exists within ±4 days, and attach `paired_source` to Leg 1."""
    credit_legs = [e for e in rows if e.direction == 'CREDIT' and _is_transfer_row(e)]
    if not credit_legs:
        return rows

    row_debits = [e for e in rows if e.direction == 'DEBIT']
    row_debit_ids = {e.pk for e in row_debits}
    boundary_qs = (
        Expense.objects.filter(
            group=group,
            is_deleted=False,
            refund_of__isnull=True,
            direction='DEBIT',
            txn_date__gte=start - datetime.timedelta(days=4),
            txn_date__lte=end + datetime.timedelta(days=4),
        )
        .exclude(pk__in=row_debit_ids)
    )
    if hide_investments:
        boundary_qs = boundary_qs.exclude(category__name=INVESTMENT_CATEGORY)
    boundary_debits = list(boundary_qs.select_related('category', 'payment_source'))
    all_debits = row_debits + boundary_debits

    from collections import defaultdict
    debits_by_amount_currency = defaultdict(list)
    for d in all_debits:
        debits_by_amount_currency[(d.amount, d.currency)].append(d)

    used_debits: set[int] = set()
    hidden_credits: set[int] = set()

    for c in credit_legs:
        bucket = debits_by_amount_currency.get((c.amount, c.currency), [])
        candidates = [
            d for d in bucket
            if d.pk not in used_debits
            and abs((d.txn_date - c.txn_date).days) <= 4
            and (d.payment_source_id != c.payment_source_id or d.payment_source_id is None)
        ]
        if not candidates:
            continue
        candidates.sort(key=lambda d: (0 if _is_transfer_row(d) else 1, abs((d.txn_date - c.txn_date).days), d.pk))
        match_d = candidates[0]
        used_debits.add(match_d.pk)
        hidden_credits.add(c.pk)
        if c.payment_source:
            match_d.paired_source = c.payment_source

    if not hidden_credits:
        return rows
    return [e for e in rows if e.pk not in hidden_credits]


# ---------------------------------------------------------------------------
# Month / year views
# ---------------------------------------------------------------------------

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
    f_member = request.GET.get('member', '')
    f_source = request.GET.get('source', '')
    f_flagged = request.GET.get('flagged') == '1'
    f_refunds = request.GET.get('refunds') == '1'
    f_emis = request.GET.get('emis') == '1'
    f_subs = request.GET.get('subs') == '1'
    f_query = request.GET.get('q', '').strip()
    raw_sort = request.GET.get('sort', 'date').strip()
    f_sort = raw_sort if raw_sort in ('date', 'amount_desc', 'amount_asc') else 'date'

    qs = (_expenses(request).filter(is_deleted=False, refund_of__isnull=True, txn_date__gte=summary['start'], txn_date__lte=summary['end'])
          .select_related('category', 'payment_source', 'member', 'manual_subscription'))
    if f_cat == 'none':
        qs = qs.filter(category__isnull=True)
    elif f_cat.isdigit():
        qs = qs.filter(category_id=int(f_cat))
    if f_member.isdigit():
        qs = qs.filter(member_id=int(f_member))
    if f_source in ('EMAIL', 'STATEMENT', 'MANUAL'):
        qs = qs.filter(source=f_source)
    if f_flagged:
        qs = qs.filter(is_flagged=True, flag_reviewed=False)
    if f_refunds:
        qs = qs.filter(all_refunds_q())
    if f_emis:
        qs = qs.filter(is_emi=True)
    if f_subs:
        qs = qs.filter(subscription_q())
    if f_query:
        qs = qs.filter(Q(merchant__icontains=f_query) | Q(notes__icontains=f_query) | Q(merchant_raw__icontains=f_query))
    rows = _collapse_transfer_legs(list(qs), group, summary['start'], summary['end'], hide_investments=hide_inv)
    if f_sort == 'amount_desc':
        rows.sort(key=lambda e: (e.net_amount, e.txn_date, e.pk), reverse=True)
        days = [{
            'date': None,
            'group_label': f'Highest amount first · {len(rows)} transaction{"s" if len(rows) != 1 else ""}',
            'items': rows,
            'spend': sum((e.net_amount for e in rows if e.is_spend and e.currency == 'INR'), Decimal('0.00')),
        }] if rows else []
    elif f_sort == 'amount_asc':
        rows.sort(key=lambda e: (e.net_amount, e.txn_date, e.pk))
        days = [{
            'date': None,
            'group_label': f'Lowest amount first · {len(rows)} transaction{"s" if len(rows) != 1 else ""}',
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
    categories = ExpenseCategory.objects.filter(group=group)
    if hide_inv:
        categories = categories.exclude(name=INVESTMENT_CATEGORY)
    categories = list(categories)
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
    emi_plan = emi_projection(
        group, summary['start'], summary['end'], today=today,
        ongoing=summary['emi_summary']['ongoing'], hide_investments=hide_inv,
    )
    pending_subs = pending_subscriptions_for_month(group, year, month, hide_investments=hide_inv) if not is_custom_range else []
    context = {
        'summary': summary,
        'emi_plan': emi_plan,
        'pending_subs': pending_subs,
        'days': days,
        'row_count': len(rows),
        'payload': {str(e.pk): _expense_payload(e, edit_tmpl, delete_tmpl, review_tmpl) for e in rows},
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
        'f_cat': f_cat, 'f_member': f_member, 'f_source': f_source, 'f_flagged': f_flagged,
        'f_refunds': f_refunds, 'f_emis': f_emis, 'f_subs': f_subs, 'f_query': f_query, 'f_sort': f_sort,
        'is_filtered': bool(f_cat or f_member or f_source or f_flagged or f_refunds or f_emis or f_subs or f_query or f_sort != 'date'),
        'quick_categories': [
            {'id': c.pk, 'name': c.name, 'icon': c.icon or 'category', 'hue': c.hue, 'kind': c.kind}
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
    categories_qs = ExpenseCategory.objects.filter(group=group, kind='SPEND')
    if hide_inv:
        categories_qs = categories_qs.exclude(name=INVESTMENT_CATEGORY)
    categories = list(categories_qs)
    manual_subs = summary['subscriptions'].get('manual_subscriptions', [])
    manual_subs_payload = {
        str(s.pk): {
            'id': s.pk,
            'name': s.name,
            'amount': str(s.amount),
            'category': str(s.category_id or ''),
            'frequency': s.frequency,
            'payment_mode': s.payment_mode,
            'match_keyword': s.match_keyword,
            'auto_log': s.auto_log,
            'billing_day': s.billing_day,
            'start_date': s.start_date.isoformat(),
            'payment_source': str(s.payment_source_id or ''),
            'notes': s.notes,
            'is_active': s.is_active,
        }
        for s in manual_subs
    }
    return render(request, 'expenses/year.html', {
        'summary': summary,
        'fy_start': fy_start,
        'fy_options': available_fys(group, hide_investments=hide_inv),
        'today': today,
        'categories': categories,
        'payment_sources': PaymentSource.objects.filter(group=group),
        'manual_subs': manual_subs,
        'manual_subs_payload': manual_subs_payload,
        'chart': {
            'labels': [m['label'] for m in summary['months']],
            'params': [m['param'] for m in summary['months']],
            'totals': [float(m['total']) for m in summary['months']],
            'partial': [m['partial'] for m in summary['months']],
            'stack': summary['stack'],
            'avg': float(summary['avg_month']),
        },
    })


@_require_expenses
def expenses_subscriptions(request):
    """Dedicated Subscriptions & Recurring Bills hub (manual/offline + auto-detected digital/telecom)."""
    group = _group(request)
    hide_inv = _hides_investments(request)
    today = timezone.localdate()
    current = fy_start_year(today)
    fy_start = parse_fy_param(request.GET.get('fy'), current)
    ensure_default_categories(group)
    summary = fy_summary(group, fy_start, today=today, hide_investments=hide_inv)
    subs = summary['subscriptions']
    categories_qs = ExpenseCategory.objects.filter(group=group, kind='SPEND')
    if hide_inv:
        categories_qs = categories_qs.exclude(name=INVESTMENT_CATEGORY)
    categories = list(categories_qs)
    manual_subs = subs.get('manual_subscriptions', [])
    manual_subs_payload = {
        str(s.pk): {
            'id': s.pk,
            'name': s.name,
            'amount': str(s.amount),
            'category': str(s.category_id or ''),
            'frequency': s.frequency,
            'payment_mode': s.payment_mode,
            'match_keyword': s.match_keyword,
            'auto_log': s.auto_log,
            'billing_day': s.billing_day,
            'start_date': s.start_date.isoformat(),
            'payment_source': str(s.payment_source_id or ''),
            'notes': s.notes,
            'is_active': s.is_active,
        }
        for s in manual_subs
    }
    return render(request, 'expenses/subscriptions.html', {
        'summary': summary,
        'subs': subs,
        'fy_start': fy_start,
        'fy_options': available_fys(group, hide_investments=hide_inv),
        'today': today,
        'categories': categories,
        'payment_sources': PaymentSource.objects.filter(group=group),
        'manual_subs': manual_subs,
        'manual_subs_payload': manual_subs_payload,
    })


@_require_expenses
@require_POST
def subscription_save(request, pk=None):
    group = _group(request)
    hide_inv = _hides_investments(request)
    qs = ManualSubscription.objects.filter(group=group)
    if hide_inv:
        qs = qs.exclude(category__name=INVESTMENT_CATEGORY)
    instance = get_object_or_404(qs, pk=pk) if pk else ManualSubscription(group=group, created_by=request.user)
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
        if sub.payment_mode == 'ONLINE' and sub.match_keyword and sub.is_active:
            matched = reconcile_manual_subscriptions(group, since=sub.start_date)
            if matched:
                extra_msg = f' Auto-linked {matched} matching online transaction{"s" if matched != 1 else ""}.'
        elif pk is None and sub.payment_mode == 'CASH' and form.cleaned_data.get('log_current_month') and sub.is_active:
            today = timezone.localdate()
            if sub.due_in_month(today.year, today.month):
                _, created = log_manual_subscription_expense(sub, request.user, today.year, today.month)
                if created:
                    extra_msg = f' Logged ₹{sub.amount:,.0f} into {today.strftime("%B")} expenses.'
        messages.success(request, f'Saved subscription "{sub.name}".{extra_msg}')
    else:
        messages.error(request, 'Could not save subscription — ' + _form_errors(form))
    return safe_redirect(request, 'expenses_year')


@_require_expenses
@require_POST
def subscription_log(request, pk):
    group = _group(request)
    hide_inv = _hides_investments(request)
    qs = ManualSubscription.objects.filter(group=group)
    if hide_inv:
        qs = qs.exclude(category__name=INVESTMENT_CATEGORY)
    sub = get_object_or_404(qs, pk=pk)
    today = timezone.localdate()
    year, month = _parse_month(request.POST.get('m'), today)
    _, created = log_manual_subscription_expense(sub, request.user, year, month)
    mo_lbl = datetime.date(year, month, 1).strftime('%B %Y')
    if created:
        messages.success(request, f'Logged "{sub.name}" (₹{sub.amount:,.0f}) into {mo_lbl} expenses.')
    else:
        messages.info(request, f'"{sub.name}" is already tracked for {mo_lbl}.')
    return safe_redirect(request, 'expenses_year')


@_require_expenses
@require_POST
def subscription_link(request, pk):
    """Link an existing online/statement Expense to a ManualSubscription (zero double-counting)."""
    group = _group(request)
    hide_inv = _hides_investments(request)
    sub_qs = ManualSubscription.objects.filter(group=group)
    if hide_inv:
        sub_qs = sub_qs.exclude(category__name=INVESTMENT_CATEGORY)
    sub = get_object_or_404(sub_qs, pk=pk)
    exp_raw = (request.POST.get('expense_id') or '').strip()
    if not exp_raw.isdigit():
        messages.error(request, 'Choose a valid transaction to link.')
        return safe_redirect(request, 'expenses_year')
    expense = get_object_or_404(_expenses(request), pk=int(exp_raw), is_deleted=False, direction='DEBIT')
    learn_kw = request.POST.get('learn_keyword') in ('1', 'true', 'on', 'yes')
    link_expense_to_subscription(sub, expense, learn_keyword=learn_kw)
    extra = f' Saved "{sub.match_keyword}" to auto-match future months.' if (learn_kw and sub.match_keyword) else ''
    messages.success(request, f'Linked {expense.merchant} (₹{expense.amount:,.0f}) to "{sub.name}".{extra}')
    return safe_redirect(request, 'expenses_year')


@_require_expenses
@require_POST
def subscription_toggle(request, pk):
    group = _group(request)
    hide_inv = _hides_investments(request)
    qs = ManualSubscription.objects.filter(group=group)
    if hide_inv:
        qs = qs.exclude(category__name=INVESTMENT_CATEGORY)
    sub = get_object_or_404(qs, pk=pk)
    sub.is_active = not sub.is_active
    sub.save(update_fields=['is_active', 'updated_at'])
    messages.success(request, f'{"Resumed" if sub.is_active else "Paused"} subscription "{sub.name}".')
    return safe_redirect(request, 'expenses_year')


@_require_expenses
@require_POST
def subscription_delete(request, pk):
    group = _group(request)
    hide_inv = _hides_investments(request)
    qs = ManualSubscription.objects.filter(group=group)
    if hide_inv:
        qs = qs.exclude(category__name=INVESTMENT_CATEGORY)
    sub = get_object_or_404(qs, pk=pk)
    name = sub.name
    sub.delete()
    messages.success(request, f'Deleted subscription "{name}". Already-logged ledger expenses were kept.')
    return safe_redirect(request, 'expenses_year')


# ---------------------------------------------------------------------------
# Expense CRUD
# ---------------------------------------------------------------------------

def _save_expense(request, form, previous_category=None, creating=False):
    remember = form.cleaned_data.get('remember')
    obj = form.save(commit=False)
    obj.group = _group(request)
    if creating:
        obj.source = 'MANUAL'
        obj.created_by = request.user
        obj.member = obj.member or request.user
    if 'merchant' in form.changed_data or creating:
        manual_merchant(obj)
    if 'is_emi' in form.changed_data:
        if obj.is_emi and not obj.emi_component:
            obj.emi_component = 'PURCHASE'
        elif not obj.is_emi:
            obj.emi_component = ''
    new_category = obj.category
    obj.save()
    if obj.is_emi and obj.emi_reference and obj.emi_total_installments:
        Expense.objects.filter(
            group=obj.group, is_emi=True, emi_reference=obj.emi_reference
        ).exclude(pk=obj.pk).update(emi_total_installments=obj.emi_total_installments)
    if new_category and (creating or new_category.pk != previous_category or remember):
        learned = learn_category(obj, new_category, request.user, apply_to_similar=remember)
        if learned:
            messages.info(request, f'Learned: {obj.merchant} → {new_category.name} (re-filed {learned} past '
                                   f'transaction{"s" if learned != 1 else ""}).')
    elif new_category and obj.category_source == 'NONE':
        obj.category_source = 'USER'
        obj.category_confidence = 1.0
        obj.save(update_fields=['category_source', 'category_confidence', 'updated_at'])
    elif not new_category and not creating and previous_category:
        obj.category_source = 'USER'
        obj.category_confidence = None
        obj.save(update_fields=['category_source', 'category_confidence', 'updated_at'])
    apply_flags(obj)
    return obj


@_require_expenses
@require_POST
def expense_add(request):
    group = _group(request)
    form = ExpenseForm(request.POST, group=group, hide_investments=_hides_investments(request))
    if form.is_valid():
        obj = _save_expense(request, form, creating=True)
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
    form = ExpenseForm(request.POST, instance=expense, group=group, hide_investments=_hides_investments(request))
    if form.is_valid():
        obj = _save_expense(request, form, previous_category)
        messages.success(request, f'Updated {obj.merchant}.')
    else:
        messages.error(request, 'Could not update expense — ' + _form_errors(form))
    return safe_redirect(request, 'expenses_home')


@_require_expenses
@require_POST
def expense_quick_category(request, pk):
    """Inline 1-tap category reassignment for fast ledger triage (AJAX JSON or redirect)."""
    group = _group(request)
    hide_inv = _hides_investments(request)
    expense = get_object_or_404(_expenses(request), pk=pk, is_deleted=False)
    cat_raw = (request.POST.get('category') or '').strip()
    remember = request.POST.get('remember') in ('1', 'true', 'on', 'yes')
    wants_json = (
        request.headers.get('x-requested-with') == 'XMLHttpRequest'
        or 'application/json' in request.headers.get('accept', '')
    )

    learned = 0
    if not cat_raw:
        expense.category = None
        expense.category_source = 'USER'
        expense.category_confidence = None
        expense.save(update_fields=['category', 'category_source', 'category_confidence', 'updated_at'])
        cat_payload = None
    else:
        if not cat_raw.isdigit():
            if wants_json:
                return JsonResponse({'ok': False, 'error': 'Invalid category.'}, status=400)
            messages.error(request, 'Invalid category.')
            return safe_redirect(request, 'expenses_home')
        cats = ExpenseCategory.objects.filter(group=group)
        if hide_inv:
            cats = cats.exclude(name=INVESTMENT_CATEGORY)
        category = get_object_or_404(cats, pk=int(cat_raw))
        learned = learn_category(expense, category, request.user, apply_to_similar=remember)
        cat_payload = {
            'id': category.pk,
            'name': category.name,
            'icon': category.icon or 'category',
            'hue': category.hue,
            'kind': category.kind,
        }

    if wants_json:
        return JsonResponse({
            'ok': True,
            'id': expense.pk,
            'category': cat_payload,
            'category_source': expense.get_category_source_display(),
            'learned_count': learned,
            'merchant': expense.merchant,
        })
    if cat_payload:
        msg = f'Moved {expense.merchant} to {cat_payload["name"]}.'
        if learned:
            msg += f' Also updated {learned} matching transaction{"s" if learned != 1 else ""}.'
        messages.success(request, msg)
    else:
        messages.success(request, f'Cleared category on {expense.merchant}.')
    return safe_redirect(request, 'expenses_home')


@_require_expenses
@require_POST
def expense_bulk_action(request):
    """Bulk categorise, review, or remove selected expenses inside the household."""
    group = _group(request)
    hide_inv = _hides_investments(request)
    action = (request.POST.get('action') or '').strip().lower()
    raw_ids = request.POST.getlist('ids')
    if len(raw_ids) == 1 and ',' in raw_ids[0]:
        raw_ids = [x.strip() for x in raw_ids[0].split(',') if x.strip()]
    ids = []
    for raw in raw_ids[:200]:
        if str(raw).isdigit():
            ids.append(int(raw))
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
        cats = ExpenseCategory.objects.filter(group=group)
        if hide_inv:
            cats = cats.exclude(name=INVESTMENT_CATEGORY)
        category = get_object_or_404(cats, pk=int(cat_raw))
        now = timezone.now()
        updated = qs.update(
            category=category,
            category_source='USER',
            category_confidence=1.0,
            updated_at=now,
        )
        messages.success(
            request,
            f'Categorised {updated} transaction{"s" if updated != 1 else ""} as {category.name}.',
        )
    elif action == 'review':
        updated = qs.update(flag_reviewed=True, updated_at=timezone.now())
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
        messages.success(
            request,
            f'Removed {removed} transaction{"s" if removed != 1 else ""}.',
        )
    return safe_redirect(request, 'expenses_home')


@_require_expenses
@require_POST
def expense_delete(request, pk):
    expense = get_object_or_404(_expenses(request), pk=pk, is_deleted=False)
    if expense.source == 'MANUAL':
        expense.delete()
    else:
        expense.is_deleted = True
        expense.save(update_fields=['is_deleted', 'updated_at'])
    messages.success(request, f'Removed {expense.merchant}.')
    return safe_redirect(request, 'expenses_home')


@_require_expenses
@require_POST
def expense_review(request, pk):
    expense = get_object_or_404(_expenses(request), pk=pk)
    expense.flag_reviewed = request.POST.get('action') != 'reopen'
    expense.save(update_fields=['flag_reviewed', 'updated_at'])
    messages.success(request, 'Marked as fine.' if expense.flag_reviewed else 'Flag reopened.')
    return safe_redirect(request, 'expenses_home')


@_require_expenses
@require_POST
def expense_set_emi_tenure(request):
    visible_qs = _expenses(request)
    ref = request.POST.get('ref', '').strip()
    expense_id = request.POST.get('expense_id')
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

    if request.headers.get('x-requested-with') == 'XMLHttpRequest' or 'application/json' in request.headers.get('accept', ''):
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

    flagged_count = ai_audit_expenses(group, limit=60, user=request.user, hide_investments=_hides_investments(request))
    if flagged_count > 0:
        messages.warning(
            request,
            f'AI forensic audit completed: flagged {flagged_count} suspicious transaction{"s" if flagged_count != 1 else ""} for review.'
        )
        return redirect(reverse('expenses_home') + '?flagged=1')
    messages.success(request, 'AI forensic audit completed: all recent transactions look healthy with no anomalies detected.')
    return safe_redirect(request, 'expenses_home')


# ---------------------------------------------------------------------------
# Settings: Gmail, cards, categories, learned rules
# ---------------------------------------------------------------------------

@_require_expenses
def expenses_settings(request):
    group = _group(request)
    ensure_default_categories(group)
    categories_qs = ExpenseCategory.objects.filter(group=group).annotate(
        n=Count('expenses', filter=Q(expenses__is_deleted=False))
    )
    rules_qs = MerchantRule.objects.filter(group=group).select_related('category').order_by('source', 'merchant_label')
    if _hides_investments(request):
        categories_qs = categories_qs.exclude(name=INVESTMENT_CATEGORY)
        rules_qs = rules_qs.exclude(category__name=INVESTMENT_CATEGORY)

    accounts_list = list(GmailAccount.objects.filter(group=group).select_related('user'))
    sources_list = list(
        PaymentSource.objects.filter(group=group)
        .select_related('owner')
        .annotate(
            n=Count('expenses', filter=Q(expenses__is_deleted=False), distinct=True),
            stmt_n=Count('statements', distinct=True),
        )
    )
    categories_list = list(categories_qs)
    rules_list = list(rules_qs)

    reconnect_count = sum(1 for a in accounts_list if a.needs_reconnect)
    cards_count = sum(1 for s in sources_list if s.kind == 'CREDIT_CARD')
    cards_with_pwd_count = sum(1 for s in sources_list if s.kind == 'CREDIT_CARD' and s.statement_password_enc)
    user_rules_count = sum(1 for r in rules_list if r.source == 'USER')
    ai_rules_count = len(rules_list) - user_rules_count

    return render(request, 'expenses/settings.html', {
        'accounts': accounts_list,
        'reconnect_count': reconnect_count,
        'active_accounts_count': len(accounts_list) - reconnect_count,
        'gmail_configured': gmail.is_configured(),
        'sources': sources_list,
        'cards_count': cards_count,
        'cards_with_pwd_count': cards_with_pwd_count,
        'bank_accounts_count': len(sources_list) - cards_count,
        'categories': categories_list,
        'rules': rules_list,
        'user_rules_count': user_rules_count,
        'ai_rules_count': ai_rules_count,
        'members': group.members.filter(user_type__in=('PRIMARY', 'ACCOUNT_HOLDER')),
        'kind_choices': PaymentSource.KIND_CHOICES,
        'category_kinds': ExpenseCategory.KIND_CHOICES,
        'redirect_uri': _redirect_uri(request),
    })


def _redirect_uri(request):
    path = reverse('expenses_gmail_callback')
    return app_url(path) or request.build_absolute_uri(path)


@_require_expenses
def gmail_connect(request):
    try:
        state = secrets.token_urlsafe(24)
        request.session[_OAUTH_STATE_KEY] = {
            'state': state,
            'uid': request.user.pk,
            'ts': time.time(),
        }
        url = gmail.build_auth_url(_redirect_uri(request), state, login_hint=request.GET.get('hint', ''))
    except gmail.GmailError as exc:
        messages.error(request, str(exc))
        return redirect('expenses_settings')
    return redirect(url)


@_require_expenses
def gmail_callback(request):
    raw_expected = request.session.pop(_OAUTH_STATE_KEY, None)
    incoming_state = str(request.GET.get('state') or '')
    state_ok = False
    if isinstance(raw_expected, dict):
        exp_state = str(raw_expected.get('state') or '')
        exp_uid = raw_expected.get('uid')
        exp_ts = raw_expected.get('ts', 0)
        if (
            exp_state
            and exp_uid == request.user.pk
            and (time.time() - float(exp_ts)) <= _OAUTH_STATE_TTL
            and secrets.compare_digest(exp_state, incoming_state)
        ):
            state_ok = True
    elif isinstance(raw_expected, str) and raw_expected:
        state_ok = secrets.compare_digest(raw_expected, incoming_state)

    if not state_ok:
        messages.error(request, 'Gmail connection expired or was tampered with — please try again.')
        return redirect('expenses_settings')
    if request.GET.get('error'):
        messages.error(request, 'Gmail access was not granted.')
        return redirect('expenses_settings')
    group = _group(request)
    try:
        tokens = gmail.exchange_code(request.GET.get('code', ''), _redirect_uri(request))
        client = gmail.GmailClient(tokens['refresh_token'])
        email = client.profile()['emailAddress'].lower()
    except (gmail.GmailError, gmail.GmailAuthError, KeyError) as exc:
        messages.error(request, f'Could not connect Gmail: {exc}')
        return redirect('expenses_settings')

    account, created = GmailAccount.objects.get_or_create(group=group, email=email, defaults={'user': request.user})
    if not created and account.user_id != request.user.pk and not request.user.is_primary:
        messages.error(request, f'{email} is already connected by another household member.')
        return redirect('expenses_settings')
    account.refresh_token = tokens['refresh_token']
    account.is_active = True
    account.last_error = ''
    account.save()

    result = sync_account(account, time_budget=INLINE_SYNC_SECONDS)
    tail = '' if result.complete else ' The rest of your history will import in the background.'
    messages.success(request, f'Connected {email}. Imported {result.transactions} transaction'
                              f'{"s" if result.transactions != 1 else ""} and {result.statements} statement'
                              f'{"s" if result.statements != 1 else ""}.{tail}')
    return redirect('expenses_home')


@_require_expenses
@require_POST
def gmail_sync(request, pk):
    account = get_object_or_404(GmailAccount, pk=pk, group=_group(request))
    if account.needs_reconnect:
        messages.error(request, f'{account.email} needs to be reconnected first.')
        return safe_redirect(request, 'expenses_settings')
    result = sync_account(account, time_budget=INLINE_SYNC_SECONDS)
    if result.error:
        messages.error(request, f'Sync failed for {account.email}: {result.error}')
    else:
        tail = '' if result.complete else ' More will import in the background.'
        messages.success(request, f'Synced {account.email}: {result.transactions} new transaction'
                                  f'{"s" if result.transactions != 1 else ""}.{tail}')
    return safe_redirect(request, 'expenses_settings')


@_require_expenses
@require_POST
def gmail_disconnect(request, pk):
    account = get_object_or_404(GmailAccount, pk=pk, group=_group(request))
    if account.user_id != request.user.pk and not request.user.is_primary:
        return HttpResponseForbidden('Only the person who connected this mailbox can disconnect it.')
    gmail.revoke(account.refresh_token)
    email = account.email
    account.delete()
    messages.success(request, f'Disconnected {email}. Imported transactions were kept.')
    return redirect('expenses_settings')


@_require_expenses
@require_POST
def category_save(request, pk=None):
    group = _group(request)
    cats = ExpenseCategory.objects.filter(group=group)
    if _hides_investments(request):
        cats = cats.exclude(name=INVESTMENT_CATEGORY)
    instance = get_object_or_404(cats, pk=pk) if pk else ExpenseCategory(group=group)
    form = CategoryForm(request.POST, instance=instance, group=group)
    if form.is_valid():
        if _hides_investments(request) and form.cleaned_data.get('name', '').strip().lower() == INVESTMENT_CATEGORY.lower():
            return HttpResponseForbidden('You cannot create or modify the Investments category.')
        form.save()
        messages.success(request, f'Saved category {form.instance.name}.')
    else:
        messages.error(request, 'Could not save category — ' + _form_errors(form))
    return redirect(reverse('expenses_settings') + '#categories')


@_require_expenses
@require_POST
def category_delete(request, pk):
    cats = ExpenseCategory.objects.filter(group=_group(request))
    if _hides_investments(request):
        cats = cats.exclude(name=INVESTMENT_CATEGORY)
    category = get_object_or_404(cats, pk=pk)
    category.expenses.update(category=None, category_source='NONE')
    name = category.name
    category.delete()
    messages.success(request, f'Deleted {name}. Its transactions are now uncategorised.')
    return redirect(reverse('expenses_settings') + '#categories')


def _unlock_cache_keys(statement_pk, user_pk):
    user_prefix = f"stmt_unlock_{statement_pk}_u_{user_pk}"
    stmt_prefix = f"stmt_unlock_{statement_pk}"
    return (
        f"{user_prefix}_attempts", f"{user_prefix}_lockout",
        f"{stmt_prefix}_attempts", f"{stmt_prefix}_lockout",
    )


def _unlock_lockout_remaining(statement_pk, user_pk):
    from django.core.cache import cache

    _, user_lock_key, _, stmt_lock_key = _unlock_cache_keys(statement_pk, user_pk)
    lockout_until = max(cache.get(user_lock_key, 0), cache.get(stmt_lock_key, 0))
    if lockout_until and time.time() < lockout_until:
        return int(lockout_until - time.time())
    return 0


def _record_unlock_failure(statement_pk, user_pk):
    """Increment failure counters for a statement unlock attempt. Returns True if newly locked."""
    from django.core.cache import cache

    user_attempt_key, user_lock_key, stmt_attempt_key, stmt_lock_key = _unlock_cache_keys(statement_pk, user_pk)
    u_attempts = cache.get(user_attempt_key, 0) + 1
    s_attempts = cache.get(stmt_attempt_key, 0) + 1
    cache.set(user_attempt_key, u_attempts, timeout=_STATEMENT_LOCKOUT_SECONDS)
    cache.set(stmt_attempt_key, s_attempts, timeout=_STATEMENT_LOCKOUT_SECONDS)
    if u_attempts >= _MAX_STATEMENT_UNLOCK_ATTEMPTS or s_attempts >= _MAX_STATEMENT_GROUP_UNLOCK_ATTEMPTS:
        lock_until = time.time() + _STATEMENT_LOCKOUT_SECONDS
        if u_attempts >= _MAX_STATEMENT_UNLOCK_ATTEMPTS:
            cache.set(user_lock_key, lock_until, timeout=_STATEMENT_LOCKOUT_SECONDS)
            cache.delete(user_attempt_key)
        if s_attempts >= _MAX_STATEMENT_GROUP_UNLOCK_ATTEMPTS:
            cache.set(stmt_lock_key, lock_until, timeout=_STATEMENT_LOCKOUT_SECONDS)
            cache.delete(stmt_attempt_key)
        return True
    return False


def _clear_unlock_lockout(statement_pk, user_pk):
    from django.core.cache import cache

    cache.delete_many(list(_unlock_cache_keys(statement_pk, user_pk)))


@_require_expenses
@require_POST
def source_save(request, pk=None):
    group = _group(request)
    instance = get_object_or_404(PaymentSource, pk=pk, group=group) if pk else PaymentSource(group=group, is_auto=False)
    form = PaymentSourceForm(request.POST, instance=instance, group=group)
    if form.is_valid():
        saved = form.save()
        unlocked = 0
        locked_out_remaining = 0
        newly_locked = False
        if form.cleaned_data.get('statement_password') and saved.kind == 'CREDIT_CARD':
            family_ids = card_family_ids(saved)
            candidate_ids = list(
                CardStatement.objects.filter(
                    group=group, status='NEEDS_PASSWORD', pdf_blob__isnull=False,
                    payment_source_id__in=family_ids,
                )
                .values_list('pk', flat=True)
            )
            if candidate_ids:
                lockouts = [_unlock_lockout_remaining(sid, request.user.pk) for sid in candidate_ids]
                if any(lockouts):
                    locked_out_remaining = max(lockouts)
                else:
                    unlocked = retry_locked_statements(group, card=saved)
                    still_locked = set(
                        CardStatement.objects.filter(pk__in=candidate_ids, status='NEEDS_PASSWORD')
                        .values_list('pk', flat=True)
                    )
                    for sid in candidate_ids:
                        if sid in still_locked:
                            if _record_unlock_failure(sid, request.user.pk):
                                newly_locked = True
                        else:
                            _clear_unlock_lockout(sid, request.user.pk)
                    if unlocked:
                        reconcile_refunds(group)
                        ai_categorise_pending(group)
        if locked_out_remaining:
            messages.error(
                request,
                f'Saved {saved.display_name}, but PDF unlock is temporarily locked. '
                f'Try again in {locked_out_remaining // 60}m {locked_out_remaining % 60}s.',
            )
        elif newly_locked and not unlocked:
            messages.error(
                request,
                f'Saved {saved.display_name}, but too many failed PDF password attempts occurred. '
                f'Locked for {_STATEMENT_LOCKOUT_SECONDS // 60} minutes.',
            )
        elif unlocked:
            messages.success(
                request,
                f'Saved {saved.display_name} and unlocked {unlocked} pending statement{"s" if unlocked != 1 else ""}.',
            )
        else:
            messages.success(request, f'Saved {saved.display_name}.')
    else:
        messages.error(request, 'Could not save — ' + _form_errors(form))
    return redirect(reverse('expenses_settings') + '#cards')


@_require_expenses
@require_POST
def source_delete(request, pk):
    group = _group(request)
    source = get_object_or_404(PaymentSource, pk=pk, group=group)
    has_expenses = Expense.objects.filter(group=group, payment_source=source, is_deleted=False).exists()
    has_statements = CardStatement.objects.filter(group=group, payment_source=source).exists()
    if has_expenses or has_statements:
        messages.error(
            request,
            f'Cannot delete {source.display_name} while transactions or statements are linked. Merge it into another card/account instead.',
        )
        return redirect(reverse('expenses_settings') + '#cards')
    name = source.display_name
    source.delete()
    messages.success(request, f'Removed unused source {name}.')
    return redirect(reverse('expenses_settings') + '#cards')


@_require_expenses
@require_POST
def source_merge(request, pk):
    group = _group(request)
    source = get_object_or_404(PaymentSource, pk=pk, group=group)
    target_raw = (request.POST.get('target_id') or '').strip()
    if not target_raw.isdigit() or int(target_raw) == source.pk:
        messages.error(request, 'Choose a different card or account to merge into.')
        return redirect(reverse('expenses_settings') + '#cards')
    target = get_object_or_404(PaymentSource, pk=int(target_raw), group=group)
    with transaction.atomic():
        moved_exp = Expense.objects.filter(group=group, payment_source=source).update(payment_source=target)
        moved_st = CardStatement.objects.filter(group=group, payment_source=source).update(payment_source=target)
        ManualSubscription.objects.filter(group=group, payment_source=source).update(payment_source=target)
        if source.statement_password_enc and not target.statement_password_enc:
            target.statement_password_enc = source.statement_password_enc
            target.save(update_fields=['statement_password_enc'])
        src_name = source.display_name
        source.delete()
    messages.success(
        request,
        f'Merged {src_name} into {target.display_name} ({moved_exp} transaction{"s" if moved_exp != 1 else ""}, {moved_st} statement{"s" if moved_st != 1 else ""}).',
    )
    return redirect(reverse('expenses_settings') + '#cards')


@_require_expenses
@require_POST
def rule_edit(request, pk):
    group = _group(request)
    hide_inv = _hides_investments(request)
    rules = MerchantRule.objects.filter(group=group)
    cats = ExpenseCategory.objects.filter(group=group)
    if hide_inv:
        rules = rules.exclude(category__name=INVESTMENT_CATEGORY)
        cats = cats.exclude(name=INVESTMENT_CATEGORY)
    rule = get_object_or_404(rules, pk=pk)
    cat_raw = (request.POST.get('category') or '').strip()
    if not cat_raw.isdigit():
        messages.error(request, 'Choose a valid category for this rule.')
        return redirect(reverse('expenses_settings') + '#rules')
    new_cat = get_object_or_404(cats, pk=int(cat_raw))
    rule.category = new_cat
    rule.source = 'USER'
    rule.created_by = request.user
    rule.save(update_fields=['category', 'source', 'created_by'])
    re_filed = 0
    if request.POST.get('apply_past') in ('1', 'true', 'on', 'yes'):
        past_qs = (
            Expense.objects.filter(group=group, merchant_key=rule.merchant_key, is_deleted=False)
            .exclude(category_source__in=('USER', 'MATCH'))
        )
        if hide_inv or new_cat.name != INVESTMENT_CATEGORY:
            past_qs = past_qs.exclude(category__name=INVESTMENT_CATEGORY)
        re_filed = past_qs.update(category=new_cat, category_source='RULE', category_confidence=1.0, updated_at=timezone.now())
    msg = f'Updated rule {rule.merchant_label or rule.merchant_key} → {new_cat.name}.'
    if re_filed:
        msg += f' Re-filed {re_filed} past transaction{"s" if re_filed != 1 else ""}.'
    messages.success(request, msg)
    return redirect(reverse('expenses_settings') + '#rules')


@_require_expenses
@require_POST
def rule_delete(request, pk):
    rules = MerchantRule.objects.filter(group=_group(request))
    if _hides_investments(request):
        rules = rules.exclude(category__name=INVESTMENT_CATEGORY)
    rule = get_object_or_404(rules, pk=pk)
    rule.delete()
    messages.success(request, f'Forgot the rule for {rule.merchant_label or rule.merchant_key}.')
    return redirect(reverse('expenses_settings') + '#rules')


# ---------------------------------------------------------------------------
# Statements
# ---------------------------------------------------------------------------

@_require_expenses
def statements_list(request):
    group = _group(request)
    all_statements = list(CardStatement.objects.filter(group=group).select_related('payment_source'))
    duplicate_count = sum(1 for st in all_statements if st.status == 'DUPLICATE')
    return render(request, 'expenses/statements.html', {
        'statements': all_statements,
        'duplicate_count': duplicate_count,
        'active_statements_count': len(all_statements) - duplicate_count,
        'cards': PaymentSource.objects.filter(group=group, kind='CREDIT_CARD'),
        'upload_form': StatementUploadForm(group=group),
        'today': timezone.localdate(),
    })


@_require_expenses
def statement_detail(request, pk):
    group = _group(request)
    statement = get_object_or_404(CardStatement.objects.select_related('payment_source', 'duplicate_of'), pk=pk, group=group)
    lines_qs = statement.lines.select_related(
        'matched_expense', 'matched_expense__category',
        'suggested_expense', 'suggested_expense__category',
    )
    if _hides_investments(request):
        lines_qs = lines_qs.exclude(
            Q(matched_expense__category__name=INVESTMENT_CATEGORY)
            | Q(suggested_expense__category__name=INVESTMENT_CATEGORY)
        )
    lines = list(lines_qs)
    debits = [l for l in lines if not l.is_credit]
    payments = [l for l in lines if l.is_credit and l.match_method == 'SKIP']
    refunds = [l for l in lines if l.is_credit and l.match_method != 'SKIP']
    total_debits = sum((l.amount for l in debits), Decimal('0.00'))
    total_payments = sum((l.amount for l in payments), Decimal('0.00'))
    total_refunds = sum((l.amount for l in refunds), Decimal('0.00'))
    net_new_spends = total_debits - total_refunds
    math = {
        'total_debits': total_debits,
        'debit_count': len(debits),
        'total_payments': total_payments,
        'payment_count': len(payments),
        'total_refunds': total_refunds,
        'refund_count': len(refunds),
        'net_new_spends': net_new_spends,
    }
    return render(request, 'expenses/statement_detail.html', {
        'statement': statement,
        'lines': lines,
        'math': math,
        'today': timezone.localdate(),
    })


@_require_expenses
@require_POST
def statement_upload(request):
    group = _group(request)
    form = StatementUploadForm(request.POST, request.FILES, group=group)
    if not form.is_valid():
        messages.error(request, 'Could not upload statement — ' + _form_errors(form))
        return redirect('expenses_statements')
    card = form.cleaned_data['payment_source']
    password = form.cleaned_data.get('password', '')
    statement = CardStatement.objects.create(group=group, payment_source=card)
    read_pdf(statement, form.cleaned_data['pdf'].read(), password)
    if password and form.cleaned_data.get('save_password') and statement.status == 'PARSED':
        card.statement_password = password
        card.save(update_fields=['statement_password_enc'])
    if statement.status == 'PARSED' and statement.added_count:
        reconcile_refunds(group)
        ai_categorise_pending(group)
    _statement_message(request, statement)
    target_pk = statement.duplicate_of_id if (statement.status == 'DUPLICATE' and statement.duplicate_of_id) else statement.pk
    return redirect('expenses_statement_detail', pk=target_pk)


@_require_expenses
@require_POST
def statement_unlock(request, pk):
    statement = get_object_or_404(CardStatement, pk=pk, group=_group(request), status='NEEDS_PASSWORD')
    remaining = _unlock_lockout_remaining(statement.pk, request.user.pk)
    if remaining:
        messages.error(request, f'Too many failed PDF password attempts. Try again in {remaining // 60}m {remaining % 60}s.')
        return redirect('expenses_statement_detail', pk=statement.pk)

    if not statement.pdf_blob:
        messages.error(request, 'This statement no longer has an encrypted PDF stored. Upload the PDF again to unlock.')
        return redirect('expenses_statement_detail', pk=statement.pk)

    password = request.POST.get('password', '')
    read_pdf(statement, crypto.decrypt_bytes(statement.pdf_blob), password)
    if statement.status == 'NEEDS_PASSWORD':
        if _record_unlock_failure(statement.pk, request.user.pk):
            messages.error(request, f'Too many failed PDF password attempts. Locked for {_STATEMENT_LOCKOUT_SECONDS // 60} minutes.')
            return redirect('expenses_statement_detail', pk=statement.pk)
    else:
        _clear_unlock_lockout(statement.pk, request.user.pk)
        if request.POST.get('save_password') and password and statement.payment_source_id and statement.status == 'PARSED':
            statement.payment_source.statement_password = password
            statement.payment_source.save(update_fields=['statement_password_enc'])
        if statement.status == 'PARSED' and statement.added_count:
            reconcile_refunds(statement.group)
            ai_categorise_pending(statement.group)
    _statement_message(request, statement)
    target_pk = statement.duplicate_of_id if (statement.status == 'DUPLICATE' and statement.duplicate_of_id) else statement.pk
    return redirect('expenses_statement_detail', pk=target_pk)


def _statement_message(request, statement):
    if statement.status == 'NEEDS_PASSWORD':
        messages.error(request, 'That password did not open the PDF.')
    elif statement.status == 'FAILED':
        messages.error(request, 'Could not read transactions from this PDF. Totals were saved if found.')
    elif statement.status == 'DUPLICATE':
        orig_date = f" from {statement.duplicate_of.statement_date}" if statement.duplicate_of and statement.duplicate_of.statement_date else ""
        messages.info(request, f'This statement was already imported{orig_date}. Showing existing record.')
    else:
        msg = (
            f'Read {statement.line_count} lines: {statement.matched_count} matched email alerts, '
            f'{statement.added_count} were missing and have been added.'
        )
        if statement.review_count:
            msg += f' {statement.review_count} lines need your confirmation.'
        messages.success(request, msg)


@_require_expenses
@require_POST
def statement_paid(request, pk):
    statement = get_object_or_404(CardStatement, pk=pk, group=_group(request))
    target = statement.duplicate_of if (statement.status == 'DUPLICATE' and statement.duplicate_of) else statement
    target.is_paid = not target.is_paid
    target.paid_at = timezone.localdate() if target.is_paid else None
    target.save(update_fields=['is_paid', 'paid_at'])
    if target.pk != statement.pk:
        statement.is_paid = target.is_paid
        statement.paid_at = target.paid_at
        statement.save(update_fields=['is_paid', 'paid_at'])
    messages.success(request, 'Marked as paid.' if target.is_paid else 'Marked as unpaid.')
    return safe_redirect(request, 'expenses_statements')


@_require_expenses
@require_POST
def statement_reconcile(request, pk):
    statement = get_object_or_404(CardStatement, pk=pk, group=_group(request))
    target = statement.duplicate_of if (statement.status == 'DUPLICATE' and statement.duplicate_of) else statement
    if target.status == 'FAILED' and target.pdf_blob:
        data = crypto.decrypt_bytes(target.pdf_blob)
        if data:
            read_pdf(target, data)
            if target.status == 'PARSED' and target.added_count:
                reconcile_refunds(target.group)
                ai_categorise_pending(target.group)
            _statement_message(request, target)
            return redirect('expenses_statement_detail', pk=target.pk)
    if target.status != 'PARSED':
        messages.error(request, 'Only parsed statements can be reconciled.')
        return redirect('expenses_statement_detail', pk=target.pk)
    matched, added = reconcile(target)
    if added:
        reconcile_refunds(target.group)
        ai_categorise_pending(target.group)
    msg = f'Re-checked: {matched} matched, {added} newly added.'
    if target.review_count:
        msg += f' {target.review_count} lines need your confirmation.'
    messages.success(request, msg)
    return redirect('expenses_statement_detail', pk=target.pk)


@_require_expenses
@require_POST
def statement_delete(request, pk):
    """Dismiss a failed, locked, duplicate, or totals-only statement (preserves reconciled parsed bills)."""
    group = _group(request)
    statement = get_object_or_404(CardStatement, pk=pk, group=group)
    if statement.status == 'PARSED' and statement.lines.exists():
        messages.error(request, 'Parsed statements with reconciled lines cannot be deleted here.')
        return redirect('expenses_statement_detail', pk=statement.pk)
    label = str(statement)
    statement.delete()
    messages.success(request, f'Dismissed statement record ({label}).')
    return redirect('expenses_statements')


@_require_expenses
@require_POST
def statement_line_resolve(request, pk):
    group = _group(request)
    line = get_object_or_404(
        StatementLine.objects.select_related('statement', 'matched_expense__category', 'suggested_expense__category'),
        pk=pk, statement__group=group,
    )
    if _hides_investments(request):
        for exp in (line.matched_expense, line.suggested_expense):
            if exp and exp.category and exp.category.name == INVESTMENT_CATEGORY:
                raise Http404
    action = request.POST.get('action', '').strip().lower()
    if action not in ('link', 'add'):
        messages.error(request, 'Invalid action.')
        return redirect('expenses_statement_detail', pk=line.statement_id)

    ok = resolve_line(line, action)
    if ok:
        if action == 'link':
            messages.success(request, f'Linked "{line.description}" to existing expense.')
        else:
            messages.success(request, f'Added "{line.description}" as a new expense.')
    else:
        messages.error(request, 'Could not resolve line: target expense may have been deleted or matched elsewhere.')
    return redirect('expenses_statement_detail', pk=line.statement_id)
