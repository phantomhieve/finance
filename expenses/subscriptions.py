"""Manual subscription tracking: online alert auto-matching, 1-click linking, and cash auto-logging."""
from __future__ import annotations

import calendar
import datetime
import re
from decimal import Decimal
from typing import TYPE_CHECKING

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .analytics import INVESTMENT_CATEGORY, SUBSCRIPTION_BRANDS
from .models import Expense, ManualSubscription
from .parsing import (
    NON_SUBSCRIPTION_RETAIL_KEYS,
    _GEMINI_RETAIL_EXCLUSIONS,
    _is_google_gemini_descriptor,
    brand_category,
)

if TYPE_CHECKING:
    from tracker.models import AccountGroup


_NORM_RE = re.compile(r'[^a-z0-9@]')
_VPA_PREFIX_RE = re.compile(r'^(?:vpa|upi)[ \t·\-/:]*+', re.I)
_SUB_AUTOPAY_RE = re.compile(
    r'\b(?:auto[\s\-]?pay|auto[\s\-]?debit|e[\s\-]?mandate|mandate|standing\s+instruction|'
    r'si\s+hub|subscription|renewal|recurring|membership|plan)\b',
    re.I,
)
_TIER_CHANGE_MIN_FLOOR = Decimal('20.00')
_TIER_CHANGE_MIN_RATIO = Decimal('0.15')
_TIER_CHANGE_MAX_RATIO = Decimal('12.00')
_PARTIAL_MIN_FLOOR = Decimal('20.00')


def _norm_token(value: str | None) -> str:
    return _NORM_RE.sub('', (value or '').lower())


def _clean_keyword_token(token: str) -> str:
    cleaned = (token or '').strip()
    if not cleaned:
        return ''
    if '@' in cleaned:
        stripped = _VPA_PREFIX_RE.sub('', cleaned).strip()
        if stripped and '@' in stripped:
            return stripped
    return cleaned


def _split_keywords(keyword: str | None) -> list[str]:
    """Split comma/semicolon-separated match keywords into normalized candidate tokens."""
    if not keyword:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for part in re.split(r'[,;]', keyword):
        raw = part.strip()
        if len(raw) < 3:
            continue
        cleaned = _clean_keyword_token(raw)
        for cand in (cleaned, raw):
            low = cand.lower()
            if len(low) >= 3 and low not in seen:
                seen.add(low)
                out.append(cand)
    return out


def _has_vpa_keyword(keyword: str | None) -> bool:
    return '@' in (keyword or '')


def _keyword_matches(keyword: str, expense: Expense) -> bool:
    tokens = _split_keywords(keyword)
    if not tokens:
        return False
    haystacks = [
        expense.merchant or '',
        expense.merchant_raw or '',
        expense.merchant_key or '',
        expense.email_subject or '',
        expense.notes or '',
    ]
    hay_lower = [raw.lower() for raw in haystacks]
    hay_norm = [_norm_token(raw) for raw in haystacks]
    for tok in tokens:
        kw = tok.lower()
        kw_norm = _norm_token(kw)
        for low, norm in zip(hay_lower, hay_norm):
            if kw in low:
                return True
            if kw_norm and len(kw_norm) >= 3 and kw_norm in norm:
                return True
    return False


def append_learned_keyword(sub: ManualSubscription, expense: Expense, *, promote_online: bool = False) -> bool:
    """Learn an expense's VPA or merchant into sub.match_keyword (supports comma-separated multi-VPAs)."""
    raw = (expense.merchant or '').strip()
    candidate_kw = _clean_keyword_token(raw)
    if not candidate_kw or candidate_kw.lower() in ('unknown merchant', 'unknown payee'):
        return False
    if len(candidate_kw) < 3:
        return False

    existing_tokens = _split_keywords(sub.match_keyword)
    cand_low = candidate_kw.lower()
    cand_norm = _norm_token(candidate_kw)
    for tok in existing_tokens:
        if tok.lower() == cand_low or (cand_norm and _norm_token(tok) == cand_norm):
            return False

    if not (sub.match_keyword or '').strip():
        new_kw = candidate_kw[:120]
    else:
        combined = f'{sub.match_keyword.strip()}, {candidate_kw}'
        if len(combined) > 120:
            return False
        new_kw = combined

    sub.match_keyword = new_kw
    update_fields = ['match_keyword', 'updated_at']
    if promote_online and sub.payment_mode != 'ONLINE':
        sub.payment_mode = 'ONLINE'
        sub.auto_log = False
        update_fields.extend(['payment_mode', 'auto_log'])
    sub.save(update_fields=update_fields)
    return True


def _amount_within_tolerance(exp_amount: Decimal, sub_amount: Decimal, has_vpa: bool = False) -> bool:
    if sub_amount <= 0 or exp_amount <= 0:
        return False
    ratio = Decimal('0.25') if has_vpa else Decimal('0.15')
    tol = max(Decimal('50.00'), (sub_amount * ratio).quantize(Decimal('0.01')))
    return abs(exp_amount - sub_amount) <= tol


