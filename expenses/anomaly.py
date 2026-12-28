"""Suspicious transaction detection powered by Gemini AI with deterministic heuristic backstops."""
from __future__ import annotations

import datetime
import logging
import statistics
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Iterable

from django.utils import timezone

from . import ai
from .analytics import INVESTMENT_CATEGORY
from .models import Expense, ExpenseAuditRun

if TYPE_CHECKING:
    from tracker.models import AccountGroup, User

logger = logging.getLogger(__name__)

LOOKBACK_DAYS = 180
MIN_HISTORY = 5
LARGE_FLOOR = Decimal('2000')
NEW_MERCHANT_LARGE = Decimal('10000')
DUPLICATE_WINDOW_DAYS = 2
DUPLICATE_FLOOR = Decimal('500')
RAPID_WINDOW_MINUTES = 15
RAPID_COUNT = 3


def _history(expense: Expense, *, hide_investments: bool = False):
    since = expense.txn_date - datetime.timedelta(days=LOOKBACK_DAYS)
    qs = (
        Expense.objects.filter(
            group=expense.group,
            is_deleted=False,
            direction='DEBIT',
            txn_date__gte=since,
            txn_date__lte=expense.txn_date,
        ).exclude(pk=expense.pk)
    )
    if hide_investments:
        qs = qs.exclude(category__name=INVESTMENT_CATEGORY)
    return qs


def _large_for_category(expense: Expense, history, *, hide_investments: bool = False) -> str | None:
    if expense.category_id is None or expense.amount < LARGE_FLOOR:
        return None
    if expense.category.name == 'Credit Card Payment':
        return None
    # Legitimate subscription plan tier upgrades or monthly->annual switches (e.g. ₹1,800 -> ₹6,000)
    # at an already-seen subscription merchant should not trigger false fraud alerts.
    if expense.category.name == 'Subscriptions' and expense.merchant_key:
        prior_sub_amounts = [
            amt for amt in history.filter(
                merchant_key=expense.merchant_key,
                currency=expense.currency,
            ).exclude(
                txn_date__year=expense.txn_date.year,
                txn_date__month=expense.txn_date.month,
            ).values_list('amount', flat=True)
            if amt and amt > 0
        ]
        if prior_sub_amounts:
            max_prior = max(prior_sub_amounts)
            if expense.amount <= max_prior * Decimal('15') and expense.amount <= Decimal('50000'):
                return None
    amounts = [
        float(a)
        for a in history.filter(category_id=expense.category_id, currency=expense.currency).values_list(
            'amount', flat=True
        )
    ]
    if len(amounts) < MIN_HISTORY:
        return None
    median = statistics.median(amounts)
    mad = statistics.median(abs(a - median) for a in amounts) * 1.4826
    threshold = max(median * 3, median + 4 * mad)
    if float(expense.amount) > threshold:
        return (
            f'{float(expense.amount) / median:.0f}× your usual {expense.category.name} spend '
            f'(typical ₹{median:,.0f})'
        )
    return None


def _new_merchant_large(expense: Expense, history, *, hide_investments: bool = False) -> str | None:
    if not expense.merchant_key or expense.amount < NEW_MERCHANT_LARGE:
        return None
    if expense.category_id and expense.category.name == 'Credit Card Payment':
        return None
    seen_qs = (
        Expense.objects.filter(
            group=expense.group,
            merchant_key=expense.merchant_key,
            txn_date__lt=expense.txn_date,
        )
        .exclude(pk=expense.pk)
    )
    if hide_investments:
        seen_qs = seen_qs.exclude(category__name=INVESTMENT_CATEGORY)
    if not seen_qs.exists():
        return f'First-ever payment to {expense.merchant} and it is a large one'
    return None


