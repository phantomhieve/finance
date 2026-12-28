"""Shared guards, queryset scoping, payload builders, and rate-limit helpers for expenses views."""
from __future__ import annotations

from collections import defaultdict
import datetime
from decimal import Decimal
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


def _is_multi_category_platform(merchant_key: str) -> bool:
    """Return True when merchant_key maps to a multi-category platform (e.g. Blinkit, Zepto, Amazon, Meesho)."""
    if not merchant_key:
        return False
    from .. import knowledge
    from ..services import _canonical_merchant_key

    keys = getattr(knowledge, 'MULTI_CATEGORY_PLATFORM_KEYS', None)
    if not keys:
        return False
    return _canonical_merchant_key(merchant_key) in keys


def _expense_payload(e, edit_tmpl=None, delete_tmpl=None, review_tmpl=None, triage_tmpl=None):
    review_reason = getattr(e, 'review_reason', '') or ''
    return {
        'id': e.pk, 'amount': str(e.amount), 'direction': e.direction, 'txn_date': e.txn_date.isoformat(),
        'merchant': e.merchant, 'merchant_key': e.merchant_key,
        'is_multi_category_platform': _is_multi_category_platform(e.merchant_key),
        'category': e.category_id or '', 'payment_source': e.payment_source_id or '',
        'member': e.member_id or '', 'notes': e.notes, 'source': e.get_source_display(),
        'category_source': e.get_category_source_display(), 'raw': e.merchant_raw,
        'subject': e.email_subject, 'flag_reasons': e.flag_reasons or [],
        'flagged': e.is_flagged and not e.flag_reviewed, 'reviewed': e.flag_reviewed,
        'review_reason': review_reason,
        'review_reason_label': e.get_review_reason_display() if review_reason else '',
        'is_upi_ambiguous': bool(getattr(e, 'is_upi_ambiguous', False)),
        'needs_triage': bool(getattr(e, 'needs_triage', False)),
        'is_refunded': e.is_refunded, 'is_fully_refunded': e.is_fully_refunded,
        'is_credit_refund': e.is_credit_refund,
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
        'triage_url': triage_tmpl.replace('0', str(e.pk)) if triage_tmpl else reverse('expense_triage', args=[e.pk]),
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


_COLLAPSE_WINDOW_DAYS = 5
_EXACT_TOLERANCE = Decimal('1.00')
_CC_FEE_TOLERANCE = Decimal('25.00')


def _is_transfer_row(e: Expense) -> bool:
    if e.category and (e.category.kind == 'TRANSFER' or e.category.name in ('Credit Card Payment', 'Transfers')):
        return True
    if e.direction == 'CREDIT' and e.merchant == 'Credit Card Bill Payment':
        return True
    if e.payment_source and e.payment_source.kind == 'CREDIT_CARD' and e.merchant == 'Credit Card Bill Payment':
        return True
    if getattr(e, 'paired_expense_id', None):
        return True
    return False


def _is_cc_payment_credit(e: Expense) -> bool:
    if e.direction != 'CREDIT':
        return False
    if e.category and e.category.name == 'Credit Card Payment':
        return True
    if e.merchant == 'Credit Card Bill Payment':
        return True
    if e.payment_source and e.payment_source.kind == 'CREDIT_CARD':
        if getattr(e, 'paired_expense_id', None):
            return True
        if e.category and e.category.kind == 'TRANSFER':
            return True
    return False


def _is_cc_bill_debit_candidate(e: Expense) -> bool:
    if e.direction != 'DEBIT':
        return False
    if e.category and e.category.name == 'Credit Card Payment':
        return True
    is_card_source = bool(e.payment_source and e.payment_source.kind == 'CREDIT_CARD')
    if is_card_source and e.channel != 'UPI':
        return False
    from .. import parsing

    checker = getattr(parsing, 'is_cc_bill_payment', None)
    if callable(checker):
        return bool(checker(e.merchant_raw, e.merchant, e.merchant_key, e.email_subject))
    return False


def _is_known_retail_debit(e: Expense) -> bool:
    if _is_cc_bill_debit_candidate(e):
        return False
    from ..parsing import brand_category

    bcat = brand_category(e.merchant_key, f'{e.merchant} {e.merchant_raw}')
    return bool(bcat and bcat not in ('Credit Card Payment', 'Transfers'))


def _can_pair_debit(d: Expense, *, is_bill_debit: bool) -> bool:
    """Prevent collapsing a transfer/CC credit onto user-confirmed SPEND or known retail debits."""
    if d.category_source == 'USER' and d.category and d.category.kind != 'TRANSFER':
        return False
    if not is_bill_debit and not _is_transfer_row(d):
        if d.category and d.category.kind == 'SPEND':
            return False
        if _is_known_retail_debit(d):
            return False
    return True


def _attach_pair_meta(debit: Expense, credit: Expense) -> None:
    if credit.payment_source and not getattr(debit, 'paired_source', None):
        debit.paired_source = credit.payment_source
    delta = credit.amount - debit.amount
    if delta > Decimal('0.00') and not getattr(debit, 'cashback_delta', None):
        debit.cashback_delta = delta


def _collapse_transfer_legs(rows: list[Expense], group, start, end, hide_investments: bool = False) -> list[Expense]:
    """Suppress redundant CREDIT legs (Leg 2) of internal transfers and credit card bill payments.

    Pass 1 honours persisted ``paired_expense`` links; Pass 2 pairs exact (±₹1) legs within ±5 days;
    Pass 3 pairs CC bill payments with cashback/reward deltas (e.g. CRED ₹1,43,858 vs ₹1,43,878);
    Pass 4 suppresses duplicate credit legs matching an already-paired debit.
    Attaches ``paired_source`` and ``cashback_delta`` onto Leg 1 for feed rendering.
    """
    credit_legs = [
        e for e in rows
        if e.direction == 'CREDIT' and (_is_transfer_row(e) or getattr(e, 'paired_expense_id', None))
    ]
    if not credit_legs:
        return rows

    row_debits = [e for e in rows if e.direction == 'DEBIT']
    row_debit_ids = {e.pk for e in row_debits}
    explicit_ids = {
        getattr(c, 'paired_expense_id', None)
        for c in credit_legs
        if getattr(c, 'paired_expense_id', None)
    } - row_debit_ids

    boundary_qs = (
        Expense.objects.filter(
            group=group,
            is_deleted=False,
            refund_of__isnull=True,
            direction='DEBIT',
            txn_date__gte=start - datetime.timedelta(days=_COLLAPSE_WINDOW_DAYS),
            txn_date__lte=end + datetime.timedelta(days=_COLLAPSE_WINDOW_DAYS),
        )
        .exclude(pk__in=row_debit_ids)
    )
    if hide_investments:
        boundary_qs = boundary_qs.exclude(category__name=INVESTMENT_CATEGORY)
    boundary_debits = list(boundary_qs.select_related('category', 'payment_source'))
    all_debits = row_debits + boundary_debits
    debits_by_pk = {d.pk: d for d in all_debits}

    missing_explicit = explicit_ids - set(debits_by_pk)
    if missing_explicit:
        extra_qs = Expense.objects.filter(
            group=group,
            is_deleted=False,
            direction='DEBIT',
            pk__in=missing_explicit,
        )
        if hide_investments:
            extra_qs = extra_qs.exclude(category__name=INVESTMENT_CATEGORY)
        for d in extra_qs.select_related('category', 'payment_source'):
            all_debits.append(d)
            debits_by_pk[d.pk] = d

    used_debits: set[int] = set()
    hidden_credits: set[int] = set()
    paired_credit_by_debit: dict[int, Expense] = {}

    # Pass 1: persisted DB pairing link (paired_expense on Leg 2 CREDIT -> Leg 1 DEBIT)
    for c in credit_legs:
        pid = getattr(c, 'paired_expense_id', None)
        if not pid:
            continue
        match_d = debits_by_pk.get(pid)
        if not match_d:
            continue
        hidden_credits.add(c.pk)
        used_debits.add(match_d.pk)
        paired_credit_by_debit.setdefault(match_d.pk, c)
        _attach_pair_meta(match_d, c)

    # Pass 2: exact / ±₹1 amount match within ±5 days
    debits_by_currency: dict[str, list[Expense]] = defaultdict(list)
    for d in all_debits:
        debits_by_currency[d.currency].append(d)

    for c in credit_legs:
        if c.pk in hidden_credits:
            continue
        is_cc = _is_cc_payment_credit(c)
        candidates = []
        for d in debits_by_currency.get(c.currency, ()):
            if d.pk in used_debits:
                continue
            if abs(d.amount - c.amount) > _EXACT_TOLERANCE:
                continue
            if abs((d.txn_date - c.txn_date).days) > _COLLAPSE_WINDOW_DAYS:
                continue
            if d.payment_source_id is not None and d.payment_source_id == c.payment_source_id:
                continue
            is_bill_debit = _is_cc_bill_debit_candidate(d)
            if (
                is_cc
                and d.payment_source
                and d.payment_source.kind == 'CREDIT_CARD'
                and not (_is_transfer_row(d) or is_bill_debit)
            ):
                continue
            if not _can_pair_debit(d, is_bill_debit=is_bill_debit):
                continue
            candidates.append(d)
        if not candidates:
            continue
        candidates.sort(key=lambda d: (
            0 if _is_cc_bill_debit_candidate(d) else 1,
            0 if _is_transfer_row(d) else 1,
            abs((d.txn_date - c.txn_date).days),
            abs(d.amount - c.amount),
            d.pk,
        ))
        match_d = candidates[0]
        used_debits.add(match_d.pk)
        hidden_credits.add(c.pk)
        paired_credit_by_debit[match_d.pk] = c
        _attach_pair_meta(match_d, c)

    # Pass 3: fuzzy CC bill payment cashback/reward delta fallback
    for c in credit_legs:
        if c.pk in hidden_credits or not _is_cc_payment_credit(c):
            continue
        cashback_cap = min(
            Decimal('500.00'),
            max(Decimal('50.00'), (c.amount * Decimal('0.05')).quantize(Decimal('0.01'))),
        )
        non_explicit_cap = min(
            Decimal('250.00'),
            (c.amount * Decimal('0.03')).quantize(Decimal('0.01')),
        )
        min_bill_debit = (c.amount * Decimal('0.80')).quantize(Decimal('0.01'))
        min_non_explicit_debit = (c.amount * Decimal('0.90')).quantize(Decimal('0.01'))
        candidates = []
        for d in debits_by_currency.get(c.currency, ()):
            if d.pk in used_debits:
                continue
            gap = abs((d.txn_date - c.txn_date).days)
            if gap > _COLLAPSE_WINDOW_DAYS:
                continue
            is_bill_debit = _is_cc_bill_debit_candidate(d)
            if (
                d.payment_source
                and d.payment_source.kind == 'CREDIT_CARD'
                and not (_is_transfer_row(d) or is_bill_debit)
            ):
                continue
            if d.payment_source_id is not None and d.payment_source_id == c.payment_source_id:
                continue
            if not _can_pair_debit(d, is_bill_debit=is_bill_debit):
                continue
            diff = c.amount - d.amount
            if is_bill_debit:
                if Decimal('0.00') < diff <= cashback_cap and d.amount >= min_bill_debit:
                    candidates.append(d)
                elif Decimal('0.00') < -diff <= _CC_FEE_TOLERANCE:
                    candidates.append(d)
            elif (
                gap <= 2
                and Decimal('0.00') < diff <= non_explicit_cap
                and d.amount >= min_non_explicit_debit
                and (_is_transfer_row(d) or d.channel in ('UPI', 'IMPS', 'NETBANKING', 'AUTO_DEBIT'))
            ):
                candidates.append(d)
        if not candidates:
            continue
        candidates.sort(key=lambda d: (
            0 if _is_cc_bill_debit_candidate(d) else 1,
            0 if _is_transfer_row(d) else 1,
            abs((d.txn_date - c.txn_date).days),
            abs(c.amount - d.amount),
            d.pk,
        ))
        match_d = candidates[0]
        used_debits.add(match_d.pk)
        hidden_credits.add(c.pk)
        paired_credit_by_debit[match_d.pk] = c
        _attach_pair_meta(match_d, c)

    # Pass 4: suppress duplicate credit legs corresponding to an already-paired debit
    for c in credit_legs:
        if c.pk in hidden_credits:
            continue
        is_cc = _is_cc_payment_credit(c)
        for debit_pk, primary_c in paired_credit_by_debit.items():
            d = debits_by_pk[debit_pk]
            if c.currency != primary_c.currency:
                continue
            if abs((c.txn_date - d.txn_date).days) > _COLLAPSE_WINDOW_DAYS:
                continue
            if abs(c.amount - primary_c.amount) > _EXACT_TOLERANCE:
                continue
            if (c.payment_source_id == primary_c.payment_source_id) or (is_cc and _is_cc_payment_credit(primary_c)):
                hidden_credits.add(c.pk)
                break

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
