import hmac
import inspect
import json
import time
import datetime
from decimal import Decimal
import logging
from collections import OrderedDict
from functools import wraps
from urllib.parse import quote

from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from django.shortcuts import render, get_object_or_404, redirect
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.http import Http404, HttpResponseForbidden, JsonResponse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from tracker.models import WebAuthnCredential

from pftracker.utils import (
    ZERO as _ZERO, feature_enabled, get_household_config, safe_redirect, pnl_pct as _pnl_pct,
    fy_start_year, fy_label,
)

from .models import (
    ZerodhaAccount, StockHolding, MutualFundHolding,
    EPFEntry, PFEntry, NPSEntry, FixedDeposit,
    CashPosition, BondHolding, CryptoHolding,
    CommodityHolding, USStockHolding,
    MonthlySnapshot, FinancialGoal,
    PortfolioInsight,
    InsightGenerationSettings, RealEstateHolding,
)
from .forms import (
    EPFEntryForm, PFEntryForm, PFFinancialYearForm, NPSEntryForm, FixedDepositForm,
    CashPositionForm, BondHoldingForm, CryptoHoldingForm,
    CommodityHoldingForm, FinancialGoalForm, USStockHoldingForm,
    RealEstateHoldingForm, RealEstateValuationForm,
)
from tracker.services import parse_fy_param
from .services import (
    get_portfolio_summary,
    get_pf_summary,
    get_pf_fy_breakdown,
    _parse_inr,
    get_commodity_summary,
    sync_zerodha_from_sheets,
    refresh_commodity_prices,
    refresh_us_stock_prices,
    fetch_and_fill_us_stock_prices,
    summarize_us_stocks,
    get_growth_data,
    take_monthly_snapshot,
)
from .ai import build_prompt_data, call_gemini

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_PORTFOLIO_UNLOCK_TTL = 1800  # 30 minutes


def is_vault_session_valid(session, group, ttl=_PORTFOLIO_UNLOCK_TTL) -> bool:
    """Validate unlocked-session TTL and bind real unlocks to the group's current password."""
    unlocked_at = session.get('portfolio_unlocked_at')
    if not unlocked_at or (time.time() - unlocked_at) > ttl:
        session.pop('portfolio_unlocked_at', None)
        session.pop('portfolio_pwd_sig', None)
        return False
    if 'portfolio_pwd_sig' in session and group is not None and group.portfolio_password:
        expected_sig = group.get_portfolio_session_hash()
        if not hmac.compare_digest(str(session.get('portfolio_pwd_sig') or ''), expected_sig):
            session.pop('portfolio_unlocked_at', None)
            session.pop('portfolio_pwd_sig', None)
            return False
    return True


def _vault_gate(permission_attr, feature_name):
    """Role check + household feature toggle + unlocked-session TTL shared by portfolio and jewellery."""
    def decorator(view_func):
        @wraps(view_func)
        def _wrapped(request, *args, **kwargs):
            if not getattr(request.user, permission_attr, False):
                return HttpResponseForbidden('You do not have permission to view this page.')
            if request.user.group is None or not feature_enabled(request.user, feature_name):
                raise Http404
            if not is_vault_session_valid(request.session, request.user.group):
                return redirect('/portfolio/unlock/?next=' + quote(request.get_full_path()))
            request.portfolio_expires_at = int(request.session['portfolio_unlocked_at'] + _PORTFOLIO_UNLOCK_TTL)
            return view_func(request, *args, **kwargs)
        return _wrapped
    return decorator


_require_portfolio = _vault_gate('can_view_portfolio', 'portfolio')
_require_jewellery = _vault_gate('can_view_jewellery', 'jewellery')


_UNLOCK_ATTEMPT_KEY = '_portfolio_unlock_attempts'
_UNLOCK_LOCKOUT_KEY = '_portfolio_unlock_lockout'
_MAX_UNLOCK_ATTEMPTS = 5
_MAX_GROUP_UNLOCK_ATTEMPTS = 10
_LOCKOUT_SECONDS = 300


@login_required
def portfolio_unlock(request):
    from django.core.cache import cache
    if not (
        getattr(request.user, 'can_view_portfolio', False)
        or getattr(request.user, 'can_view_jewellery', False)
        or getattr(request.user, 'can_view_expenses', False)
    ):
        return HttpResponseForbidden('You do not have permission to unlock the vault.')

    raw_next = request.POST.get('next') or request.GET.get('next', '/portfolio/')
    if (
        raw_next
        and raw_next.startswith('/')
        and not raw_next.startswith('//')
        and not any(c in raw_next for c in ('\r', '\n', '\x00', '\\'))
        and url_has_allowed_host_and_scheme(
            raw_next, allowed_hosts={request.get_host()}, require_https=request.is_secure()
        )
    ):
        next_url = raw_next
    else:
        next_url = '/portfolio/'

    group = request.user.group
    gid = group.pk if group else request.user.pk
    user_cache_prefix = f"vault_unlock_{gid}_u_{request.user.pk}"
    user_attempt_key = f"{user_cache_prefix}_attempts"
    user_lockout_key = f"{user_cache_prefix}_lockout"
    group_cache_prefix = f"vault_unlock_{gid}"
    group_attempt_key = f"{group_cache_prefix}_attempts"
    group_lockout_key = f"{group_cache_prefix}_lockout"

    lockout_until = max(
        request.session.get(_UNLOCK_LOCKOUT_KEY, 0),
        cache.get(user_lockout_key, 0),
        cache.get(group_lockout_key, 0),
    )
    if lockout_until and time.time() < lockout_until:
        remaining = int(lockout_until - time.time())
        messages.error(request, f'Too many failed attempts. Try again in {remaining // 60}m {remaining % 60}s.')
        return render(request, 'portfolio/unlock.html', {
            'next': next_url, 'has_password': True,
            'has_webauthn': WebAuthnCredential.objects.filter(user=request.user).exists(),
        })

    has_password = bool(group and group.portfolio_password)
    if request.method == 'POST' and has_password:
        password = request.POST.get('password', '')
        if group.check_portfolio_password(password):
            request.session.pop(_UNLOCK_ATTEMPT_KEY, None)
            request.session.pop(_UNLOCK_LOCKOUT_KEY, None)
            cache.delete_many([
                user_attempt_key, user_lockout_key,
                group_attempt_key, group_lockout_key,
            ])
            request.session['portfolio_unlocked_at'] = time.time()
            request.session['portfolio_pwd_sig'] = group.get_portfolio_session_hash()

            # If they don't have Face ID and can register, ask them to register instead of redirecting immediately.
            has_webauthn = WebAuthnCredential.objects.filter(user=request.user).exists()
            can_register = getattr(request.user, 'can_view_jewellery', False)
            if can_register and not has_webauthn:
                return render(request, 'portfolio/unlock.html', {
                    'next': next_url,
                    'has_password': has_password,
                    'has_webauthn': False,
                    'can_register_webauthn': True,
                    'just_unlocked': True,
                })

            return redirect(next_url)

        user_attempts = max(request.session.get(_UNLOCK_ATTEMPT_KEY, 0), cache.get(user_attempt_key, 0)) + 1
        group_attempts = cache.get(group_attempt_key, 0) + 1
        request.session[_UNLOCK_ATTEMPT_KEY] = user_attempts
        cache.set(user_attempt_key, user_attempts, timeout=_LOCKOUT_SECONDS)
        cache.set(group_attempt_key, group_attempts, timeout=_LOCKOUT_SECONDS)

        if user_attempts >= _MAX_UNLOCK_ATTEMPTS or group_attempts >= _MAX_GROUP_UNLOCK_ATTEMPTS:
            lock_until = time.time() + _LOCKOUT_SECONDS
            request.session[_UNLOCK_LOCKOUT_KEY] = lock_until
            request.session[_UNLOCK_ATTEMPT_KEY] = 0
            if user_attempts >= _MAX_UNLOCK_ATTEMPTS:
                cache.set(user_lockout_key, lock_until, timeout=_LOCKOUT_SECONDS)
                cache.delete(user_attempt_key)
            if group_attempts >= _MAX_GROUP_UNLOCK_ATTEMPTS:
                cache.set(group_lockout_key, lock_until, timeout=_LOCKOUT_SECONDS)
                cache.delete(group_attempt_key)
            messages.error(request, f'Too many failed attempts. Locked for {_LOCKOUT_SECONDS // 60} minutes.')
        else:
            messages.error(request, 'Incorrect portfolio password.')
    has_webauthn = WebAuthnCredential.objects.filter(user=request.user).exists()
    can_register = getattr(request.user, 'can_view_jewellery', False)
    # Show registration prompt if the user just unlocked (session was just set)
    just_unlocked = is_vault_session_valid(request.session, group)
    return render(request, 'portfolio/unlock.html', {
        'next': next_url,
        'has_password': has_password,
        'has_webauthn': has_webauthn,
        'can_register_webauthn': can_register and not has_webauthn,
        'just_unlocked': just_unlocked,
    })