def _duplicate(expense: Expense, history, *, hide_investments: bool = False) -> str | None:
    if expense.source == 'STATEMENT' or expense.amount < DUPLICATE_FLOOR or not expense.merchant_key:
        return None
    window = datetime.timedelta(days=DUPLICATE_WINDOW_DAYS)
    dupes = (
        Expense.objects.filter(
            group=expense.group,
            is_deleted=False,
            amount=expense.amount,
            direction=expense.direction,
            merchant_key=expense.merchant_key,
            txn_date__gte=expense.txn_date - window,
            txn_date__lte=expense.txn_date + window,
        )
        .exclude(pk=expense.pk)
        .exclude(source='STATEMENT')
    )
    if hide_investments:
        dupes = dupes.exclude(category__name=INVESTMENT_CATEGORY)
    if expense.reference:
        dupes = dupes.exclude(reference=expense.reference)
    if dupes.exists():
        return 'Possible double charge — same amount at the same merchant within 2 days'
    return None


def _foreign(expense: Expense, history, *, hide_investments: bool = False) -> str | None:
    if expense.currency != 'INR':
        return f'Foreign-currency charge ({expense.currency})'
    return None


def _odd_hour(expense: Expense, history, *, hide_investments: bool = False) -> str | None:
    if expense.txn_time and expense.txn_time < datetime.time(5, 0) and expense.amount >= LARGE_FLOOR:
        return f'Made at {expense.txn_time:%H:%M}, an unusual hour'
    return None


def _rapid_fire(expense: Expense, history, *, hide_investments: bool = False) -> str | None:
    if not (expense.txn_time and expense.payment_source_id):
        return None
    moment = datetime.datetime.combine(expense.txn_date, expense.txn_time)
    lo = (moment - datetime.timedelta(minutes=RAPID_WINDOW_MINUTES)).time()
    hi = (moment + datetime.timedelta(minutes=RAPID_WINDOW_MINUTES)).time()
    if lo > hi:  # window crosses midnight — skip rather than mis-count
        return None
    burst = history.filter(
        payment_source_id=expense.payment_source_id,
        txn_date=expense.txn_date,
        txn_time__gte=lo,
        txn_time__lte=hi,
    ).count()
    if burst + 1 >= RAPID_COUNT:
        return f'{burst + 1} charges on the same card within {RAPID_WINDOW_MINUTES} minutes'
    return None


RULES = [_large_for_category, _new_merchant_large, _duplicate, _foreign, _odd_hour, _rapid_fire]


def evaluate(expense: Expense, *, hide_investments: bool = False) -> list[str]:
    """Deterministic rule-based evaluation (baseline statistical heuristics)."""
    if expense.direction != 'DEBIT' or expense.is_deleted or expense.category_source == 'MATCH':
        return []
    history = _history(expense, hide_investments=hide_investments)
    return [reason for rule in RULES if (reason := rule(expense, history, hide_investments=hide_investments))]


def _update_flags(expense: Expense, reasons: list[str], save: bool = True) -> None:
    """Internal helper to save flag state while respecting user reviews."""
    if expense.flag_reviewed and set(reasons) <= set(expense.flag_reasons or []):
        return
    expense.flag_reasons = reasons
    expense.is_flagged = bool(reasons)
    expense.flag_reviewed = False
    if save and expense.pk:
        expense.save(update_fields=['flag_reasons', 'is_flagged', 'flag_reviewed', 'updated_at'])