def _tier_change_amount_ok(exp_amount: Decimal, sub_amount: Decimal) -> bool:
    """Bounded tier-change window (e.g. ₹1,800 -> ₹6,000 or monthly -> annual) rejecting ₹1-₹2 mandate tests."""
    if sub_amount <= 0 or exp_amount <= 0:
        return False
    floor = max(_TIER_CHANGE_MIN_FLOOR, (sub_amount * _TIER_CHANGE_MIN_RATIO).quantize(Decimal('0.01')))
    ceiling = (sub_amount * _TIER_CHANGE_MAX_RATIO).quantize(Decimal('0.01'))
    return floor <= exp_amount <= ceiling


def _conflicts_with_subscription_rule(sub: ManualSubscription, expense: Expense) -> bool:
    """Return True when a non-VPA Subscriptions rule must NOT hijack a known retail/non-subscription expense."""
    kw = (sub.match_keyword or '').strip()
    if '@' in kw:
        return False

    sub_is_subscriptions = bool(
        sub.category_id and sub.category and sub.category.name == 'Subscriptions'
    )
    kw_low = kw.lower()
    name_low = (sub.name or '').strip().lower()
    is_gemini_rule = ('gemini' in kw_low) or ('gemini' in name_low)
    if not (sub_is_subscriptions or is_gemini_rule):
        return False

    mkey = (expense.merchant_key or '').strip().upper()
    if mkey and mkey in NON_SUBSCRIPTION_RETAIL_KEYS:
        return True

    raw_combined = f'{expense.merchant or ""} {expense.merchant_raw or ""}'
    if is_gemini_rule and mkey != 'GOOGLEGEMINI':
        words = set(re.findall(r'[A-Z0-9]+', raw_combined.upper()))
        if words & _GEMINI_RETAIL_EXCLUSIONS:
            return True
        if 'GEMINI' in words and not _is_google_gemini_descriptor(mkey, words):
            return True

    if mkey not in SUBSCRIPTION_BRANDS:
        if (
            expense.category_id
            and expense.category
            and expense.category.name not in ('Subscriptions', 'Transfers', '')
        ):
            return True
        inferred_cat = brand_category(mkey, raw_combined)
        if inferred_cat and inferred_cat != 'Subscriptions':
            return True

    return False


def _is_eligible_for_tier_change_match(sub: ManualSubscription, expense: Expense) -> bool:
    """Guard Pass-2 variable-tier auto-matching so multi-purpose retail stores never falsely link."""
    if _conflicts_with_subscription_rule(sub, expense):
        return False
    mkey = (expense.merchant_key or '').strip().upper()
    if mkey and mkey in NON_SUBSCRIPTION_RETAIL_KEYS:
        return False
    kw = (sub.match_keyword or '').strip()
    if '@' in kw:
        return True
    if mkey and mkey in SUBSCRIPTION_BRANDS:
        return True
    if expense.category_id and expense.category and expense.category.name == 'Subscriptions':
        return True
    signal_text = f'{expense.merchant_raw or ""} {expense.email_subject or ""}'
    if expense.channel == 'AUTO_DEBIT' or _SUB_AUTOPAY_RE.search(signal_text):
        return True
    if (
        sub.category_id
        and sub.category
        and sub.category.name == 'Subscriptions'
        and len(_norm_token(kw)) >= 4
    ):
        return True
    return False


def _placeholder_dedupe_key(sub_pk: int, year: int, month: int) -> str:
    return f'msub:{sub_pk}:{year:04d}-{month:02d}'


def subscription_month_progress(
    sub: ManualSubscription,
    year: int,
    month: int,
    *,
    linked_expenses: list[Expense] | None = None,
    hide_investments: bool = False,
) -> dict:
    """Compute cumulative monthly payment progress for a ManualSubscription (supports partial & mixed payments)."""
    dkey = _placeholder_dedupe_key(sub.pk, year, month)
    if linked_expenses is None:
        qs = (
            Expense.objects.filter(group_id=sub.group_id, is_deleted=False, direction='DEBIT')
            .filter(
                (Q(manual_subscription_id=sub.pk) & Q(txn_date__year=year, txn_date__month=month))
                | Q(dedupe_key=dkey)
            )
            .select_related('category', 'payment_source')
            .order_by('txn_date', 'id')
        )
        if hide_investments:
            qs = qs.exclude(category__name=INVESTMENT_CATEGORY)
        rows = list(qs)
    else:
        rows = [
            e for e in linked_expenses
            if not e.is_deleted
            and e.direction == 'DEBIT'
            and (
                (e.manual_subscription_id == sub.pk and e.txn_date.year == year and e.txn_date.month == month)
                or e.dedupe_key == dkey
            )
        ]

    zero = Decimal('0.00')
    paid_total = zero
    online_total = zero
    manual_total = zero
    placeholder: Expense | None = None
    for exp in rows:
        net = max(zero, exp.net_amount)
        paid_total += net
        if exp.source == 'MANUAL':
            manual_total += net
            if exp.dedupe_key == dkey:
                placeholder = exp
        else:
            online_total += net

    remaining = max(zero, sub.amount - paid_total)
    progress_pct = min(100, int((paid_total / sub.amount) * 100)) if sub.amount > zero and paid_total > zero else 0

    if not rows:
        status = 'PENDING'
    elif remaining > zero:
        status = 'PARTIAL'
    elif online_total > zero and manual_total > zero:
        status = 'MIXED'
    elif online_total > zero:
        status = 'ONLINE'
    else:
        status = 'CASH'

    return {
        'paid_total': paid_total,
        'online_total': online_total,
        'manual_total': manual_total,
        'payment_count': len(rows),
        'remaining': remaining,
        'progress_pct': progress_pct,
        'status': status,
        'has_manual_placeholder': placeholder is not None,
        'placeholder': placeholder,
        'linked_expenses': rows,
    }