def _user_group(request):
    return request.user.group


def _safe_redirect(request, fallback='portfolio_tracker'):
    return safe_redirect(request, fallback)


def _auto_snapshot(group):
    """
    Silently create a snapshot for the previous month if one doesn't exist.
    Only triggers when at least one older snapshot already exists, so the
    very first month of tracking doesn't produce a phantom prior-month entry.
    """
    today = datetime.date.today()
    if today.day <= 1:
        return
    prev_month = (today.replace(day=1) - datetime.timedelta(days=1)).replace(day=1)
    if MonthlySnapshot.objects.filter(group=group, month=prev_month).exists():
        return
    if not MonthlySnapshot.objects.filter(group=group, month__lt=prev_month).exists():
        return
    try:
        take_monthly_snapshot(month=prev_month, group=group)
        logger.info("Auto-created snapshot for %s (group %s)", prev_month.strftime('%b %Y'), group)
    except Exception as e:
        logger.warning("Auto-snapshot failed: %s", e)


def _holding_totals(items, purchase_attr='purchase_value',
                    current_attr='current_value'):
    purchased = sum(getattr(h, purchase_attr) for h in items)
    current = sum(getattr(h, current_attr) for h in items)
    pnl = current - purchased
    return purchased, current, pnl


# ---------------------------------------------------------------------------
# Generic CRUD factory
# ---------------------------------------------------------------------------

def _make_crud_views(model_class, form_class, label, feature_name=None):
    """
    Generate add / edit / delete views for a model + form pair.
    Returns (add_view, edit_view, delete_view) tuple.
    """

    _form_accepts_group = 'group' in inspect.signature(form_class.__init__).parameters

    def _build_form(request, *args, **kwargs):
        if _form_accepts_group:
            kwargs['group'] = _user_group(request)
        return form_class(*args, **kwargs)

    @login_required
    @_require_portfolio
    @require_POST
    def add_view(request):
        if feature_name and not feature_enabled(request.user, feature_name):
            raise Http404
        form = _build_form(request, request.POST)
        if form.is_valid():
            obj = form.save(commit=False)
            if hasattr(obj, 'group'):
                obj.group = _user_group(request)
            obj.save()
            messages.success(request, f'{label} added.')
        else:
            logger.warning("Invalid %s form: %s", label, form.errors.as_text())
            messages.error(request, f'Invalid {label.lower()} entry.')
        return _safe_redirect(request)

    @login_required
    @_require_portfolio
    @require_POST
    def edit_view(request, pk):
        if feature_name and not feature_enabled(request.user, feature_name):
            raise Http404
        lookup = {'pk': pk}
        if hasattr(model_class, 'group'):
            lookup['group'] = _user_group(request)
        obj = get_object_or_404(model_class, **lookup)
        form = _build_form(request, request.POST, instance=obj)
        if form.is_valid():
            form.save()
            messages.success(request, f'{label} updated.')
        else:
            logger.warning("Invalid %s edit form (pk=%s): %s", label, pk, form.errors.as_text())
            messages.error(request, f'Invalid {label.lower()} entry.')
        return _safe_redirect(request)

    @login_required
    @_require_portfolio
    @require_POST
    def delete_view(request, pk):
        if feature_name and not feature_enabled(request.user, feature_name):
            raise Http404
        lookup = {'pk': pk}
        if hasattr(model_class, 'group'):
            lookup['group'] = _user_group(request)
        get_object_or_404(model_class, **lookup).delete()
        messages.success(request, f'{label} deleted.')
        return _safe_redirect(request)

    add_view.__name__ = f'add_{model_class.__name__.lower()}'
    edit_view.__name__ = f'edit_{model_class.__name__.lower()}'
    delete_view.__name__ = f'delete_{model_class.__name__.lower()}'

    return add_view, edit_view, delete_view


add_epf_entry, edit_epf_entry, delete_epf_entry = _make_crud_views(
    EPFEntry, EPFEntryForm, 'EPF entry')

add_pf_entry, edit_pf_entry, delete_pf_entry = _make_crud_views(
    PFEntry, PFEntryForm, 'PF entry')

add_nps_entry, edit_nps_entry, delete_nps_entry = _make_crud_views(
    NPSEntry, NPSEntryForm, 'NPS entry')

add_fd, edit_fd, delete_fd = _make_crud_views(
    FixedDeposit, FixedDepositForm, 'Fixed deposit')

add_cash, edit_cash, delete_cash = _make_crud_views(
    CashPosition, CashPositionForm, 'Cash position')

add_bond, edit_bond, delete_bond = _make_crud_views(
    BondHolding, BondHoldingForm, 'Bond holding')

add_crypto, edit_crypto, delete_crypto = _make_crud_views(
    CryptoHolding, CryptoHoldingForm, 'Crypto holding')

add_commodity, edit_commodity, delete_commodity = _make_crud_views(
    CommodityHolding, CommodityHoldingForm, 'Commodity holding')

add_goal, edit_goal, delete_goal = _make_crud_views(
    FinancialGoal, FinancialGoalForm, 'Financial goal')

add_real_estate, edit_real_estate, delete_real_estate = _make_crud_views(
    RealEstateHolding, RealEstateHoldingForm, 'Real estate property',
    feature_name='real_estate')


@login_required
@_require_portfolio
@require_POST
def update_real_estate_valuation(request, pk):
    if not feature_enabled(request.user, 'real_estate'):
        raise Http404
    group = _user_group(request)
    holding = get_object_or_404(RealEstateHolding, pk=pk, group=group)
    form = RealEstateValuationForm(request.POST, instance=holding)
    if form.is_valid():
        form.save()
        messages.success(request, f"Valuation for '{holding.name}' updated successfully.")
    else:
        logger.warning("Invalid real estate valuation form (pk=%s): %s", pk, form.errors.as_text())
        messages.error(request, "Failed to update valuation. Please check entered values.")
    return _safe_redirect(request)


@login_required
@_require_portfolio
def get_real_estate_llm_prompt_json(request, pk):
    if not feature_enabled(request.user, 'real_estate'):
        raise Http404
    group = _user_group(request)
    holding = get_object_or_404(RealEstateHolding, pk=pk, group=group)
    return JsonResponse({
        'status': 'success',
        'name': holding.name,
        'prompt': holding.get_llm_research_prompt(),
        'location_summary': holding.location_summary_for_llm,
    })


