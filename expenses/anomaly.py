"""Suspicious transaction detection powered by Gemini AI with deterministic heuristic backstops."""
from __future__ import annotations

import datetime
import logging
import statistics
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from django.db.models import Min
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
ATM_DISTINCT_TXN_SECONDS = 30
RAPID_WINDOW_MINUTES = 15
RAPID_COUNT = 3


@dataclass(slots=True, frozen=True)
class _HistoryRow:
    pk: int
    txn_date: datetime.date
    txn_time: datetime.time | None
    amount: Decimal
    currency: str
    category_id: int | None
    category_name: str | None
    category_source: str
    merchant_key: str
    payment_source_id: int | None
    source: str
    reference: str


class _BatchHistory:
    """Precomputed 180-day debit history and earliest merchant dates for an anomaly batch."""

    def __init__(
        self,
        group_id: int,
        rows: list[_HistoryRow],
        earliest_by_merchant: dict[str, datetime.date],
    ) -> None:
        self.group_id = group_id
        self.rows = rows
        self.earliest_by_merchant = earliest_by_merchant
        self.by_cat_curr: dict[tuple[int, str], list[_HistoryRow]] = defaultdict(list)
        self.by_merch_curr: dict[tuple[str, str], list[_HistoryRow]] = defaultdict(list)
        self.by_merch_amt: dict[tuple[str, Decimal], list[_HistoryRow]] = defaultdict(list)
        self.by_ps_date: dict[tuple[int, datetime.date], list[_HistoryRow]] = defaultdict(list)
        for row in rows:
            if row.category_id is not None:
                self.by_cat_curr[(row.category_id, row.currency)].append(row)
            if row.merchant_key:
                self.by_merch_curr[(row.merchant_key, row.currency)].append(row)
                if row.source != 'STATEMENT':
                    self.by_merch_amt[(row.merchant_key, row.amount)].append(row)
            if row.payment_source_id is not None and row.txn_time is not None:
                self.by_ps_date[(row.payment_source_id, row.txn_date)].append(row)


def _build_batch_history(
    target_group: AccountGroup,
    expense_list: list[Expense],
    *,
    hide_investments: bool = False,
) -> _BatchHistory:
    min_date = min(e.txn_date for e in expense_list)
    max_date = max(e.txn_date for e in expense_list)
    since = min_date - datetime.timedelta(days=LOOKBACK_DAYS)
    until = max_date + datetime.timedelta(days=DUPLICATE_WINDOW_DAYS)

    qs = Expense.objects.filter(
        group=target_group,
        is_deleted=False,
        direction='DEBIT',
        txn_date__gte=since,
        txn_date__lte=until,
    )
    if hide_investments:
        qs = qs.exclude(category__name=INVESTMENT_CATEGORY)

    rows = [
        _HistoryRow(
            pk=pk,
            txn_date=txn_date,
            txn_time=txn_time,
            amount=amount,
            currency=currency,
            category_id=category_id,
            category_name=category_name,
            category_source=category_source,
            merchant_key=merchant_key,
            payment_source_id=payment_source_id,
            source=source,
            reference=reference,
        )
        for (
            pk, txn_date, txn_time, amount, currency,
            category_id, category_name, category_source,
            merchant_key, payment_source_id, source, reference,
        ) in qs.values_list(
            'pk', 'txn_date', 'txn_time', 'amount', 'currency',
            'category_id', 'category__name', 'category_source',
            'merchant_key', 'payment_source_id', 'source', 'reference',
        )
    ]

    large_merchant_keys = {
        e.merchant_key
        for e in expense_list
        if e.merchant_key and e.amount >= NEW_MERCHANT_LARGE
    }
    earliest_by_merchant: dict[str, datetime.date] = {}
    if large_merchant_keys:
        earliest_qs = Expense.objects.filter(
            group=target_group,
            merchant_key__in=large_merchant_keys,
        )
        if hide_investments:
            earliest_qs = earliest_qs.exclude(category__name=INVESTMENT_CATEGORY)
        earliest_by_merchant = dict(
            earliest_qs.values('merchant_key')
            .annotate(first_date=Min('txn_date'))
            .values_list('merchant_key', 'first_date')
        )

    return _BatchHistory(target_group.pk, rows, earliest_by_merchant)