def reconcile_manual_placeholder_for_month(
    sub: ManualSubscription,
    year: int,
    month: int,
    *,
    trigger_expense: Expense | None = None,
) -> str:
    """Adjust or remove a month's manual cash placeholder once real online/linked payments cover it.

    Returns ``'removed'``, ``'adjusted'``, or ``'none'``.
    """
    dkey = _placeholder_dedupe_key(sub.pk, year, month)
    placeholder_qs = Expense.objects.filter(
        group_id=sub.group_id,
        dedupe_key=dkey,
        source='MANUAL',
        is_deleted=False,
    )
    if trigger_expense is not None and trigger_expense.pk:
        placeholder_qs = placeholder_qs.exclude(pk=trigger_expense.pk)
    placeholder = placeholder_qs.first()
    if placeholder is None:
        return 'none'

    other_rows = list(
        Expense.objects.filter(
            group_id=sub.group_id,
            manual_subscription_id=sub.pk,
            txn_date__year=year,
            txn_date__month=month,
            is_deleted=False,
            direction='DEBIT',
        ).exclude(pk=placeholder.pk)
    )
    other_paid = sum((max(Decimal('0.00'), e.net_amount) for e in other_rows), Decimal('0.00'))
    if other_paid <= Decimal('0.00'):
        return 'none'

    new_remaining = (sub.amount - other_paid).quantize(Decimal('0.01'))
    if new_remaining <= Decimal('0.00'):
        placeholder.delete()
        return 'removed'

    if new_remaining < placeholder.amount:
        from .cash_park import trim_cash_park_allocations_to

        with transaction.atomic():
            placeholder.amount = new_remaining
            note_hint = f'Adjusted cash balance after ₹{other_paid:,.0f} paid separately'
            if not (placeholder.notes or '').strip() or placeholder.notes.startswith('Adjusted cash balance after'):
                placeholder.notes = note_hint[:255]
            placeholder.save(update_fields=['amount', 'notes', 'updated_at'])
            trim_cash_park_allocations_to(placeholder, placeholder.net_amount)
        return 'adjusted'
    return 'none'


def log_manual_subscription_expense(
    sub: ManualSubscription,
    user,
    year: int,
    month: int,
    *,
    amount: Decimal | None = None,
    notes: str = '',
    txn_date: datetime.date | None = None,
    auto: bool = False,
) -> tuple[Expense, bool]:
    """Log a full, remaining-balance, or custom partial manual payment for a ManualSubscription.

    - When ``amount`` is None and no payments exist yet: idempotently creates/restores the
      canonical monthly entry (``dedupe_key='msub:<id>:YYYY-MM'``).
    - When ``amount`` is None and partial payments exist (``0 < paid < sub.amount``) and
      ``auto=False``: logs the exact remaining balance as a second manual installment.
    - When ``amount`` is explicitly provided (> 0): logs that exact partial/custom amount so
      multi-installment cash/hybrid payments (e.g. ₹500 partial + ₹2,500 balance) are tracked.
    """
    from .ingestion import manual_merchant

    dkey = _placeholder_dedupe_key(sub.pk, year, month)
    prog = subscription_month_progress(sub, year, month)
    last_day = calendar.monthrange(year, month)[1]
    today = timezone.localdate()

    def _default_date() -> datetime.date:
        if txn_date is not None:
            return txn_date
        if (amount is not None or prog['payment_count'] > 0) and (year, month) == (today.year, today.month):
            return today
        return datetime.date(year, month, min(max(1, sub.billing_day or 1), last_day))

    if amount is None:
        if prog['payment_count'] > 0:
            if auto or prog['remaining'] <= Decimal('0.00'):
                return prog['linked_expenses'][0], False
            # User clicked "Log Remaining" on a partially paid month
            log_amount = prog['remaining']
            use_dkey = ''
            effective_notes = (notes or '').strip() or f'Remaining balance for {sub.name}'
        else:
            existing = Expense.objects.filter(group=sub.group, dedupe_key=dkey).first()
            if existing:
                if existing.is_deleted or existing.manual_subscription_id != sub.pk:
                    existing.is_deleted = False
                    existing.amount = sub.amount
                    existing.category = sub.category
                    existing.manual_subscription = sub
                    if notes.strip():
                        existing.notes = notes.strip()[:255]
                    existing.save(update_fields=['is_deleted', 'amount', 'category', 'manual_subscription', 'notes', 'updated_at'])
                    return existing, True
                return existing, False
            log_amount = sub.amount
            use_dkey = dkey
            effective_notes = (notes or '').strip() or sub.notes
    else:
        log_amount = Decimal(str(amount)).quantize(Decimal('0.01'))
        if log_amount <= Decimal('0.00'):
            raise ValueError('Payment amount must be greater than zero.')
        is_full_first = (
            prog['payment_count'] == 0
            and log_amount >= sub.amount
            and not Expense.objects.filter(group=sub.group, dedupe_key=dkey).exists()
        )
        use_dkey = dkey if is_full_first else ''
        default_note = (
            f'Partial payment ({log_amount:,.0f} of {sub.amount:,.0f})'
            if log_amount < sub.amount
            else sub.notes
        )
        effective_notes = (notes or '').strip() or default_note

    expense = Expense(
        group=sub.group,
        amount=log_amount,
        direction='DEBIT',
        txn_date=_default_date(),
        merchant=sub.name,
        category=sub.category,
        category_source='USER' if sub.category else 'NONE',
        category_confidence=1.0 if sub.category else None,
        payment_source=sub.payment_source,
        notes=effective_notes[:255],
        source='MANUAL',
        dedupe_key=use_dkey,
        manual_subscription=sub,
        member=user,
        created_by=user,
    )
    manual_merchant(expense)
    expense.save()
    return expense, True