@login_required
@_require_portfolio
@require_POST
def add_us_stock(request):
    form = USStockHoldingForm(request.POST)
    if form.is_valid():
        obj = form.save(commit=False)
        obj.group = _user_group(request)
        fetch_and_fill_us_stock_prices(obj)
        obj.save()
        messages.success(request, f'{obj.symbol} RSU holding added — {obj.quantity} shares.')
    else:
        logger.warning("Invalid US stock form: %s", form.errors.as_text())
        messages.error(request, 'Invalid US stock entry.')
    return _safe_redirect(request)


@login_required
@_require_portfolio
@require_POST
def edit_us_stock(request, pk):
    obj = get_object_or_404(USStockHolding, pk=pk, group=_user_group(request))
    form = USStockHoldingForm(request.POST, instance=obj)
    if form.is_valid():
        form.save()
        messages.success(request, 'US stock holding updated.')
    else:
        logger.warning("Invalid US stock edit form (pk=%s): %s", pk, form.errors.as_text())
        messages.error(request, 'Invalid US stock entry.')
    return _safe_redirect(request)


@login_required
@_require_portfolio
@require_POST
def delete_us_stock(request, pk):
    get_object_or_404(USStockHolding, pk=pk, group=_user_group(request)).delete()
    messages.success(request, 'US stock holding deleted.')
    return _safe_redirect(request)


# ---------------------------------------------------------------------------
# Page views
# ---------------------------------------------------------------------------

def _insight_cooldown_days(group=None) -> int:
    """Resolve per-household AI insight cooldown days with global fallback."""
    if group is not None:
        try:
            days = get_household_config(group).ai_cooldown_days
            return max(0, min(int(days), 366))
        except (ObjectDoesNotExist, TypeError, ValueError) as exc:
            logger.debug("Falling back to global AI cooldown for group %s: %s", getattr(group, 'pk', None), exc)
    days = InsightGenerationSettings.get_solo().cooldown_days
    return max(0, min(int(days), 366))


def _insight_cooldown_timedelta(group=None):
    """Per-household cooldown; falls back to global InsightGenerationSettings; DEBUG disables."""
    if settings.DEBUG:
        return datetime.timedelta(0)
    return datetime.timedelta(days=_insight_cooldown_days(group))


def _insight_cooldown_hint(group=None):
    if settings.DEBUG:
        return None
    return _insight_cooldown_days(group)


def _insight_can_generate(group):
    """Check if enough time has passed since the last AI insight generation."""
    from django.utils import timezone as _tz
    qs = PortfolioInsight.objects.filter(group=group).defer('prompt_data').order_by('-generated_at')
    latest = qs.first()
    if not latest:
        return latest, True
    cooldown = _insight_cooldown_timedelta(group)
    can = (_tz.now() - latest.generated_at) >= cooldown
    return latest, can


def _pf_member_names(group, existing_pf_names=None):
    """Return suggested family member names for PF entries (from existing entries + household users)."""
    from tracker.models import User as TrackerUser
    names = {'Atul', 'Kanika'}
    if group:
        pf_names = (
            existing_pf_names
            if existing_pf_names is not None
            else PFEntry.objects.filter(group=group).values_list('account_name', flat=True).distinct()
        )
        for n in pf_names:
            if n and n.strip():
                names.add(n.strip())
        for first_name, username in TrackerUser.objects.filter(group=group).values_list('first_name', 'username'):
            label = (first_name or '').strip() or (username or '').strip().title()
            if label:
                names.add(label)
    return sorted(names)


@login_required
@_require_portfolio
def master_portfolio(request):
    group = _user_group(request)
    _auto_snapshot(group)
    if request.GET.get('ex_re') in ('0', '1'):
        request.session['pf_exclude_re'] = request.GET['ex_re'] == '1'
    want_ex_re = request.session.get('pf_exclude_re', True)
    summary = get_portfolio_summary(group, exclude_real_estate=want_ex_re)
    has_real_estate = summary['real_estate_current'] > 0
    exclude_re = has_real_estate and want_ex_re
    latest_insight, can_generate = _insight_can_generate(group)
    if latest_insight and latest_insight.insights.get('insights'):
        sev_order = {'critical': 0, 'warning': 1, 'info': 2, 'positive': 3}
        latest_insight.insights['insights'].sort(
            key=lambda i: sev_order.get(i.get('severity', ''), 9)
        )
    pf_chart_data = {
        'labels': [a['name'] for a in summary['assets']],
        'values': [float(a['value']) for a in summary['assets']],
        'consolidated_labels': [c['name'] for c in summary['consolidated']],
        'consolidated_values': [float(c['value']) for c in summary['consolidated']],
    }
    ctx = {
        **summary,
        'consolidated_matrix': sorted(summary['consolidated'], key=lambda c: c['value'], reverse=True),
        'latest_insight': latest_insight,
        'can_generate_insight': can_generate,
        'insight_cooldown_days_hint': _insight_cooldown_hint(group),
        'epf_form': EPFEntryForm(),
        'pf_form': PFEntryForm(),
        'pf_member_names': _pf_member_names(
            group, existing_pf_names=[a['account_name'] for a in summary['pf_accounts']],
        ),
        'nps_form': NPSEntryForm(group=group),
        'fd_form': FixedDepositForm(),
        'cash_form': CashPositionForm(),
        'bond_form': BondHoldingForm(),
        'crypto_form': CryptoHoldingForm(),
        'commodity_form': CommodityHoldingForm(),
        'us_stock_form': USStockHoldingForm(),
        'real_estate_form': RealEstateHoldingForm(),
        'goal_form': FinancialGoalForm(),
        'pf_chart_data': pf_chart_data,
        'has_real_estate': has_real_estate,
        'exclude_re': exclude_re,
        'webauthn_credentials': WebAuthnCredential.objects.filter(user=request.user),
    }
    return render(request, 'portfolio/master.html', ctx)


@login_required
@_require_portfolio
def zerodha_detail(request, slug):
    account = get_object_or_404(ZerodhaAccount, slug=slug, group=_user_group(request))
    # Exclude holdings tracked in the Child Portfolio — they belong there, not here
    stocks = list(account.stock_holdings.filter(is_baby=False))
    index_mf = list(account.mf_holdings.filter(fund_type='INDEX', is_baby=False))
    other_mf = list(account.mf_holdings.filter(fund_type='OTHER', is_baby=False))

    s_purch, s_curr, s_pnl = _holding_totals(stocks)
    i_purch, i_curr, i_pnl = _holding_totals(index_mf)
    o_purch, o_curr, o_pnl = _holding_totals(other_mf)

    total_invested = s_purch + i_purch + o_purch
    total_returns = (s_curr + i_curr + o_curr) - total_invested

    ctx = {
        'account': account,
        'stocks': stocks,
        'index_mf': index_mf,
        'other_mf': other_mf,
        'total_stocks': s_curr,
        'total_stocks_purchased': s_purch,
        'total_stocks_pnl': s_pnl,
        'total_index': i_curr,
        'total_index_purchased': i_purch,
        'total_index_pnl': i_pnl,
        'total_other': o_curr,
        'total_other_purchased': o_purch,
        'total_other_pnl': o_pnl,
        'total_portfolio': s_curr + i_curr + o_curr,
        'total_invested': total_invested,
        'total_returns': total_returns,
    }
    return render(request, 'portfolio/zerodha_detail.html', ctx)


