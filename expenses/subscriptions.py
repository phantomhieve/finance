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
_SUB_AUTOPAY_RE = re.compile(
    r'\b(?:auto[\s\-]?pay|auto[\s\-]?debit|e[\s\-]?mandate|mandate|standing\s+instruction|'
    r'si\s+hub|subscription|renewal|recurring|membership|plan)\b',
    re.I,
)
_TIER_CHANGE_MIN_FLOOR = Decimal('20.00')
_TIER_CHANGE_MIN_RATIO = Decimal('0.15')
_TIER_CHANGE_MAX_RATIO = Decimal('12.00')


def _norm_token(value: str | None) -> str:
    return _NORM_RE.sub('', (value or '').lower())


def _keyword_matches(keyword: str, expense: Expense) -> bool:
    kw = (keyword or '').strip().lower()
    if len(kw) < 3:
        return False
    haystacks = [
        expense.merchant or '',
        expense.merchant_raw or '',
        expense.merchant_key or '',
        expense.email_subject or '',
        expense.notes or '',
    ]
    kw_norm = _norm_token(kw)
    for raw in haystacks:
        low = raw.lower()
        if kw in low:
            return True
        if kw_norm and len(kw_norm) >= 3 and kw_norm in _norm_token(raw):
            return True
    return False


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


def log_manual_subscription_expense(
    sub: ManualSubscription,
    user,
    year: int,
    month: int,
) -> tuple[Expense, bool]:
    """Idempotently log a ManualSubscription into the Expenses ledger for (year, month)."""
    from .ingestion import manual_merchant

    # If an online or manual expense is already linked to this subscription in this month, do not duplicate.
    existing_linked = Expense.objects.filter(
        group=sub.group,
        manual_subscription=sub,
        txn_date__year=year,
        txn_date__month=month,
        is_deleted=False,
    ).first()
    if existing_linked:
        return existing_linked, False

    dkey = f'msub:{sub.pk}:{year:04d}-{month:02d}'
    existing = Expense.objects.filter(group=sub.group, dedupe_key=dkey).first()
    if existing:
        if existing.is_deleted or existing.manual_subscription_id != sub.pk:
            existing.is_deleted = False
            existing.amount = sub.amount
            existing.category = sub.category
            existing.manual_subscription = sub
            existing.save(update_fields=['is_deleted', 'amount', 'category', 'manual_subscription', 'updated_at'])
            return existing, True
        return existing, False

    last_day = calendar.monthrange(year, month)[1]
    txn_date = datetime.date(year, month, min(max(1, sub.billing_day or 1), last_day))
    expense = Expense(
        group=sub.group,
        amount=sub.amount,
        direction='DEBIT',
        txn_date=txn_date,
        merchant=sub.name,
        category=sub.category,
        category_source='USER' if sub.category else 'NONE',
        category_confidence=1.0 if sub.category else None,
        payment_source=sub.payment_source,
        notes=sub.notes,
        source='MANUAL',
        dedupe_key=dkey,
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
) -> Expense:
    """Link an existing online/statement Expense to a ManualSubscription without creating a duplicate."""
    y, m = expense.txn_date.year, expense.txn_date.month
    dkey = f'msub:{sub.pk}:{y:04d}-{m:02d}'
    with transaction.atomic():
        # If a manual cash placeholder was previously logged for the same month, remove it to prevent double-counting.
        Expense.objects.filter(
            group_id=sub.group_id,
            dedupe_key=dkey,
            source='MANUAL',
        ).exclude(pk=expense.pk).delete()

        expense.manual_subscription = sub
        update_fields = ['manual_subscription', 'updated_at']
        if sub.category_id:
            expense.category = sub.category
            expense.category_source = 'USER'
            expense.category_confidence = 1.0
            update_fields.extend(['category', 'category_source', 'category_confidence'])
        expense.save(update_fields=update_fields)

        if learn_keyword and not sub.match_keyword:
            candidate_kw = ''
            raw = (expense.merchant or '').strip()
            if raw.lower().startswith('upi · '):
                candidate_kw = raw[6:].strip()
            elif raw and raw.lower() not in ('unknown merchant', 'unknown payee'):
                candidate_kw = raw
            if candidate_kw and len(candidate_kw) >= 3:
                sub.match_keyword = candidate_kw[:120]
                sub.payment_mode = 'ONLINE'
                sub.save(update_fields=['match_keyword', 'payment_mode', 'updated_at'])
    return expense