def link_expense_to_subscription(
    sub: ManualSubscription,
    expense: Expense,
    *,
    learn_keyword: bool = False,
    adjust_placeholder: bool = True,
) -> Expense:
    """Link an existing DEBIT Expense to a ManualSubscription (supports full, replacement, and partial payments)."""
    y, m = expense.txn_date.year, expense.txn_date.month
    placeholder_action = 'none'
    with transaction.atomic():
        expense.manual_subscription = sub
        update_fields = ['manual_subscription', 'updated_at']
        if expense.review_reason:
            expense.review_reason = ''
            update_fields.append('review_reason')
        if sub.category_id:
            expense.category = sub.category
            expense.category_source = 'USER'
            expense.category_confidence = 1.0
            update_fields.extend(['category', 'category_source', 'category_confidence'])
        expense.save(update_fields=update_fields)

        if adjust_placeholder and expense.source != 'MANUAL':
            placeholder_action = reconcile_manual_placeholder_for_month(
                sub, y, m, trigger_expense=expense,
            )

        if learn_keyword:
            promote_online = expense.source != 'MANUAL' and expense.amount >= sub.amount
            append_learned_keyword(sub, expense, promote_online=promote_online)

    expense._placeholder_action = placeholder_action
    return expense


def unlink_expense_from_subscription(expense: Expense) -> Expense:
    """Remove the ManualSubscription link from an Expense without deleting the transaction."""
    if expense.manual_subscription_id is not None:
        expense.manual_subscription = None
        expense.save(update_fields=['manual_subscription', 'updated_at'])
    return expense


def _is_partial_installment_eligible(sub: ManualSubscription, expense: Expense, remaining: Decimal) -> bool:
    """Return True when a keyword-matched online debit looks like a valid partial payment toward `sub`."""
    if remaining <= Decimal('0.00') or expense.amount < _PARTIAL_MIN_FLOOR:
        return False
    if _conflicts_with_subscription_rule(sub, expense):
        return False
    mkey = (expense.merchant_key or '').strip().upper()
    if mkey and mkey in NON_SUBSCRIPTION_RETAIL_KEYS:
        return False
    # Cap partial installment at remaining + modest tolerance (handles small bonus / rounding)
    tol = max(Decimal('50.00'), (sub.amount * Decimal('0.15')).quantize(Decimal('0.01')))
    if expense.amount > remaining + tol:
        return False
    # Partial matching requires a VPA (@) match or a non-generic household/service subscription
    if _has_vpa_keyword(sub.match_keyword):
        return True
    sub_cat_name = sub.category.name if sub.category_id and sub.category else ''
    return sub_cat_name in ('Househelp', 'Bills & Utilities', 'Kids') and len(_norm_token(sub.match_keyword)) >= 4