def _merge_holdings(items, key_fn):
    merged = OrderedDict()
    for item in items:
        k = key_fn(item)
        if k not in merged:
            merged[k] = {
                'name': k, 'quantity': 0,
                'purchase_value': _ZERO, 'current_value': _ZERO,
                'units': _ZERO, 'entries': [],
            }
        g = merged[k]
        g['quantity'] += getattr(item, 'quantity', 0)
        g['units'] += getattr(item, 'units', _ZERO)
        g['purchase_value'] += item.purchase_value
        g['current_value'] += item.current_value
        g['entries'].append({
            'id': item.id,
            'is_baby': item.is_baby,
            'account': item.account.name,
            'quantity': getattr(item, 'quantity', 0),
            'units': str(getattr(item, 'units', _ZERO)),
            'purchase_value': str(item.purchase_value),
            'current_value': str(item.current_value),
            'pnl': str(item.current_value - item.purchase_value),
        })

    result = []
    for g in merged.values():
        g['pnl'] = g['current_value'] - g['purchase_value']
        g['pnl_pct'] = _pnl_pct(g['pnl'], g['purchase_value'])
        g['multi'] = len(g['entries']) > 1
        g['entries_json'] = json.dumps(g['entries']).replace('</', r'<\/')
        result.append(g)
    result.sort(key=lambda x: x['current_value'], reverse=True)
    return result


@login_required
@_require_portfolio
def zerodha_consolidated(request):
    group = _user_group(request)
    group_accounts = ZerodhaAccount.objects.filter(group=group)
    acct_ids = group_accounts.values_list('id', flat=True)

    # Exclude holdings tracked in the Child Portfolio — they belong there, not here
    all_stocks = list(StockHolding.objects.select_related('account').filter(account_id__in=acct_ids, is_baby=False))
    all_index = list(MutualFundHolding.objects.select_related('account').filter(account_id__in=acct_ids, fund_type='INDEX', is_baby=False))
    all_other = list(MutualFundHolding.objects.select_related('account').filter(account_id__in=acct_ids, fund_type='OTHER', is_baby=False))
    accounts = list(group_accounts)

    stocks = _merge_holdings(all_stocks, lambda s: s.symbol)
    index_mf = _merge_holdings(all_index, lambda m: m.fund_name)
    other_mf = _merge_holdings(all_other, lambda m: m.fund_name)

    s_purch, s_curr, s_pnl = _holding_totals(all_stocks)
    i_purch, i_curr, i_pnl = _holding_totals(all_index)
    o_purch, o_curr, o_pnl = _holding_totals(all_other)

    total_portfolio = s_curr + i_curr + o_curr
    total_purchased = s_purch + i_purch + o_purch
    total_pnl = s_pnl + i_pnl + o_pnl

    all_merged = stocks + index_mf + other_mf
    top_gainers = sorted(
        [h for h in all_merged if h['pnl'] > 0],
        key=lambda x: x['pnl'], reverse=True,
    )[:5]
    top_losers = sorted(
        [h for h in all_merged if h['pnl'] < 0],
        key=lambda x: x['pnl'],
    )[:5]

    per_acct = {}
    for h in all_stocks + all_index + all_other:
        rec = per_acct.setdefault(h.account_id, {'invested': _ZERO, 'current': _ZERO, 'count': 0})
        rec['invested'] += h.purchase_value
        rec['current'] += h.current_value
        rec['count'] += 1

    acct_stats = []
    for acct in accounts:
        rec = per_acct.get(acct.id, {'invested': _ZERO, 'current': _ZERO, 'count': 0})
        a_pnl = rec['current'] - rec['invested']
        acct_stats.append({
            'name': acct.name,
            'slug': acct.slug,
            'invested': rec['invested'],
            'current': rec['current'],
            'pnl': a_pnl,
            'pnl_pct': _pnl_pct(a_pnl, rec['invested']),
            'holdings': rec['count'],
        })

    consolidated_data = {
        'stock': [{'name': s['name'], 'entries': s['entries']} for s in stocks],
        'index': [{'name': m['name'], 'entries': m['entries']} for m in index_mf],
        'other': [{'name': m['name'], 'entries': m['entries']} for m in other_mf],
    }
    equity_chart_data = {
        'labels': ['Stocks', 'Index Funds', 'Other MF'],
        'values': [float(s_curr), float(i_curr), float(o_curr)],
    }

    ctx = {
        'accounts': accounts,
        'acct_stats': acct_stats,
        'stocks': stocks,
        'index_mf': index_mf,
        'other_mf': other_mf,
        'total_stocks': s_curr,
        'total_stocks_purchased': s_purch,
        'total_stocks_pnl': s_pnl,
        'total_index': i_curr,
        'total_index_purchased': i_purch,
        'total_index_pnl': i_pnl,
        'total_other': o_curr,
        'total_other_purchased': o_purch,
        'total_other_pnl': o_pnl,
        'total_portfolio': total_portfolio,
        'total_purchased': total_purchased,
        'total_pnl': total_pnl,
        'total_pnl_pct': _pnl_pct(total_pnl, total_purchased),
        'top_gainers': top_gainers,
        'top_losers': top_losers,
        'holding_count': len(all_merged),
        'consolidated_data': consolidated_data,
        'equity_chart_data': equity_chart_data,
    }
    return render(request, 'portfolio/zerodha_consolidated.html', ctx)


# ---------------------------------------------------------------------------
# Section detail views ("View All" pages)
# ---------------------------------------------------------------------------

@login_required
@_require_portfolio
def epf_detail(request):
    group = _user_group(request)
    entries = list(EPFEntry.objects.filter(group=group))
    contrib = sum((e.amount for e in entries if e.entry_type == 'CONTRIBUTION'), _ZERO)
    interest = sum((e.amount for e in entries if e.entry_type == 'INTEREST'), _ZERO)
    return render(request, 'portfolio/epf_detail.html', {
        'entries': entries, 'total_contrib': contrib,
        'total_interest': interest, 'balance': contrib + interest,
        'form': EPFEntryForm(),
    })


@login_required
@_require_portfolio
def pf_detail(request):
    group = _user_group(request)
    pf = get_pf_summary(group, is_baby=False)
    selected_member = (request.GET.get('member') or '').strip()
    qs = PFEntry.objects.filter(group=group, is_baby=False) if group else PFEntry.objects.none()
    if selected_member:
        qs = qs.filter(account_name__iexact=selected_member)
    entries = list(qs)
    if selected_member:
        contrib = sum((e.contribution for e in entries), _ZERO)
        interest = sum((e.interest for e in entries), _ZERO)
        balance = contrib + interest
    else:
        contrib = pf['pf_total_contrib']
        interest = pf['pf_total_interest']
        balance = pf['pf_balance']

    # Financial Year breakdown
    fy_entries = get_pf_fy_breakdown(group, selected_member=selected_member, is_baby=False)

    current_fy = fy_start_year()
    min_year = 2015
    earliest_entry = PFEntry.objects.filter(group=group).order_by('date').first()
    if earliest_entry:
        min_year = min(min_year, fy_start_year(earliest_entry.date))

    fy_options = [
        {
            'year': y,
            'label': fy_label(y),
            'is_current': (y == current_fy),
        }
        for y in range(current_fy + 1, min_year - 1, -1)
    ]

    growth_multiplier = (balance / contrib).quantize(Decimal('0.01')) if contrib > _ZERO else Decimal('1.00')
    interest_share_pct = (interest / balance * 100).quantize(Decimal('0.1')) if balance > _ZERO else Decimal('0.0')
    years_tracked = len({r['fy_year'] for r in fy_entries})

    member_names = _pf_member_names(group)
    default_member = selected_member or (member_names[0] if member_names else 'Atul')

    return render(request, 'portfolio/pf_detail.html', {
        'entries': entries,
        'fy_entries': fy_entries,
        'fy_options': fy_options,
        'total_contrib': contrib,
        'total_interest': interest,
        'balance': balance,
        'overall_balance': pf['pf_balance'],
        'overall_contrib': pf['pf_total_contrib'],
        'overall_interest': pf['pf_total_interest'],
        'pf_accounts': pf['pf_accounts'],
        'selected_member': selected_member,
        'pf_member_names': member_names,
        'growth_multiplier': growth_multiplier,
        'interest_share_pct': interest_share_pct,
        'years_tracked': years_tracked,
        'current_fy': current_fy,
        'default_member': default_member,
        'form': PFEntryForm(initial={'account_name': default_member}),
        'fy_form': PFFinancialYearForm(initial={'account_name': default_member, 'fy_year': current_fy}),
    })