def match_expense_to_subscription(
    expense: Expense,
    subs: list[ManualSubscription] | None = None,
    *,
    hide_investments: bool = False,
    linked_months: set[tuple[int, int, int]] | None = None,
) -> ManualSubscription | None:
    """Match a newly ingested DEBIT expense to an active ManualSubscription via match_keyword."""
    if expense.is_deleted or expense.direction != 'DEBIT' or expense.manual_subscription_id:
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

    def _month_already_linked(sub_obj: ManualSubscription) -> bool:
        if linked_months is not None:
            return (sub_obj.pk, y, m) in linked_months
        already_linked = Expense.objects.filter(
            group_id=expense.group_id,
            manual_subscription=sub_obj,
            txn_date__year=y,
            txn_date__month=m,
            is_deleted=False,
        )
        if expense.pk:
            already_linked = already_linked.exclude(pk=expense.pk)
        return already_linked.exists()

    def _bind(sub_obj: ManualSubscription) -> ManualSubscription:
        expense.manual_subscription = sub_obj
        if linked_months is not None:
            linked_months.add((sub_obj.pk, y, m))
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

    # Pass 1: exact / tight tolerance (±15% or ±25% for VPA) always wins first
    for sub in eligible_subs:
        if not _amount_within_tolerance(expense.amount, sub.amount, has_vpa='@' in sub.match_keyword):
            continue
        if _month_already_linked(sub):
            continue
        return _bind(sub)

    # Pass 2: variable-tier plan change (e.g. ₹1,800 -> ₹6,000) for unambiguous subscription keywords/VPAs
    for sub in eligible_subs:
        if not _is_eligible_for_tier_change_match(sub, expense):
            continue
        if not _tier_change_amount_ok(expense.amount, sub.amount):
            continue
        if _month_already_linked(sub):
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
            manual_subscription__isnull=True,
            txn_date__gte=cutoff,
        )
        .select_related('category')
        .order_by('txn_date', 'id')
    )
    if hide_investments:
        cand_qs = cand_qs.exclude(category__name=INVESTMENT_CATEGORY)
    candidates = list(cand_qs)
    if not candidates:
        return 0

    sub_ids = [s.pk for s in subs]
    linked_months: set[tuple[int, int, int]] = {
        (m_id, dt.year, dt.month)
        for m_id, dt in Expense.objects.filter(
            group=group,
            is_deleted=False,
            manual_subscription_id__in=sub_ids,
            txn_date__gte=cutoff.replace(day=1),
        ).values_list('manual_subscription_id', 'txn_date')
    }

    now = timezone.now()
    to_update: list[Expense] = []
    for exp in candidates:
        sub = match_expense_to_subscription(
            exp, subs=subs, hide_investments=hide_investments, linked_months=linked_months,
        )
        if sub:
            exp.updated_at = now
            to_update.append(exp)
    if to_update:
        Expense.objects.bulk_update(
            to_update,
            ['manual_subscription', 'category', 'category_source', 'category_confidence', 'updated_at'],
        )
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
        _, created = log_manual_subscription_expense(sub, sub.created_by, today.year, today.month)
        if created:
            logged += 1
    return logged