def match_expense_to_subscription(
    expense: Expense,
    subs: list[ManualSubscription] | None = None,
    *,
    hide_investments: bool = False,
    linked_months: set[tuple[int, int, int]] | None = None,
    month_real_paid: dict[tuple[int, int, int], Decimal] | None = None,
) -> ManualSubscription | None:
    """Match a newly ingested DEBIT expense to an active ManualSubscription via match_keyword.

    Supports:
    - Superseding a previously logged manual cash placeholder (e.g. logged ₹750 cash then paid ₹750 UPI)
    - Partial / multi-installment payments (e.g. ₹500 partial UPI + ₹2,500 later toward ₹3,000 Maid)
    - Variable-tier plan changes (e.g. Gemini ₹1,800 -> ₹6,000)
    """
    if (
        expense.is_deleted
        or expense.direction != 'DEBIT'
        or expense.manual_subscription_id
        or expense.is_cash_park
        or expense.channel == 'ATM'
    ):
        return None
    is_inv_expense = bool(expense.category_id and expense.category and expense.category.name == INVESTMENT_CATEGORY)
    if hide_investments and is_inv_expense:
        return None
    if subs is None:
        subs_qs = (
            ManualSubscription.objects.filter(group_id=expense.group_id, is_active=True)
            .exclude(match_keyword='')
            .select_related('category')
        )
        if hide_investments:
            subs_qs = subs_qs.exclude(category__name=INVESTMENT_CATEGORY)
        subs = list(subs_qs)
    if not subs:
        return None

    y, m = expense.txn_date.year, expense.txn_date.month

    def _real_paid_for_month(sub_obj: ManualSubscription) -> Decimal:
        key = (sub_obj.pk, y, m)
        if month_real_paid is not None:
            return month_real_paid.get(key, Decimal('0.00'))
        if linked_months is not None and key in linked_months:
            return sub_obj.amount
        dkey = _placeholder_dedupe_key(sub_obj.pk, y, m)
        existing_qs = Expense.objects.filter(
            group_id=expense.group_id,
            manual_subscription=sub_obj,
            txn_date__year=y,
            txn_date__month=m,
            is_deleted=False,
            direction='DEBIT',
        )
        if expense.pk:
            existing_qs = existing_qs.exclude(pk=expense.pk)
        total = Decimal('0.00')
        for src, dk, amt, ref in existing_qs.values_list('source', 'dedupe_key', 'amount', 'refunded_amount'):
            # A manual placeholder (msub:<id>:YYYY-MM) may be superseded/adjusted by real online payments!
            if expense.source != 'MANUAL' and src == 'MANUAL' and dk == dkey:
                continue
            total += max(Decimal('0.00'), (amt or Decimal('0.00')) - (ref or Decimal('0.00')))
        return total

    def _bind(sub_obj: ManualSubscription) -> ManualSubscription:
        expense.manual_subscription = sub_obj
        key = (sub_obj.pk, y, m)
        if month_real_paid is not None:
            month_real_paid[key] = month_real_paid.get(key, Decimal('0.00')) + max(Decimal('0.00'), expense.net_amount)
        if linked_months is not None and (
            month_real_paid is None or month_real_paid.get(key, Decimal('0.00')) >= sub_obj.amount
        ):
            linked_months.add(key)
        if expense.review_reason:
            expense.review_reason = ''
        if sub_obj.category_id and expense.category_source not in ('USER', 'MATCH'):
            expense.category = sub_obj.category
            expense.category_source = 'RULE'
            expense.category_confidence = 1.0
        return sub_obj

    eligible_subs: list[ManualSubscription] = []
    for sub in subs:
        if not sub.match_keyword or not sub.due_in_month(y, m):
            continue
        sub_is_inv = bool(sub.category_id and sub.category and sub.category.name == INVESTMENT_CATEGORY)
        if is_inv_expense and not sub_is_inv:
            continue
        if hide_investments and sub_is_inv:
            continue
        if not _keyword_matches(sub.match_keyword, expense):
            continue
        if _conflicts_with_subscription_rule(sub, expense):
            continue
        eligible_subs.append(sub)

    if not eligible_subs:
        return None

    # Pass 1: exact / tight tolerance (±15% or ±25% for VPA) — allowed even if a manual placeholder exists
    for sub in eligible_subs:
        if not _amount_within_tolerance(expense.amount, sub.amount, has_vpa=_has_vpa_keyword(sub.match_keyword)):
            continue
        if _real_paid_for_month(sub) > Decimal('0.00'):
            continue
        return _bind(sub)

    # Pass 1b: partial or remaining-balance installment for a keyword/VPA-matched subscription
    for sub in eligible_subs:
        paid_so_far = _real_paid_for_month(sub)
        remaining = sub.amount - paid_so_far
        if not _is_partial_installment_eligible(sub, expense, remaining):
            continue
        return _bind(sub)

    # Pass 2: variable-tier plan change (e.g. ₹1,800 -> ₹6,000) for unambiguous subscription keywords/VPAs
    for sub in eligible_subs:
        if not _is_eligible_for_tier_change_match(sub, expense):
            continue
        if not _tier_change_amount_ok(expense.amount, sub.amount):
            continue
        if _real_paid_for_month(sub) > Decimal('0.00'):
            continue
        return _bind(sub)

    return None