@login_required
@_require_portfolio
@require_POST
def save_pf_fy_entry(request):
    """Create or update PF contribution & interest entries for a Financial Year."""
    group = _user_group(request)
    if not group:
        return _safe_redirect(request, fallback='pf_detail')

    account_name = (request.POST.get('account_name') or 'Atul').strip()
    if not account_name or len(account_name) > 100:
        messages.error(request, "Account holder name must be between 1 and 100 characters.")
        return _safe_redirect(request, fallback='pf_detail')

    action_type = (request.POST.get('action_type') or '').strip().lower()
    orig_member = (request.POST.get('orig_member') or '').strip()[:100]
    orig_fy_year_raw = (request.POST.get('orig_fy_year') or '').strip()
    is_edit = (action_type == 'edit') or bool(orig_member and orig_fy_year_raw)

    raw_fy_year = request.POST.get('fy_year')
    if raw_fy_year is None or str(raw_fy_year).strip() == '':
        fy_year = fy_start_year()
    else:
        try:
            fy_year = int(raw_fy_year)
        except (TypeError, ValueError):
            messages.error(request, "Invalid Financial Year.")
            return _safe_redirect(request, fallback='pf_detail')
    if not (1950 <= fy_year <= 2100):
        messages.error(request, "Financial Year must be between 1950 and 2100.")
        return _safe_redirect(request, fallback='pf_detail')

    contrib_val = _parse_inr(request.POST.get('contribution'))
    interest_val = _parse_inr(request.POST.get('interest'))
    remarks = (request.POST.get('remarks') or '').strip()[:255]
    is_baby = request.POST.get('is_baby') in ('true', 'True', '1', 'on')

    with transaction.atomic():
        if is_edit:
            try:
                orig_fy_year = int(orig_fy_year_raw)
            except (TypeError, ValueError):
                orig_fy_year = fy_year
            if not (1950 <= orig_fy_year <= 2100):
                orig_fy_year = fy_year

            existing = PFEntry.objects.filter(
                group=group,
                account_name__iexact=orig_member or account_name,
                fy_year=orig_fy_year,
                is_baby=is_baby,
            ).first()

            if existing:
                # If changing member or year, guard against collision with an existing record
                if (account_name.lower() != (orig_member or account_name).lower()) or (fy_year != orig_fy_year):
                    collision = PFEntry.objects.filter(
                        group=group,
                        account_name__iexact=account_name,
                        fy_year=fy_year,
                        is_baby=is_baby,
                    ).exclude(pk=existing.pk).first()
                    if collision:
                        messages.error(
                            request,
                            f"An entry for {account_name} ({fy_label(fy_year)}) already exists."
                        )
                        return _safe_redirect(request, fallback='pf_detail')

                existing.account_name = account_name
                existing.fy_year = fy_year
                existing.financial_year = fy_label(fy_year)
                existing.date = datetime.date(fy_year, 4, 1)
                existing.contribution = contrib_val
                existing.interest = interest_val
                existing.remarks = remarks
                existing.is_baby = is_baby
                existing.save(update_fields=[
                    'account_name', 'fy_year', 'financial_year', 'date',
                    'contribution', 'interest', 'remarks', 'is_baby',
                ])
                messages.success(request, f"PF for {account_name} ({fy_label(fy_year)}) updated successfully.")
            else:
                PFEntry.objects.update_or_create(
                    group=group,
                    account_name=account_name,
                    fy_year=fy_year,
                    is_baby=is_baby,
                    defaults={
                        'financial_year': fy_label(fy_year),
                        'date': datetime.date(fy_year, 4, 1),
                        'contribution': contrib_val,
                        'interest': interest_val,
                        'remarks': remarks,
                    },
                )
                messages.success(request, f"PF for {account_name} ({fy_label(fy_year)}) saved successfully.")
        else:
            # ADD mode: if record already exists for this member/FY, ACCUMULATE without wiping old data
            existing = PFEntry.objects.filter(
                group=group,
                account_name__iexact=account_name,
                fy_year=fy_year,
                is_baby=is_baby,
            ).first()

            if existing:
                existing.contribution = (existing.contribution or Decimal('0')) + contrib_val
                existing.interest = (existing.interest or Decimal('0')) + interest_val
                update_fields = ['contribution', 'interest']
                if remarks:
                    combined = f"{existing.remarks} · {remarks}" if existing.remarks else remarks
                    existing.remarks = combined[:255]
                    update_fields.append('remarks')
                existing.save(update_fields=update_fields)
                messages.success(
                    request,
                    f"Added to existing PF for {account_name} ({fy_label(fy_year)}) — "
                    f"Contribution: +₹{contrib_val:,.0f} (Total: ₹{existing.contribution:,.0f}), "
                    f"Interest: +₹{interest_val:,.0f} (Total: ₹{existing.interest:,.0f})."
                )
            else:
                PFEntry.objects.create(
                    group=group,
                    account_name=account_name,
                    fy_year=fy_year,
                    financial_year=fy_label(fy_year),
                    date=datetime.date(fy_year, 4, 1),
                    contribution=contrib_val,
                    interest=interest_val,
                    remarks=remarks,
                    is_baby=is_baby,
                )
                messages.success(request, f"PF entry for {account_name} ({fy_label(fy_year)}) created successfully.")

    return _safe_redirect(request, fallback='pf_detail')


@login_required
@_require_portfolio
@require_POST
def delete_pf_fy_entry(request):
    """Delete PF entry for a member in a specific FY."""
    group = _user_group(request)
    if not group:
        return _safe_redirect(request, fallback='pf_detail')

    account_name = (request.POST.get('account_name') or '').strip()
    if not account_name:
        messages.error(request, "Account holder name is required.")
        return _safe_redirect(request, fallback='pf_detail')

    try:
        fy_year = int(request.POST.get('fy_year'))
    except (TypeError, ValueError):
        messages.error(request, "Invalid Financial Year.")
        return _safe_redirect(request, fallback='pf_detail')
    if not (1950 <= fy_year <= 2100):
        messages.error(request, "Invalid Financial Year.")
        return _safe_redirect(request, fallback='pf_detail')

    PFEntry.objects.filter(
        group=group,
        account_name__iexact=account_name,
        fy_year=fy_year,
    ).delete()

    messages.success(request, f"Deleted PF entry for {account_name} ({fy_label(fy_year)}).")
    return _safe_redirect(request, fallback='pf_detail')


@login_required
@_require_portfolio
def nps_detail(request):
    group = _user_group(request)
    entries = list(NPSEntry.objects.filter(group=group))
    latest = entries[0] if entries else None
    return render(request, 'portfolio/nps_detail.html', {
        'entries': entries, 'latest': latest,
        'balance': latest.total_balance if latest else _ZERO,
        'form': NPSEntryForm(group=group),
    })


@login_required
@_require_portfolio
def fd_detail(request):
    group = _user_group(request)
    active_fds = list(FixedDeposit.objects.filter(group=group, is_active=True))
    matured_fds = list(FixedDeposit.objects.filter(group=group, is_active=False))
    active_total = sum((fd.current_value for fd in active_fds), _ZERO)
    matured_total = sum((fd.maturity_value for fd in matured_fds), _ZERO)
    total_interest = (
        sum((fd.current_value - fd.principal for fd in active_fds), _ZERO)
        + sum((fd.maturity_value - fd.principal for fd in matured_fds), _ZERO)
    )
    return render(request, 'portfolio/fd_detail.html', {
        'active_fds': active_fds,
        'matured_fds': matured_fds,
        'active_total': active_total,
        'matured_total': matured_total,
        'total_interest': total_interest,
        'form': FixedDepositForm(),
    })