def _is_distinct_atm_txn(
    expense: Expense,
    other_date: datetime.date,
    other_time: datetime.time | None,
) -> bool:
    """Return True when two ATM withdrawals have distinct timestamps >= 30s apart."""
    if expense.channel != 'ATM' or expense.txn_time is None or other_time is None:
        return False
    dt_exp = datetime.datetime.combine(expense.txn_date, expense.txn_time)
    dt_other = datetime.datetime.combine(other_date, other_time)
    return abs((dt_exp - dt_other).total_seconds()) >= ATM_DISTINCT_TXN_SECONDS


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
    if isinstance(history, _BatchHistory):
        since = expense.txn_date - datetime.timedelta(days=LOOKBACK_DAYS)
        if expense.category.name == 'Subscriptions' and expense.merchant_key:
            prior_sub_amounts = [
                row.amount
                for row in history.by_merch_curr.get((expense.merchant_key, expense.currency), ())
                if row.pk != expense.pk
                and since <= row.txn_date <= expense.txn_date
                and not (row.txn_date.year == expense.txn_date.year and row.txn_date.month == expense.txn_date.month)
                and row.amount > 0
            ]
            if prior_sub_amounts:
                max_prior = max(prior_sub_amounts)
                if expense.amount <= max_prior * Decimal('15') and expense.amount <= Decimal('50000'):
                    return None
        amounts = [
            float(row.amount)
            for row in history.by_cat_curr.get((expense.category_id, expense.currency), ())
            if row.pk != expense.pk and since <= row.txn_date <= expense.txn_date
        ]
    else:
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
    if isinstance(history, _BatchHistory):
        earliest = history.earliest_by_merchant.get(expense.merchant_key)
        if earliest is None or earliest >= expense.txn_date:
            return f'First-ever payment to {expense.merchant} and it is a large one'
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
    if isinstance(history, _BatchHistory):
        lo_date = expense.txn_date - window
        hi_date = expense.txn_date + window
        for row in history.by_merch_amt.get((expense.merchant_key, expense.amount), ()):
            if row.pk == expense.pk:
                continue
            if row.txn_date < lo_date or row.txn_date > hi_date:
                continue
            if expense.reference and row.reference == expense.reference:
                continue
            if _is_distinct_atm_txn(expense, row.txn_date, row.txn_time):
                continue
            return 'Possible double charge — same amount at the same merchant within 2 days'
        return None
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
    if expense.channel == 'ATM' and expense.txn_time is not None:
        for other_date, other_time in dupes.values_list('txn_date', 'txn_time'):
            if not _is_distinct_atm_txn(expense, other_date, other_time):
                return 'Possible double charge — same amount at the same merchant within 2 days'
        return None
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
    if isinstance(history, _BatchHistory):
        burst = sum(
            1
            for row in history.by_ps_date.get((expense.payment_source_id, expense.txn_date), ())
            if row.pk != expense.pk and row.txn_time is not None and lo <= row.txn_time <= hi
        )
    else:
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


def evaluate(
    expense: Expense,
    *,
    hide_investments: bool = False,
    _batch: _BatchHistory | None = None,
) -> list[str]:
    """Deterministic rule-based evaluation (baseline statistical heuristics)."""
    if (
        expense.direction != 'DEBIT'
        or expense.is_deleted
        or expense.category_source == 'MATCH'
        or getattr(expense, 'is_cash_park', False)
    ):
        return []
    if _batch is not None and _batch.group_id == expense.group_id:
        history = _batch
    else:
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
        if e.direction == 'DEBIT'
        and not e.is_deleted
        and e.category_source != 'MATCH'
        and not getattr(e, 'is_cash_park', False)
        and not (hide_investments and e.category_id and e.category and e.category.name == INVESTMENT_CATEGORY)
    ]
    if not expense_list:
        return {}

    target_group = group or expense_list[0].group
    batch_ctx = _build_batch_history(target_group, expense_list, hide_investments=hide_investments)

    # When AI is offline, use deterministic heuristic rules
    if not ai.ai_available():
        results = {}
        to_update: list[Expense] = []
        now = timezone.now()
        for e in expense_list:
            reasons = evaluate(e, hide_investments=hide_investments, _batch=batch_ctx)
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
        rule_hints = evaluate(e, hide_investments=hide_investments, _batch=batch_ctx)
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
    # from the already-prefetched debit history (zero extra SQL queries).
    category_medians: dict[str, float] = {}
    cat_ids = {e.category_id for e in expense_list if e.category_id is not None}
    if cat_ids:
        batch_pks = {e.pk for e in expense_list if e.pk is not None}
        max_date = max(e.txn_date for e in expense_list)
        since_date = max_date - datetime.timedelta(days=LOOKBACK_DAYS)
        prior_by_cat: dict[str, list[float]] = {}
        all_by_cat: dict[str, list[float]] = {}
        for row in batch_ctx.rows:
            if (
                row.currency == 'INR'
                and row.category_id in cat_ids
                and row.category_source != 'MATCH'
                and since_date <= row.txn_date <= max_date
                and row.category_name
                and row.amount > 0
            ):
                val = float(row.amount)
                all_by_cat.setdefault(row.category_name, []).append(val)
                if row.pk not in batch_pks:
                    prior_by_cat.setdefault(row.category_name, []).append(val)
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