def reconcile_manual_subscriptions(
    group: AccountGroup,
    since: datetime.date | None = None,
    *,
    hide_investments: bool = False,
) -> int:
    """Back-link unlinked DEBIT expenses in `group` matching active ManualSubscription keywords."""
    subs_qs = (
        ManualSubscription.objects.filter(group=group, is_active=True)
        .exclude(match_keyword='')
        .select_related('category')
    )
    if hide_investments:
        subs_qs = subs_qs.exclude(category__name=INVESTMENT_CATEGORY)
    subs = list(subs_qs)
    if not subs:
        return 0
    cutoff = since or (timezone.localdate() - datetime.timedelta(days=45))
    cand_qs = (
        Expense.objects.filter(
            group=group,
            is_deleted=False,
            direction='DEBIT',
            is_cash_park=False,
            manual_subscription__isnull=True,
            txn_date__gte=cutoff,
        )
        .exclude(channel='ATM')
        .select_related('category')
        .order_by('txn_date', 'id')
    )
    if hide_investments:
        cand_qs = cand_qs.exclude(category__name=INVESTMENT_CATEGORY)
    candidates = list(cand_qs)
    if not candidates:
        return 0

    sub_ids = [s.pk for s in subs]
    sub_by_id = {s.pk: s for s in subs}
    month_real_paid: dict[tuple[int, int, int], Decimal] = {}
    for m_id, dt, src, dkey, amt, ref in Expense.objects.filter(
        group=group,
        is_deleted=False,
        direction='DEBIT',
        manual_subscription_id__in=sub_ids,
        txn_date__gte=cutoff.replace(day=1),
    ).values_list('manual_subscription_id', 'txn_date', 'source', 'dedupe_key', 'amount', 'refunded_amount'):
        if src == 'MANUAL' and dkey == _placeholder_dedupe_key(m_id, dt.year, dt.month):
            continue
        k = (m_id, dt.year, dt.month)
        month_real_paid[k] = month_real_paid.get(k, Decimal('0.00')) + max(
            Decimal('0.00'), (amt or Decimal('0.00')) - (ref or Decimal('0.00'))
        )

    now = timezone.now()
    to_update: list[Expense] = []
    touched_months: set[tuple[int, int, int]] = set()
    for exp in candidates:
        sub = match_expense_to_subscription(
            exp, subs=subs, hide_investments=hide_investments, month_real_paid=month_real_paid,
        )
        if sub:
            exp.updated_at = now
            to_update.append(exp)
            if exp.source != 'MANUAL':
                touched_months.add((sub.pk, exp.txn_date.year, exp.txn_date.month))
    if to_update:
        Expense.objects.bulk_update(
            to_update,
            ['manual_subscription', 'category', 'category_source', 'category_confidence', 'review_reason', 'updated_at'],
        )
        for sub_pk, y, m in touched_months:
            reconcile_manual_placeholder_for_month(sub_by_id[sub_pk], y, m)
    return len(to_update)


def auto_log_due_subscriptions(
    group: AccountGroup | None = None,
    today: datetime.date | None = None,
) -> int:
    """Automatically log active CASH subscriptions with auto_log=True once their billing_day arrives."""
    today = today or timezone.localdate()
    qs = ManualSubscription.objects.filter(
        is_active=True, payment_mode='CASH', auto_log=True,
    ).select_related('group', 'category', 'payment_source', 'created_by')
    if group is not None:
        qs = qs.filter(group=group)

    last_day = calendar.monthrange(today.year, today.month)[1]
    logged = 0
    for sub in qs:
        if not sub.due_in_month(today.year, today.month):
            continue
        due_day = min(max(1, sub.billing_day or 1), last_day)
        if today.day < due_day:
            continue
        _, created = log_manual_subscription_expense(
            sub, sub.created_by, today.year, today.month, auto=True,
        )
        if created:
            logged += 1
    return logged


def find_link_candidates(
    sub: ManualSubscription,
    year: int,
    month: int,
    *,
    month_expenses: list[Expense] | None = None,
    remaining_amount: Decimal | None = None,
    strict_only: bool = False,
    hide_investments: bool = False,
) -> list[Expense]:
    """Find up to 3 unlinked online DEBIT expenses in (year, month) that look like a payment for `sub`.

    Matches against both full plan amount and remaining balance (for partial/multi-installment bills).
    When ``strict_only=True`` (used for replacing an existing manual cash placeholder), requires either
    a keyword/name hit or an exact (±₹1) amount match.
    """
    if month_expenses is None:
        qs = (
            Expense.objects.filter(
                group_id=sub.group_id,
                is_deleted=False,
                direction='DEBIT',
                is_cash_park=False,
                manual_subscription__isnull=True,
                txn_date__year=year,
                txn_date__month=month,
            )
            .exclude(channel='ATM')
            .exclude(dedupe_key__startswith='msub:')
            .select_related('category', 'payment_source')
        )
        if hide_investments:
            qs = qs.exclude(category__name=INVESTMENT_CATEGORY)
        month_expenses = list(qs)

    target_amt = (
        remaining_amount
        if (remaining_amount is not None and remaining_amount > Decimal('0.00'))
        else sub.amount
    )
    scored: list[tuple[int, Decimal, Expense]] = []
    kw = (sub.match_keyword or '').strip()
    has_vpa = _has_vpa_keyword(kw)
    name_low = sub.name.strip().lower()
    sub_cat_name = sub.category.name if sub.category_id and sub.category else ''
    for exp in month_expenses:
        if (
            exp.manual_subscription_id is not None
            or exp.source == 'MANUAL'
            or exp.is_cash_park
            or exp.channel == 'ATM'
        ):
            continue
        if _conflicts_with_subscription_rule(sub, exp):
            continue
        diff_target = abs(exp.amount - target_amt)
        diff_full = abs(exp.amount - sub.amount)
        amt_diff = min(diff_target, diff_full)
        exact_amt = diff_target <= Decimal('1.00') or diff_full <= Decimal('1.00')
        close_amt = (
            _amount_within_tolerance(exp.amount, target_amt, has_vpa=has_vpa)
            or _amount_within_tolerance(exp.amount, sub.amount, has_vpa=has_vpa)
        )
        kw_hit = bool(kw and _keyword_matches(kw, exp))
        name_hit = bool(len(name_low) >= 3 and (
            name_low in (exp.merchant or '').lower() or name_low in (exp.notes or '').lower()
        ))

        if kw_hit and close_amt:
            scored.append((0, amt_diff, exp))
        elif exact_amt:
            scored.append((1, amt_diff, exp))
        elif kw_hit and _PARTIAL_MIN_FLOOR <= exp.amount < target_amt:
            scored.append((2, target_amt - exp.amount, exp))
        elif name_hit and close_amt:
            scored.append((3, amt_diff, exp))
        elif (kw_hit or name_hit) and exp.amount >= _TIER_CHANGE_MIN_FLOOR:
            scored.append((4, amt_diff, exp))
        elif (
            not strict_only
            and sub_cat_name == 'Househelp'
            and exp.channel == 'UPI'
            and Decimal('100.00') <= exp.amount < target_amt
            and (exp.amount % Decimal('50.00') == Decimal('0.00'))
            and (
                exp.review_reason == 'UPI_AMBIGUOUS'
                or (exp.category_id and exp.category_id == sub.category_id)
                or exp.category_id is None
            )
        ):
            scored.append((5, target_amt - exp.amount, exp))
    scored.sort(key=lambda t: (t[0], t[1], -t[2].txn_date.toordinal()))
    return [t[2] for t in scored[:3]]


