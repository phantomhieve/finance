"""Shared guards, queryset scoping, payload builders, and rate-limit helpers for expenses views."""
from __future__ import annotations

from collections import defaultdict
import datetime
from functools import wraps
import time
from urllib.parse import quote

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpResponseForbidden, JsonResponse
from django.shortcuts import redirect
from django.urls import reverse

from pftracker.utils import feature_enabled

from ..models import Expense, ExpenseCategory, ManualSubscription
from ..services import INVESTMENT_CATEGORY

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
        if _expenses_locked(request):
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


def _visible_categories(request, *, kind: str | None = None):
    qs = ExpenseCategory.objects.filter(group=_group(request))
    if kind:
        qs = qs.filter(kind=kind)
    if _hides_investments(request):
        qs = qs.exclude(name=INVESTMENT_CATEGORY)
    return qs


def _visible_subscriptions(request):
    qs = ManualSubscription.objects.filter(group=_group(request))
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


def _manual_subs_payload(manual_subs) -> dict[str, dict]:
    return {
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


_STMT_UNLOCK_ATTEMPTS_SESSION_KEY = '_stmt_unlock_attempts'
_STMT_UNLOCK_LOCKOUT_SESSION_KEY = '_stmt_unlock_lockout'


def _unlock_cache_keys(statement_pk, user_pk):
    user_prefix = f"stmt_unlock_{statement_pk}_u_{user_pk}"
    stmt_prefix = f"stmt_unlock_{statement_pk}"
    return (
        f"{user_prefix}_attempts", f"{user_prefix}_lockout",
        f"{stmt_prefix}_attempts", f"{stmt_prefix}_lockout",
    )


def _unlock_lockout_remaining(statement_pk, user_pk, request=None):
    from django.core.cache import cache

    now = time.time()
    _, user_lock_key, _, stmt_lock_key = _unlock_cache_keys(statement_pk, user_pk)
    lockout_until = max(float(cache.get(user_lock_key, 0) or 0), float(cache.get(stmt_lock_key, 0) or 0))
    if request is not None:
        sess_locks = request.session.get(_STMT_UNLOCK_LOCKOUT_SESSION_KEY)
        if isinstance(sess_locks, dict):
            sess_until = float(sess_locks.get(str(statement_pk), 0) or 0)
            if sess_until > lockout_until:
                lockout_until = sess_until
    if lockout_until and now < lockout_until:
        return int(lockout_until - now)
    return 0


def _record_unlock_failure(statement_pk, user_pk, request=None):
    """Increment failure counters for a statement unlock attempt (cache + session mirror). Returns True if newly locked."""
    from django.core.cache import cache

    now = time.time()
    sid = str(statement_pk)
    user_attempt_key, user_lock_key, stmt_attempt_key, stmt_lock_key = _unlock_cache_keys(statement_pk, user_pk)

    u_attempts_sess = 0
    if request is not None:
        sess_attempts = request.session.get(_STMT_UNLOCK_ATTEMPTS_SESSION_KEY)
        if isinstance(sess_attempts, dict):
            rec = sess_attempts.get(sid)
            if isinstance(rec, dict) and (now - float(rec.get('ts', 0) or 0)) <= _STATEMENT_LOCKOUT_SECONDS:
                u_attempts_sess = int(rec.get('count', 0) or 0)

    u_attempts = max(int(cache.get(user_attempt_key, 0) or 0), u_attempts_sess) + 1
    s_attempts = int(cache.get(stmt_attempt_key, 0) or 0) + 1
    cache.set(user_attempt_key, u_attempts, timeout=_STATEMENT_LOCKOUT_SECONDS)
    cache.set(stmt_attempt_key, s_attempts, timeout=_STATEMENT_LOCKOUT_SECONDS)

    if request is not None:
        sess_attempts = dict(request.session.get(_STMT_UNLOCK_ATTEMPTS_SESSION_KEY) or {})
        sess_attempts = {
            k: v for k, v in sess_attempts.items()
            if isinstance(v, dict) and (now - float(v.get('ts', 0) or 0)) <= _STATEMENT_LOCKOUT_SECONDS
        }
        sess_attempts[sid] = {'count': u_attempts, 'ts': now}
        request.session[_STMT_UNLOCK_ATTEMPTS_SESSION_KEY] = sess_attempts
        request.session.modified = True

    if u_attempts >= _MAX_STATEMENT_UNLOCK_ATTEMPTS or s_attempts >= _MAX_STATEMENT_GROUP_UNLOCK_ATTEMPTS:
        lock_until = now + _STATEMENT_LOCKOUT_SECONDS
        if u_attempts >= _MAX_STATEMENT_UNLOCK_ATTEMPTS:
            cache.set(user_lock_key, lock_until, timeout=_STATEMENT_LOCKOUT_SECONDS)
            cache.delete(user_attempt_key)
            if request is not None:
                sess_locks = dict(request.session.get(_STMT_UNLOCK_LOCKOUT_SESSION_KEY) or {})
                sess_locks = {k: float(v) for k, v in sess_locks.items() if float(v or 0) > now}
                sess_locks[sid] = lock_until
                request.session[_STMT_UNLOCK_LOCKOUT_SESSION_KEY] = sess_locks
                sess_attempts = dict(request.session.get(_STMT_UNLOCK_ATTEMPTS_SESSION_KEY) or {})
                sess_attempts.pop(sid, None)
                request.session[_STMT_UNLOCK_ATTEMPTS_SESSION_KEY] = sess_attempts
                request.session.modified = True
        if s_attempts >= _MAX_STATEMENT_GROUP_UNLOCK_ATTEMPTS:
            cache.set(stmt_lock_key, lock_until, timeout=_STATEMENT_LOCKOUT_SECONDS)
            cache.delete(stmt_attempt_key)
        return True
    return False


def _clear_unlock_lockout(statement_pk, user_pk, request=None):
    from django.core.cache import cache

    cache.delete_many(list(_unlock_cache_keys(statement_pk, user_pk)))
    if request is not None:
        sid = str(statement_pk)
        changed = False
        for skey in (_STMT_UNLOCK_ATTEMPTS_SESSION_KEY, _STMT_UNLOCK_LOCKOUT_SESSION_KEY):
            data = request.session.get(skey)
            if isinstance(data, dict) and sid in data:
                data = dict(data)
                data.pop(sid, None)
                request.session[skey] = data
                changed = True
        if changed:
            request.session.modified = True