@login_required
@_require_portfolio
def cash_detail(request):
    group = _user_group(request)
    positions = list(CashPosition.objects.filter(group=group))
    return render(request, 'portfolio/cash_detail.html', {
        'positions': positions,
        'total': sum((c.amount for c in positions), _ZERO),
        'form': CashPositionForm(),
    })


@login_required
@_require_portfolio
def bonds_detail(request):
    group = _user_group(request)
    bonds = list(BondHolding.objects.filter(group=group))
    return render(request, 'portfolio/bonds_detail.html', {
        'bonds': bonds,
        'total': sum((b.amount for b in bonds), _ZERO),
        'form': BondHoldingForm(),
    })


@login_required
@_require_portfolio
def crypto_detail(request):
    group = _user_group(request)
    holdings = list(CryptoHolding.objects.filter(group=group))
    total_invested = sum((h.amount_invested for h in holdings), _ZERO)
    total_current = sum((h.current_value for h in holdings), _ZERO)
    return render(request, 'portfolio/crypto_detail.html', {
        'holdings': holdings,
        'total_invested': total_invested,
        'total_current': total_current,
        'total_pnl': total_current - total_invested,
        'form': CryptoHoldingForm(),
    })


@login_required
@_require_portfolio
def commodities_detail(request):
    group = _user_group(request)
    comm = get_commodity_summary(group)
    rates = {'GOLD': comm['gold_rate'], 'SILVER': comm['silver_rate']}

    holdings = list(CommodityHolding.objects.filter(group=group))
    for h in holdings:
        h._cached_rate = rates.get(h.commodity_type, _ZERO)
    gold_holdings = [h for h in holdings if h.commodity_type == 'GOLD']
    silver_holdings = [h for h in holdings if h.commodity_type == 'SILVER']

    return render(request, 'portfolio/commodities_detail.html', {
        'gold_holdings': gold_holdings,
        'silver_holdings': silver_holdings,
        'gold_rate': comm['gold_rate'],
        'silver_rate': comm['silver_rate'],
        'gold_weight': comm['gold_weight'],
        'silver_weight': comm['silver_weight'],
        'gold_value': comm['gold_value'],
        'silver_value': comm['silver_value'],
        'gold_price_obj': comm['gold_price_obj'],
        'silver_price_obj': comm['silver_price_obj'],
        'total': comm['commodity_total'],
        'total_invested': comm['commodity_invested'],
        'total_returns': comm['commodity_returns'],
        'form': CommodityHoldingForm(),
    })


@login_required
@_require_portfolio
def us_stocks_detail(request):
    group = _user_group(request)
    all_holdings = list(USStockHolding.objects.filter(group=group))
    all_summary = summarize_us_stocks(all_holdings)
    valid_symbols = [s['symbol'] for s in all_summary]

    raw_symbol = (request.GET.get('symbol') or '').strip().upper()
    active_symbol = raw_symbol if raw_symbol in valid_symbols else ''
    holdings = (
        [h for h in all_holdings if (h.symbol or '').strip().upper() == active_symbol]
        if active_symbol else all_holdings
    )
    summary_rows = summarize_us_stocks(holdings)

    total_qty = sum((h.quantity for h in holdings), 0)
    total_invested = sum((h.purchase_value for h in holdings), _ZERO)
    total_current = sum((h.current_value for h in holdings), _ZERO)
    total_pnl = total_current - total_invested
    total_pnl_pct = (
        (total_pnl / total_invested * Decimal('100')).quantize(Decimal('0.01'))
        if total_invested else _ZERO
    )
    total_current_usd = sum((s['current_value_usd'] for s in summary_rows), _ZERO)
    latest_usd_inr = next((h.current_usd_inr for h in holdings if h.current_usd_inr), _ZERO)
    refreshed_dates = [h.last_refreshed for h in holdings if h.last_refreshed]
    last_refreshed = max(refreshed_dates) if refreshed_dates else None

    return render(request, 'portfolio/us_stocks_detail.html', {
        'holdings': holdings,
        'summary_rows': summary_rows,
        'all_symbols': valid_symbols,
        'active_symbol': active_symbol,
        'total_qty': total_qty,
        'total_invested': total_invested,
        'total_current': total_current,
        'total_pnl': total_pnl,
        'total_pnl_pct': total_pnl_pct,
        'total_current_usd': total_current_usd,
        'latest_usd_inr': latest_usd_inr,
        'last_refreshed': last_refreshed,
        'form': USStockHoldingForm(),
    })


@login_required
@_require_portfolio
def real_estate_detail(request):
    if not feature_enabled(request.user, 'real_estate'):
        raise Http404
    group = _user_group(request)
    holdings = list(RealEstateHolding.objects.filter(group=group, is_baby=False))
    total_invested = sum((h.total_cost_basis for h in holdings), _ZERO)
    total_current = sum((h.current_valuation for h in holdings), _ZERO)
    total_rental = sum((h.monthly_rental_income for h in holdings), _ZERO)
    total_pnl = total_current - total_invested
    pnl_pct = (total_pnl / total_invested * 100).quantize(Decimal('0.01')) if total_invested else _ZERO
    annual_rental = total_rental * Decimal('12')
    portfolio_yield = (annual_rental / total_current * 100).quantize(Decimal('0.01')) if total_current else _ZERO

    return render(request, 'portfolio/real_estate_detail.html', {
        'holdings': holdings,
        'total_invested': total_invested,
        'total_current': total_current,
        'total_rental': total_rental,
        'annual_rental': annual_rental,
        'portfolio_yield': portfolio_yield,
        'total_pnl': total_pnl,
        'pnl_pct': pnl_pct,
        'form': RealEstateHoldingForm(),
        'valuation_form': RealEstateValuationForm(),
    })


@login_required
@_require_portfolio
def portfolio_growth(request):
    group = _user_group(request)
    fy_year = parse_fy_param(request.GET.get('fy'), None)
    growth = get_growth_data(fy_year, group=group)
    growth['growth_chart_data'] = {
        'months': [m['name'] for m in growth['months']],
        # No snapshot → gap in the charts, not a plunge to ₹0.
        'values': [m['total_value'] if m['snapshot'] else None for m in growth['months']],
        'money_added': [m['money_added'] if m['snapshot'] else None for m in growth['months']],
        'returns_gained': [m['returns_gained'] if m['snapshot'] else None for m in growth['months']],
        'yearly_labels': [y['label'] for y in growth['yearly']],
        'yearly_values': [y['total_value'] for y in growth['yearly']],
        'yearly_added': [y['money_added'] for y in growth['yearly']],
        'yearly_returns': [y['returns_gained'] for y in growth['yearly']],
    }
    return render(request, 'portfolio/growth.html', growth)


# ---------------------------------------------------------------------------
# Action endpoints
# ---------------------------------------------------------------------------

@login_required
@_require_portfolio
@require_POST
def sync_from_sheets(request):
    group = _user_group(request)
    try:
        results = sync_zerodha_from_sheets(group=group)
        for r in results:
            if 'error' in r:
                messages.error(request, f"Sync failed for {r['account']}. Please check your sheet configuration.")
            else:
                messages.success(
                    request,
                    f"Synced {r['account']}: {r['stocks']} stocks, "
                    f"{r['index_mf']} index MFs, {r['other_mf']} other MFs",
                )
    except Exception:
        logger.exception("Sheets sync error")
        messages.error(request, "Sheets sync failed. Please try again later.")
    return _safe_redirect(request)