def pending_subscriptions_for_month(
    group: AccountGroup,
    year: int,
    month: int,
    *,
    hide_investments: bool = False,
    active_subs: list[ManualSubscription] | None = None,
    linked_rows: list[Expense] | None = None,
    month_debits: list[Expense] | None = None,
) -> list[dict]:
    """Return active ManualSubscriptions due in (year, month) needing payment, partial balance, or online replacement."""
    if active_subs is None:
        subs_qs = ManualSubscription.objects.filter(group=group, is_active=True).select_related('category', 'payment_source')
        if hide_investments:
            subs_qs = subs_qs.exclude(category__name=INVESTMENT_CATEGORY)
        subs_all = list(subs_qs)
    else:
        subs_all = [
            s for s in active_subs
            if s.is_active
            and (not hide_investments or not (s.category_id and s.category and s.category.name == INVESTMENT_CATEGORY))
        ]
    subs = [s for s in subs_all if s.due_in_month(year, month)]
    if not subs:
        return []

    sub_pks = [s.pk for s in subs]
    sub_dkeys = [_placeholder_dedupe_key(s.pk, year, month) for s in subs]
    if linked_rows is None:
        linked_rows = list(
            Expense.objects.filter(group=group, is_deleted=False, direction='DEBIT')
            .filter(
                (Q(manual_subscription_id__in=sub_pks) & Q(txn_date__year=year, txn_date__month=month))
                | Q(dedupe_key__in=sub_dkeys)
            )
            .select_related('category', 'payment_source')
            .order_by('txn_date', 'id')
        )
    if hide_investments:
        linked_rows = [e for e in linked_rows if not (e.category and e.category.name == INVESTMENT_CATEGORY)]

    if month_debits is None:
        month_qs = (
            Expense.objects.filter(
                group=group,
                is_deleted=False,
                direction='DEBIT',
                is_cash_park=False,
                manual_subscription__isnull=True,
                txn_date__year=year,
                txn_date__month=month,
            )
            .exclude(source='MANUAL')
            .exclude(channel='ATM')
            .select_related('category', 'payment_source')
        )
        if hide_investments:
            month_qs = month_qs.exclude(category__name=INVESTMENT_CATEGORY)
        month_expenses = list(month_qs)
    else:
        month_expenses = [
            e for e in month_debits
            if not e.is_deleted
            and e.direction == 'DEBIT'
            and e.source != 'MANUAL'
            and not e.is_cash_park
            and e.channel != 'ATM'
            and e.manual_subscription_id is None
            and e.txn_date.year == year
            and e.txn_date.month == month
            and (not hide_investments or not (e.category and e.category.name == INVESTMENT_CATEGORY))
        ]

    out = []
    for sub in subs:
        prog = subscription_month_progress(
            sub, year, month, linked_expenses=linked_rows, hide_investments=hide_investments,
        )
        if prog['status'] in ('PENDING', 'PARTIAL'):
            cands = find_link_candidates(
                sub,
                year,
                month,
                month_expenses=month_expenses,
                remaining_amount=prog['remaining'],
                hide_investments=hide_investments,
            )
            out.append({
                'sub': sub,
                'candidates': cands,
                'paid_total': prog['paid_total'],
                'remaining': prog['remaining'],
                'progress_pct': prog['progress_pct'],
                'payment_count': prog['payment_count'],
                'status': prog['status'],
                'has_manual_placeholder': prog['has_manual_placeholder'],
                'has_online_replacement': False,
                'linked_expenses': prog['linked_expenses'],
            })
        elif prog['status'] == 'CASH' and prog['has_manual_placeholder']:
            # Surface a 1-click replacement prompt if a real online payment matches this month's manual cash entry
            replace_cands = find_link_candidates(
                sub,
                year,
                month,
                month_expenses=month_expenses,
                remaining_amount=sub.amount,
                strict_only=True,
                hide_investments=hide_investments,
            )
            if replace_cands:
                out.append({
                    'sub': sub,
                    'candidates': replace_cands,
                    'paid_total': prog['paid_total'],
                    'remaining': prog['remaining'],
                    'progress_pct': prog['progress_pct'],
                    'payment_count': prog['payment_count'],
                    'status': prog['status'],
                    'has_manual_placeholder': True,
                    'has_online_replacement': True,
                    'linked_expenses': prog['linked_expenses'],
                })
    return out