def find_link_candidates(
    sub: ManualSubscription,
    year: int,
    month: int,
    *,
    month_expenses: list[Expense] | None = None,
    hide_investments: bool = False,
) -> list[Expense]:
    """Find up to 3 unlinked DEBIT expenses in (year, month) that look like an online payment for `sub`."""
    if month_expenses is None:
        qs = Expense.objects.filter(
            group_id=sub.group_id,
            is_deleted=False,
            direction='DEBIT',
            manual_subscription__isnull=True,
            txn_date__year=year,
            txn_date__month=month,
        ).exclude(dedupe_key__startswith='msub:').select_related('category', 'payment_source')
        if hide_investments:
            qs = qs.exclude(category__name=INVESTMENT_CATEGORY)
        month_expenses = list(qs)

    scored: list[tuple[int, Decimal, Expense]] = []
    kw = (sub.match_keyword or '').strip()
    name_low = sub.name.strip().lower()
    for exp in month_expenses:
        if exp.manual_subscription_id is not None or exp.source == 'MANUAL':
            continue
        conflicts = _conflicts_with_subscription_rule(sub, exp)
        amt_diff = abs(exp.amount - sub.amount)
        exact_amt = amt_diff <= Decimal('1.00')
        close_amt = _amount_within_tolerance(exp.amount, sub.amount, has_vpa='@' in kw)
        kw_hit = bool(kw and _keyword_matches(kw, exp))
        name_hit = bool(len(name_low) >= 3 and name_low in (exp.merchant or '').lower())
        if conflicts:
            continue
        if kw_hit and close_amt:
            scored.append((0, amt_diff, exp))
        elif exact_amt:
            scored.append((1, amt_diff, exp))
        elif name_hit and close_amt:
            scored.append((2, amt_diff, exp))
        elif (kw_hit or name_hit) and exp.amount >= _TIER_CHANGE_MIN_FLOOR:
            scored.append((3, amt_diff, exp))
    scored.sort(key=lambda t: (t[0], t[1], -t[2].txn_date.toordinal()))
    return [t[2] for t in scored[:3]]


def pending_subscriptions_for_month(
    group: AccountGroup,
    year: int,
    month: int,
    *,
    hide_investments: bool = False,
) -> list[dict]:
    """Return active ManualSubscriptions due in (year, month) that are not yet linked/logged."""
    subs_qs = ManualSubscription.objects.filter(group=group, is_active=True).select_related('category', 'payment_source')
    if hide_investments:
        subs_qs = subs_qs.exclude(category__name=INVESTMENT_CATEGORY)
    subs = [s for s in subs_qs if s.due_in_month(year, month)]
    if not subs:
        return []

    sub_pks = [s.pk for s in subs]
    sub_dkeys = [f'msub:{s.pk}:{year:04d}-{month:02d}' for s in subs]
    linked_ids: set[int] = set()
    linked_dkeys: set[str] = set()
    for m_id, dkey in (
        Expense.objects.filter(group=group, is_deleted=False)
        .filter(
            (Q(manual_subscription_id__in=sub_pks) & Q(txn_date__year=year, txn_date__month=month))
            | Q(dedupe_key__in=sub_dkeys)
        )
        .values_list('manual_subscription_id', 'dedupe_key')
    ):
        if m_id:
            linked_ids.add(m_id)
        if dkey:
            linked_dkeys.add(dkey)

    pending_subs = [
        s for s in subs
        if s.pk not in linked_ids and f'msub:{s.pk}:{year:04d}-{month:02d}' not in linked_dkeys
    ]
    if not pending_subs:
        return []

    month_qs = (
        Expense.objects.filter(
            group=group,
            is_deleted=False,
            direction='DEBIT',
            manual_subscription__isnull=True,
            txn_date__year=year,
            txn_date__month=month,
        )
        .exclude(source='MANUAL')
        .select_related('category', 'payment_source')
    )
    if hide_investments:
        month_qs = month_qs.exclude(category__name=INVESTMENT_CATEGORY)
    month_expenses = list(month_qs)

    out = []
    for sub in pending_subs:
        out.append({
            'sub': sub,
            'candidates': find_link_candidates(sub, year, month, month_expenses=month_expenses, hide_investments=hide_investments),
        })
    return out