def ai_detect_anomalies_for_expenses(
    expenses: Iterable[Expense],
    group: AccountGroup | None = None,
    *,
    hide_investments: bool = False,
) -> dict[int, list[str]]:
    """Evaluate a collection of expenses with Gemini AI forensic auditor.

    When AI is available, Gemini evaluates contextual anomalies across the batch.
    When AI is offline/unavailable, safely falls back to deterministic rule heuristics.
    """
    expense_list = [
        e for e in expenses
        if e.direction == 'DEBIT' and not e.is_deleted and e.category_source != 'MATCH'
        and not (hide_investments and e.category_id and e.category and e.category.name == INVESTMENT_CATEGORY)
    ]
    if not expense_list:
        return {}

    target_group = group or expense_list[0].group

    # When AI is offline, use deterministic heuristic rules
    if not ai.ai_available():
        results = {}
        to_update: list[Expense] = []
        now = timezone.now()
        for e in expense_list:
            reasons = evaluate(e, hide_investments=hide_investments)
            if reasons:
                results[e.pk] = reasons
                if not (e.flag_reviewed and set(reasons) <= set(e.flag_reasons or [])):
                    _update_flags(e, reasons, save=False)
                    if e.pk:
                        e.updated_at = now
                        to_update.append(e)
        if to_update:
            Expense.objects.bulk_update(to_update, ['flag_reasons', 'is_flagged', 'flag_reviewed', 'updated_at'])
        return results

    # Format items for AI analysis and cache deterministic hints so we never evaluate twice
    items: list[dict[str, Any]] = []
    rule_hints_by_id: dict[int | None, list[str]] = {}
    for e in expense_list:
        rule_hints = evaluate(e, hide_investments=hide_investments)
        rule_hints_by_id[e.pk] = rule_hints
        items.append({
            'id': e.pk,
            'amount': float(e.amount),
            'currency': e.currency,
            'merchant': e.merchant or e.merchant_raw or 'Unknown merchant',
            'raw': e.merchant_raw,
            'category': e.category.name if e.category else 'Uncategorised',
            'category_source': e.category_source or 'NONE',
            'date': e.txn_date.isoformat(),
            'time': e.txn_time.isoformat() if e.txn_time else None,
            'channel': e.channel,
            'instrument': e.payment_source.kind if e.payment_source else 'OTHER',
            'rule_signals': rule_hints,
        })

    # Compute compact 180-day per-category medians strictly for categories present in this batch
    # (naturally respecting any hide_investments filtering applied by the caller).
    category_medians: dict[str, float] = {}
    cat_ids = {e.category_id for e in expense_list if e.category_id is not None}
    if cat_ids:
        batch_pks = {e.pk for e in expense_list if e.pk is not None}
        max_date = max(e.txn_date for e in expense_list)
        since_date = max_date - datetime.timedelta(days=LOOKBACK_DAYS)
        hist_qs = (
            Expense.objects.filter(
                group=target_group,
                is_deleted=False,
                direction='DEBIT',
                currency='INR',
                category_id__in=cat_ids,
                txn_date__gte=since_date,
                txn_date__lte=max_date,
            )
            .exclude(category_source='MATCH')
        )
        if hide_investments:
            hist_qs = hist_qs.exclude(category__name=INVESTMENT_CATEGORY)
        hist_rows = hist_qs.values_list('pk', 'category__name', 'amount')
        prior_by_cat: dict[str, list[float]] = {}
        all_by_cat: dict[str, list[float]] = {}
        for pk, cat_name, amt in hist_rows:
            if cat_name and amt and amt > 0:
                val = float(amt)
                all_by_cat.setdefault(cat_name, []).append(val)
                if pk not in batch_pks:
                    prior_by_cat.setdefault(cat_name, []).append(val)
        for cat_name, all_vals in all_by_cat.items():
            prior_vals = prior_by_cat.get(cat_name, [])
            sample = prior_vals if len(prior_vals) >= MIN_HISTORY else all_vals
            if len(sample) >= MIN_HISTORY:
                category_medians[cat_name] = round(statistics.median(sample), 2)

    context: dict[str, Any] = {
        'group': getattr(target_group, 'name', 'Household'),
        'audit_date': timezone.localdate().isoformat(),
    }
    if category_medians:
        context['category_medians'] = category_medians

    try:
        ai_results = ai.detect_anomalies(items, context)
    except Exception as exc:
        logger.warning("AI anomaly detection call failed (%s); falling back to rule heuristics", exc)
        ai_results = {}

    final_flags: dict[int, list[str]] = {}
    to_update = []
    now = timezone.now()
    for e in expense_list:
        reasons = list(ai_results.get(e.pk, []))
        if not reasons:
            # Fall back to high-confidence deterministic signals (duplicate charge or foreign currency)
            for r in rule_hints_by_id.get(e.pk, ()):
                if 'double charge' in r or 'Foreign-currency' in r:
                    reasons.append(r)

        if reasons:
            final_flags[e.pk] = reasons
            if not (e.flag_reviewed and set(reasons) <= set(e.flag_reasons or [])):
                _update_flags(e, reasons, save=False)
                if e.pk:
                    e.updated_at = now
                    to_update.append(e)
        elif e.is_flagged and not e.flag_reviewed:
            # Cleared by AI audit as healthy
            e.is_flagged = False
            e.flag_reasons = []
            if e.pk:
                e.updated_at = now
                to_update.append(e)

    if to_update:
        Expense.objects.bulk_update(to_update, ['flag_reasons', 'is_flagged', 'flag_reviewed', 'updated_at'])

    return final_flags