@login_required
@_require_portfolio
@require_POST
def refresh_prices(request):
    try:
        results = refresh_commodity_prices()
        if results:
            parts = []
            if 'gold' in results:
                parts.append(f"Gold: \u20b9{results['gold']:,.2f}/g")
            if 'silver' in results:
                parts.append(f"Silver: \u20b9{results['silver']:,.2f}/g")
            messages.success(request, f"Prices updated \u2014 {', '.join(parts)}")
        else:
            messages.warning(request, "Could not fetch commodity prices. Check API key or try again later.")
    except Exception:
        logger.exception("Commodity price refresh error")
        messages.error(request, "Commodity price refresh failed.")

    try:
        group = _user_group(request)
        us_results = refresh_us_stock_prices(group=group)
        if us_results:
            stock_parts = []
            for sym, price in us_results['prices'].items():
                stock_parts.append(f"{sym}: ${price:.2f}")
            rate_str = f"USD/INR: \u20b9{us_results['usd_inr']:,.2f}"
            messages.success(
                request,
                f"US stocks updated \u2014 {', '.join(stock_parts)} ({rate_str})"
            )
    except Exception:
        logger.exception("US stock price refresh error")
        messages.error(request, "US stock price refresh failed.")

    return _safe_redirect(request)


@login_required
@_require_portfolio
@require_POST
def take_snapshot_view(request):
    group = _user_group(request)
    try:
        snapshot, created = take_monthly_snapshot(group=group)
        verb = "Created" if created else "Updated"
        messages.success(request, f"{verb} snapshot for {snapshot.month:%b %Y}")
    except Exception:
        logger.exception("Snapshot error")
        messages.error(request, "Snapshot failed. Please try again later.")
    return _safe_redirect(request)


@login_required
@_require_portfolio
@require_POST
def generate_insights(request):
    if not feature_enabled(request.user, 'ai_insights'):
        raise Http404
    group = _user_group(request)
    from django.utils import timezone as _tz
    last, can = _insight_can_generate(group)
    if last and not can:
        cooldown = _insight_cooldown_timedelta(group)
        remaining = cooldown - (_tz.now() - last.generated_at)
        secs = max(0, int(remaining.total_seconds()))
        days = secs // 86400
        hours = (secs % 86400) // 3600
        cfg_days = _insight_cooldown_hint(group) or InsightGenerationSettings.get_solo().cooldown_days
        messages.warning(
            request,
            f"AI insights cooldown is {cfg_days} day(s). Try again in {days}d {hours}h.",
        )
        return redirect('portfolio_tracker')
    try:
        summary = get_portfolio_summary(group)
        growth = get_growth_data(group=group)
        prompt_data = build_prompt_data(summary, growth, group)
        result = call_gemini(prompt_data, group=group)
        PortfolioInsight.objects.create(
            group=group,
            model_used=result.model,
            prompt_data=prompt_data,
            insights=result.insights_dict,
        )
        messages.success(request, "AI portfolio analysis generated successfully.")
    except Exception:
        logger.exception("AI insights generation error")
        messages.error(request, "Failed to generate AI insights. Please try again later.")
    return redirect('portfolio_tracker')


# ---------------------------------------------------------------------------
# WebAuthn (FaceID / biometric) endpoints
# ---------------------------------------------------------------------------

_MAX_WEBAUTHN_CREDENTIALS = 5
_WEBAUTHN_CHALLENGE_TTL = 300


def _store_challenge(request, key, challenge):
    request.session[key] = {'c': challenge.hex(), 't': time.time()}


def _pop_challenge(request, key):
    """Single-use challenge from the session, or None if missing or older than the TTL."""
    data = request.session.pop(key, None)
    if not isinstance(data, dict) or time.time() - data.get('t', 0) > _WEBAUTHN_CHALLENGE_TTL:
        return None
    return bytes.fromhex(data['c'])


@login_required
@require_POST
def webauthn_register_begin(request):
    """Start biometric registration. Requires vault already unlocked.
    Accessible to PRIMARY and ACCOUNT_HOLDER (jewellery access)."""
    if not getattr(request.user, 'can_view_jewellery', False):
        return JsonResponse({'error': 'Forbidden.'}, status=403)
    if not is_vault_session_valid(request.session, request.user.group):
        return JsonResponse({'error': 'Vault must be unlocked first.'}, status=403)

    from webauthn import generate_registration_options, options_to_json
    from webauthn.helpers.structs import (
        AuthenticatorAttachment,
        AuthenticatorSelectionCriteria,
        PublicKeyCredentialDescriptor,
        ResidentKeyRequirement,
        UserVerificationRequirement,
    )

    user = request.user
    existing = WebAuthnCredential.objects.filter(user=user)
    if existing.count() >= _MAX_WEBAUTHN_CREDENTIALS:
        return JsonResponse({'error': f'Maximum {_MAX_WEBAUTHN_CREDENTIALS} devices allowed.'}, status=400)

    exclude_creds = [
        PublicKeyCredentialDescriptor(id=bytes(c.credential_id))
        for c in existing
    ]

    options = generate_registration_options(
        rp_id=settings.WEBAUTHN_RP_ID,
        rp_name=settings.WEBAUTHN_RP_NAME,
        user_id=str(user.pk).encode(),
        user_name=user.username,
        user_display_name=user.get_full_name() or user.username,
        authenticator_selection=AuthenticatorSelectionCriteria(
            authenticator_attachment=AuthenticatorAttachment.PLATFORM,
            resident_key=ResidentKeyRequirement.PREFERRED,
            user_verification=UserVerificationRequirement.REQUIRED,
        ),
        exclude_credentials=exclude_creds,
    )

    _store_challenge(request, 'webauthn_reg_challenge', options.challenge)
    return JsonResponse(json.loads(options_to_json(options)))


@login_required
@require_POST
def webauthn_register_complete(request):
    """Complete biometric registration and store the credential."""
    if not getattr(request.user, 'can_view_jewellery', False):
        return JsonResponse({'error': 'Forbidden.'}, status=403)
    if not is_vault_session_valid(request.session, request.user.group):
        return JsonResponse({'error': 'Vault must be unlocked first.'}, status=403)
    challenge = _pop_challenge(request, 'webauthn_reg_challenge')
    if not challenge:
        return JsonResponse({'error': 'Registration expired. Please try again.'}, status=400)

    from webauthn import verify_registration_response

    try:
        body = json.loads(request.body)
        if not isinstance(body, dict):
            return JsonResponse({'error': 'Invalid request.'}, status=400)
        verification = verify_registration_response(
            credential=body,
            expected_challenge=challenge,
            expected_origin=settings.WEBAUTHN_ORIGIN,
            expected_rp_id=settings.WEBAUTHN_RP_ID,
            require_user_verification=True,
        )
    except Exception:
        logger.exception("WebAuthn registration verification failed")
        return JsonResponse({'error': 'Registration verification failed.'}, status=400)

    device_name = str(body.get('device_name', 'Device'))[:100]
    WebAuthnCredential.objects.create(
        user=request.user,
        credential_id=verification.credential_id,
        public_key=verification.credential_public_key,
        sign_count=verification.sign_count,
        device_name=device_name,
    )
    return JsonResponse({'ok': True})


@login_required
@require_POST
def webauthn_auth_begin(request):
    """Start biometric authentication on the unlock page."""
    if not getattr(request.user, 'can_view_jewellery', False):
        return JsonResponse({'error': 'Forbidden.'}, status=403)

    from webauthn import generate_authentication_options, options_to_json
    from webauthn.helpers.structs import (
        PublicKeyCredentialDescriptor,
        UserVerificationRequirement,
    )

    creds = WebAuthnCredential.objects.filter(user=request.user)
    if not creds.exists():
        return JsonResponse({'error': 'No biometric credentials registered.'}, status=404)

    allow_creds = [
        PublicKeyCredentialDescriptor(id=bytes(c.credential_id))
        for c in creds
    ]

    options = generate_authentication_options(
        rp_id=settings.WEBAUTHN_RP_ID,
        allow_credentials=allow_creds,
        user_verification=UserVerificationRequirement.REQUIRED,
    )

    _store_challenge(request, 'webauthn_auth_challenge', options.challenge)
    return JsonResponse(json.loads(options_to_json(options)))