def suggest_subscriptions_for_expenses(
    group: AccountGroup,
    expenses: list[Expense],
    *,
    hide_investments: bool = False,
    active_subs: list[ManualSubscription] | None = None,
    linked_rows: list[Expense] | None = None,
) -> dict[int, dict]:
    """Batched 1-click ManualSubscription suggestion map for unlinked online DEBIT ledger rows.

    Returns ``{expense.pk: {'sub': sub, 'replaces_manual': bool, 'is_partial': bool,
    'paid_total': Decimal, 'remaining': Decimal}}``.
    """
    candidates = [
        e for e in expenses
        if not e.is_deleted
        and e.direction == 'DEBIT'
        and e.source != 'MANUAL'
        and not e.is_cash_park
        and e.channel != 'ATM'
        and e.manual_subscription_id is None
        and (
            e.review_reason in ('UPI_AMBIGUOUS', 'RULE_CONFLICT', 'LOW_CONFIDENCE')
            or e.category_id is None
        )
    ]
    if not candidates:
        return {}

    if active_subs is None:
        subs_qs = ManualSubscription.objects.filter(group=group, is_active=True).select_related('category')
        if hide_investments:
            subs_qs = subs_qs.exclude(category__name=INVESTMENT_CATEGORY)
        subs = list(subs_qs)
    else:
        subs = [
            s for s in active_subs
            if s.is_active
            and (not hide_investments or not (s.category_id and s.category and s.category.name == INVESTMENT_CATEGORY))
        ]
    if not subs:
        return {}

    months = {(e.txn_date.year, e.txn_date.month) for e in candidates}
    if linked_rows is None:
        sub_pks = [s.pk for s in subs]
        sub_dkeys = [_placeholder_dedupe_key(s.pk, y, m) for s in subs for (y, m) in months]
        date_q = Q()
        for y, m in months:
            date_q |= Q(txn_date__year=y, txn_date__month=m)
        linked_rows = list(
            Expense.objects.filter(group=group, is_deleted=False, direction='DEBIT')
            .filter((Q(manual_subscription_id__in=sub_pks) & date_q) | Q(dedupe_key__in=sub_dkeys))
            .select_related('category')
        )
    if hide_investments:
        linked_rows = [e for e in linked_rows if not (e.category and e.category.name == INVESTMENT_CATEGORY)]

    prog_cache: dict[tuple[int, int, int], dict] = {}
    for s in subs:
        for (y, m) in months:
            if s.due_in_month(y, m):
                prog_cache[(s.pk, y, m)] = subscription_month_progress(
                    s, y, m, linked_expenses=linked_rows, hide_investments=hide_investments,
                )

    suggestions: dict[int, dict] = {}
    for exp in candidates:
        y, m = exp.txn_date.year, exp.txn_date.month
        best: tuple[int, Decimal, ManualSubscription, dict] | None = None
        for sub in subs:
            prog = prog_cache.get((sub.pk, y, m))
            if not prog:
                continue
            replaces_manual = bool(prog['has_manual_placeholder'] and prog['online_total'] == Decimal('0.00'))
            if prog['status'] in ('ONLINE', 'MIXED') or (prog['status'] == 'CASH' and not replaces_manual):
                continue
            if _conflicts_with_subscription_rule(sub, exp):
                continue
            target_amt = sub.amount if replaces_manual else (prog['remaining'] if prog['remaining'] > Decimal('0.00') else sub.amount)
            kw_hit = bool(sub.match_keyword and _keyword_matches(sub.match_keyword, exp))
            exact_amt = abs(exp.amount - target_amt) <= Decimal('1.00') or abs(exp.amount - sub.amount) <= Decimal('1.00')
            close_amt = _amount_within_tolerance(exp.amount, target_amt, has_vpa=_has_vpa_keyword(sub.match_keyword))
            rank: int | None = None
            if kw_hit and close_amt:
                rank = 0
            elif kw_hit and _PARTIAL_MIN_FLOOR <= exp.amount < target_amt:
                rank = 1
            elif exact_amt:
                rank = 2
            if rank is None:
                continue
            diff = abs(exp.amount - target_amt)
            if best is None or (rank, diff) < (best[0], best[1]):
                best = (rank, diff, sub, prog)

        if best is not None:
            _, _, sub, prog = best
            replaces_manual = bool(prog['has_manual_placeholder'] and prog['online_total'] == Decimal('0.00'))
            target_amt = sub.amount if replaces_manual else (prog['remaining'] or sub.amount)
            suggestions[exp.pk] = {
                'sub': sub,
                'replaces_manual': replaces_manual,
                'is_partial': exp.amount < target_amt,
                'paid_total': prog['paid_total'],
                'remaining': prog['remaining'],
            }
    return suggestions