def apply_flags(
    expense: Expense,
    save: bool = True,
    use_ai: bool = False,
    *,
    hide_investments: bool = False,
) -> list[str]:
    """Re-evaluate flags for an expense. A reviewed expense stays reviewed unless new reasons appear.

    Args:
        expense: Expense model instance to inspect.
        save: Whether to persist flags to database.
        use_ai: If True and AI is available, runs Gemini AI forensic audit; otherwise uses heuristics.
        hide_investments: Exclude Investments-category history when evaluating for non-portfolio members.
    """
    if use_ai and ai.ai_available():
        res = ai_detect_anomalies_for_expenses([expense], hide_investments=hide_investments)
        return res.get(expense.pk, [])

    reasons = evaluate(expense, hide_investments=hide_investments)
    _update_flags(expense, reasons, save=save)
    return reasons


AUDIT_COOLDOWN_DAYS = 7


def audit_cooldown_status(group: AccountGroup) -> dict[str, Any]:
    """Check whether an on-demand AI forensic audit is currently allowed for this household."""
    latest = ExpenseAuditRun.objects.filter(group=group).order_by('-created_at').first()
    if not latest:
        return {
            'can_audit': True,
            'latest_run': None,
            'remaining_days': 0,
            'remaining_hours': 0,
            'next_available': None,
        }

    cooldown = datetime.timedelta(days=AUDIT_COOLDOWN_DAYS)
    elapsed = timezone.now() - latest.created_at
    if elapsed >= cooldown:
        return {
            'can_audit': True,
            'latest_run': latest,
            'remaining_days': 0,
            'remaining_hours': 0,
            'next_available': None,
        }

    remaining = cooldown - elapsed
    rem_days = remaining.days
    rem_hours = int(remaining.seconds // 3600)
    next_available = latest.created_at + cooldown
    return {
        'can_audit': False,
        'latest_run': latest,
        'remaining_days': rem_days,
        'remaining_hours': rem_hours,
        'next_available': next_available,
    }


def ai_audit_expenses(
    group: AccountGroup,
    limit: int = 60,
    user: User | None = None,
    hide_investments: bool = False,
) -> int:
    """Run an on-demand AI forensic audit of recent debit transactions for a household group.

    Records the audit execution in ExpenseAuditRun for auditing and weekly rate-limiting guardrails.
    Returns the count of flagged anomalous expenses.
    """
    qs = (
        Expense.objects.filter(group=group, is_deleted=False, direction='DEBIT')
        .select_related('category', 'payment_source')
        .order_by('-txn_date')
    )
    if hide_investments:
        qs = qs.exclude(category__name=INVESTMENT_CATEGORY)
    recent = list(qs[:limit])
    flagged_map = ai_detect_anomalies_for_expenses(recent, group=group, hide_investments=hide_investments)
    ExpenseAuditRun.objects.create(
        group=group,
        run_by=user if getattr(user, 'is_authenticated', False) else None,
        expenses_scanned=len(recent),
        anomalies_flagged=len(flagged_map),
        flagged_ids=list(flagged_map.keys()),
    )
    return len(flagged_map)