@login_required
@require_POST
def webauthn_auth_complete(request):
    """Verify biometric authentication and unlock the portfolio/jewellery."""
    if not getattr(request.user, 'can_view_jewellery', False):
        return JsonResponse({'error': 'Forbidden.'}, status=403)
    challenge = _pop_challenge(request, 'webauthn_auth_challenge')
    if not challenge:
        return JsonResponse({'error': 'Authentication expired. Please try again.'}, status=400)

    from webauthn import verify_authentication_response, base64url_to_bytes

    try:
        body = json.loads(request.body)
        if not isinstance(body, dict):
            return JsonResponse({'error': 'Authentication failed.'}, status=400)
        raw_id = base64url_to_bytes(body['rawId'])
        cred = WebAuthnCredential.objects.get(credential_id=raw_id, user=request.user)
    except (WebAuthnCredential.DoesNotExist, KeyError, TypeError, ValueError):
        return JsonResponse({'error': 'Authentication failed.'}, status=400)

    try:
        verification = verify_authentication_response(
            credential=body,
            expected_challenge=challenge,
            expected_origin=settings.WEBAUTHN_ORIGIN,
            expected_rp_id=settings.WEBAUTHN_RP_ID,
            credential_public_key=bytes(cred.public_key),
            credential_current_sign_count=cred.sign_count,
            require_user_verification=True,
        )
    except Exception:
        logger.exception("WebAuthn authentication verification failed")
        return JsonResponse({'error': 'Authentication failed.'}, status=400)

    cred.sign_count = verification.new_sign_count
    cred.save(update_fields=['sign_count'])

    from django.core.cache import cache
    group = request.user.group
    gid = group.pk if group else request.user.pk
    user_cache_prefix = f"vault_unlock_{gid}_u_{request.user.pk}"
    group_cache_prefix = f"vault_unlock_{gid}"
    cache.delete_many([
        f"{user_cache_prefix}_attempts", f"{user_cache_prefix}_lockout",
        f"{group_cache_prefix}_attempts", f"{group_cache_prefix}_lockout",
    ])
    request.session.pop(_UNLOCK_ATTEMPT_KEY, None)
    request.session.pop(_UNLOCK_LOCKOUT_KEY, None)
    request.session['portfolio_unlocked_at'] = time.time()
    if group:
        request.session['portfolio_pwd_sig'] = group.get_portfolio_session_hash()
    return JsonResponse({'ok': True})


@login_required
@require_POST
def webauthn_remove(request):
    """Remove a registered biometric credential."""
    if not getattr(request.user, 'can_view_jewellery', False):
        return JsonResponse({'error': 'Forbidden.'}, status=403)
    if not is_vault_session_valid(request.session, request.user.group):
        return JsonResponse({'error': 'Portfolio must be unlocked.'}, status=403)

    try:
        body = json.loads(request.body)
        if not isinstance(body, dict):
            return JsonResponse({'error': 'Invalid request.'}, status=400)
        pk = int(body.get('id', 0))
        WebAuthnCredential.objects.filter(pk=pk, user=request.user).delete()
    except (ValueError, TypeError):
        return JsonResponse({'error': 'Invalid request.'}, status=400)
    return JsonResponse({'ok': True})


@login_required
@_require_portfolio
def baby_portfolio(request):
    group = _user_group(request)
    summary = get_portfolio_summary(group, is_baby=True)
    
    # Reuse Zerodha account IDs from summary and fetch holdings once (2 queries instead of 7)
    acct_ids = [a['account'].id for a in summary['accounts']]
    all_stocks = list(
        StockHolding.objects.filter(account_id__in=acct_ids).select_related('account').order_by('symbol')
    ) if acct_ids else []
    all_mfs = list(
        MutualFundHolding.objects.filter(account_id__in=acct_ids).select_related('account').order_by('fund_name')
    ) if acct_ids else []
    all_index_mf = [m for m in all_mfs if m.fund_type == 'INDEX']
    all_other_mf = [m for m in all_mfs if m.fund_type == 'OTHER']
    baby_stocks = [s for s in all_stocks if s.is_baby]
    baby_index_mf = [m for m in all_index_mf if m.is_baby]
    baby_other_mf = [m for m in all_other_mf if m.is_baby]

    labels = []
    values = []
    for a in summary['assets']:
        val = float(a['value'])
        if val > 0:
            labels.append(a['name'])
            values.append(val)

    pf_chart_data = {
        'labels': labels,
        'values': values,
    }
    ctx = {
        **summary,
        'is_baby_view': True,
        'baby_stocks': baby_stocks,
        'baby_index_mf': baby_index_mf,
        'baby_other_mf': baby_other_mf,
        # ALL Zerodha holdings from master portfolio (used by the "Select Holdings" modal)
        'all_stocks': all_stocks,
        'all_index_mf': all_index_mf,
        'all_other_mf': all_other_mf,
        'epf_form': EPFEntryForm(),
        'pf_form': PFEntryForm(initial={'is_baby': True}),
        'pf_member_names': _pf_member_names(
            group, existing_pf_names=[a['account_name'] for a in summary['pf_accounts']],
        ),
        'nps_form': NPSEntryForm(group=group),
        'fd_form': FixedDepositForm(initial={'is_baby': True}),
        'cash_form': CashPositionForm(initial={'is_baby': True}),
        'bond_form': BondHoldingForm(initial={'is_baby': True}),
        'crypto_form': CryptoHoldingForm(initial={'is_baby': True}),
        'commodity_form': CommodityHoldingForm(initial={'is_baby': True}),
        'us_stock_form': USStockHoldingForm(initial={'is_baby': True}),
        'real_estate_form': RealEstateHoldingForm(initial={'is_baby': True}),
        'goal_form': FinancialGoalForm(),
        'pf_chart_data': pf_chart_data,
        'webauthn_credentials': WebAuthnCredential.objects.filter(user=request.user),
    }
    return render(request, 'portfolio/baby.html', ctx)


@login_required
@_require_portfolio
@require_POST
def toggle_baby(request, model_name, pk):
    from django.http import HttpResponseBadRequest
    model_map = {
        'stockholding': StockHolding,
        'mutualfundholding': MutualFundHolding,
        'pfentry': PFEntry,
        'fixeddeposit': FixedDeposit,
        'cashposition': CashPosition,
        'bondholding': BondHolding,
        'cryptoholding': CryptoHolding,
        'commodityholding': CommodityHolding,
        'usstockholding': USStockHolding,
        'realestateholding': RealEstateHolding,
    }
    model_class = model_map.get(model_name.lower())
    if not model_class:
        return HttpResponseBadRequest("Invalid model name")
    if model_name.lower() == 'realestateholding' and not feature_enabled(request.user, 'real_estate'):
        raise Http404
    
    group = _user_group(request)
    if model_name.lower() in ('stockholding', 'mutualfundholding'):
        obj = get_object_or_404(model_class, pk=pk, account__group=group)
    else:
        obj = get_object_or_404(model_class, pk=pk, group=group)
        
    obj.is_baby = not obj.is_baby
    obj.save(update_fields=['is_baby'])
    
    status_msg = "moved to Child Portfolio" if obj.is_baby else "moved to Master Portfolio"
    messages.success(request, f"{getattr(obj, 'symbol', getattr(obj, 'fund_name', getattr(obj, 'name', 'Asset')))} {status_msg}.")
    return _safe_redirect(request)

