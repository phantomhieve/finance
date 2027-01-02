"""Financial calculation standards and analytics for expenses (monthly summaries, FY trends, pacing)."""
from __future__ import annotations

import calendar
import datetime
import re
from collections import defaultdict
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from django.db import models
from django.db.models import Case, Count, Exists, F, OuterRef, Q, QuerySet, Sum, When
from django.db.models.functions import TruncMonth
from django.utils import timezone

from pftracker.utils import fy_label, fy_start_year
from .analytics_subs import (
    SUBSCRIPTION_BRANDS as SUBSCRIPTION_BRANDS,
    _PRICE_CHANGE_MIN_ABS as _PRICE_CHANGE_MIN_ABS,
    _PRICE_CHANGE_MIN_RATIO as _PRICE_CHANGE_MIN_RATIO,
    _SUBSCRIPTION_BRANDS_BY_LEN as _SUBSCRIPTION_BRANDS_BY_LEN,
    _TIER_SINGLE_TOKENS as _TIER_SINGLE_TOKENS,
    _TIER_TWO_WORD_TOKENS as _TIER_TWO_WORD_TOKENS,
    _WHOLE_WORD_SUB_KEYS as _WHOLE_WORD_SUB_KEYS,
    _is_meaningful_price_change as _is_meaningful_price_change,
    _is_tier_amount_token as _is_tier_amount_token,
    _prev_token_bounds as _prev_token_bounds,
    _resolve_subscription_service as _resolve_subscription_service,
    _strip_tier_suffix as _strip_tier_suffix,
    subscription_q as subscription_q,
    subscription_summary as subscription_summary,
)
from .cash_park import cash_park_summary
from .models import CashParkAllocation, Expense, PaymentSource

if TYPE_CHECKING:
    from tracker.models import AccountGroup

ZERO = Decimal('0')
RISER_FLOOR = Decimal('500')
# Fixed monthly costs are left out of "day-to-day" figures so bills/subscriptions/househelp/EMIs don't distort daily burn.
FIXED_CATEGORIES = ('Bills & Utilities', 'Subscriptions', 'Househelp')
# Investment debits reveal the portfolio, so they are only shown to people who can see it.
INVESTMENT_CATEGORY = 'Investments'
STACK_CATEGORIES = 5

_CARD_ISSUER_MERCHANTS = (
    'Credit Card Bill Payment', 'Unknown merchant', 'Unknown',
    'HDFC Bank', 'ICICI Bank', 'SBI Card', 'SBI', 'Axis Bank', 'Kotak Bank',
    'American Express', 'IDFC First Bank', 'IndusInd Bank', 'Yes Bank',
    'AU Bank', 'RBL Bank', 'HSBC', 'Standard Chartered', 'OneCard', 'BOB Card', 'Federal Bank',
)


def spend_q() -> Q:
    """Debits that count as spending (uncategorised debits count until filed elsewhere)."""
    return Q(direction='DEBIT', is_cash_park=False) & (Q(category__isnull=True) | Q(category__kind='SPEND'))


def _mail_only_filter_q() -> Q:
    """Non-manual rows OR manual Cash Park spends backed by a live EMAIL withdrawal (zero JOIN fanout)."""
    return ~Q(source='MANUAL') | Exists(
        CashParkAllocation.objects.filter(
            expense_id=OuterRef('pk'),
            withdrawal__source='EMAIL',
            withdrawal__is_deleted=False,
        )
    )


def credit_refunds_q() -> Q:
    """Filter Q for incoming CREDIT transactions that qualify as refunds (excludes transfers and card bill payments)."""
    from .settlement import transfer_category_q

    return (
        Q(direction='CREDIT')
        & Q(paired_expense__isnull=True)
        & ~transfer_category_q()
        & ~Q(payment_source__kind='BANK_ACCOUNT', category__isnull=True, refund_of__isnull=True)
        & ~Q(payment_source__kind='CREDIT_CARD', merchant__in=_CARD_ISSUER_MERCHANTS)
        & ~Q(payment_source__kind='CREDIT_CARD', merchant_raw__icontains='credit card payment')
        & ~Q(payment_source__kind='CREDIT_CARD', email_subject__icontains='payment received')
    )


def all_refunds_q() -> Q:
    """Filter Q matching either debit expenses that have been refunded or incoming credit refunds."""
    return (
        Q(refunded_amount__gt=ZERO)
        | Q(refund_date__isnull=False)
        | credit_refunds_q()
    )


def live(group: AccountGroup) -> QuerySet[Expense]:
    """Active non-deleted expenses for the household group (excluding absorbed refunds)."""
    return Expense.objects.filter(group=group, is_deleted=False, refund_of__isnull=True)


def month_bounds(year: int, month: int) -> tuple[datetime.date, datetime.date]:
    """Return (first_day, last_day) of a month."""
    return datetime.date(year, month, 1), datetime.date(year, month, calendar.monthrange(year, month)[1])


def shift_month(year: int, month: int, delta: int) -> tuple[int, int]:
    """Add delta months to (year, month). Returns (new_year, new_month)."""
    idx = year * 12 + (month - 1) + delta
    return idx // 12, idx % 12 + 1


def _net_amount_expr() -> Case:
    """SQL expression for net debit spend after subtracting absorbed refunds."""
    return Case(
        When(refunded_amount__gte=F('amount'), then=ZERO),
        When(refunded_amount__gt=ZERO, then=F('amount') - F('refunded_amount')),
        default=F('amount'),
        output_field=models.DecimalField(max_digits=12, decimal_places=2),
    )


def _canonical_merchant_key(raw_key: str | None) -> str:
    """Sanitize and canonically fold a merchant_key using parsing.canonical_merchant_key."""
    cleaned = re.sub(r'[^A-Z0-9]', '', (raw_key or '').strip().upper())[:60]
    if not cleaned:
        return ''
    from .parsing import canonical_merchant_key

    return canonical_merchant_key(cleaned)


def merchant_key_variants(merchant_key: str | None) -> set[str]:
    """Return canonical merchant_key plus any known alias keys that fold into it."""
    ckey = _canonical_merchant_key(merchant_key)
    if not ckey:
        return set()
    variants = {ckey}
    from . import parsing

    alias_map = getattr(parsing, '_CANONICAL_BRAND_ALIAS', None) or {}
    for alias, target in alias_map.items():
        target_key = target[1] if isinstance(target, tuple) and len(target) >= 2 else str(target)
        if target_key == ckey:
            variants.add(alias)
    return variants


def _merchant_display_and_icon(merchant_key: str, fallback_label: str = '') -> tuple[str, str]:
    """Resolve canonical display name and Material Symbols icon for a merchant_key."""
    from .knowledge import lookup_brand
    from .parsing import brand_icon

    match = lookup_brand(merchant_key)
    if match:
        return match[0], (match[2] if len(match) > 2 and match[2] else 'storefront')
    label = (fallback_label or '').strip() or merchant_key
    icon = brand_icon(merchant_key, label) or 'storefront'
    return label, icon


def _aggregate_merchants(
    spend_qs: QuerySet[Expense],
    period_total: Decimal,
    *,
    top_overall: int = 10,
    top_per_category: int = 4,
) -> tuple[list[dict[str, Any]], dict[int | None, list[dict[str, Any]]]]:
    """Single-query (category__id, merchant_key) net aggregation for top platforms & per-category sub-lists."""
    net_expr = _net_amount_expr()
    raw_rows = list(
        spend_qs.exclude(merchant_key='')
        .values('category__id', 'merchant_key')
        .annotate(
            total=Sum(net_expr),
            count=Count('id'),
            label=models.Max('merchant'),
            latest_date=models.Max('txn_date'),
        )
        .filter(total__gt=ZERO)
    )

    overall_acc: dict[str, dict[str, Any]] = {}
    cat_acc: dict[int | None, dict[str, dict[str, Any]]] = defaultdict(dict)
    cat_totals: dict[int | None, Decimal] = defaultdict(lambda: ZERO)

    for row in raw_rows:
        ckey = _canonical_merchant_key(row['merchant_key'])
        if not ckey:
            continue
        amt = row['total'] or ZERO
        cnt = row['count'] or 0
        raw_label = (row['label'] or '').strip()
        latest_dt = row.get('latest_date')
        cat_id = row['category__id']

        ov = overall_acc.get(ckey)
        if ov is None:
            overall_acc[ckey] = {
                'merchant_key': ckey,
                'fallback_label': raw_label,
                'total': amt,
                'count': cnt,
                'latest_date': latest_dt,
            }
        else:
            ov['total'] += amt
            ov['count'] += cnt
            if raw_label and (not ov['fallback_label'] or len(raw_label) < len(ov['fallback_label'])):
                ov['fallback_label'] = raw_label
            if latest_dt and (ov['latest_date'] is None or latest_dt > ov['latest_date']):
                ov['latest_date'] = latest_dt

        cat_totals[cat_id] += amt
        cm = cat_acc[cat_id].get(ckey)
        if cm is None:
            cat_acc[cat_id][ckey] = {
                'merchant_key': ckey,
                'fallback_label': raw_label,
                'total': amt,
                'count': cnt,
            }
        else:
            cm['total'] += amt
            cm['count'] += cnt
            if raw_label and (not cm['fallback_label'] or len(raw_label) < len(cm['fallback_label'])):
                cm['fallback_label'] = raw_label

    display_cache: dict[str, tuple[str, str]] = {}

    def _resolve(ckey: str, fallback: str) -> tuple[str, str]:
        if ckey not in display_cache:
            display_cache[ckey] = _merchant_display_and_icon(ckey, fallback)
        return display_cache[ckey]

    sorted_overall = sorted(
        overall_acc.values(),
        key=lambda r: (-r['total'], -r['count'], r['fallback_label'].lower()),
    )[:top_overall]
    top_total = sorted_overall[0]['total'] if sorted_overall else ZERO
    merchants: list[dict[str, Any]] = []
    for rec in sorted_overall:
        name, icon = _resolve(rec['merchant_key'], rec['fallback_label'])
        m_tot = rec['total']
        m_cnt = rec['count'] or 1
        latest_dt = rec['latest_date']
        merchants.append({
            'merchant_key': rec['merchant_key'],
            'merchant': name,
            'icon': icon,
            'total': m_tot,
            'count': rec['count'],
            'avg': (m_tot / Decimal(str(m_cnt))).quantize(Decimal('1')),
            'pct': round(m_tot / period_total * 100) if period_total else 0,
            'bar': round(m_tot / top_total * 100) if top_total else 0,
            'month_param': latest_dt.strftime('%Y-%m') if latest_dt else '',
        })

    per_category: dict[int | None, list[dict[str, Any]]] = {}
    for cat_id, by_key in cat_acc.items():
        c_tot = cat_totals[cat_id]
        top_cat_merchants = sorted(
            by_key.values(),
            key=lambda r: (-r['total'], -r['count'], r['fallback_label'].lower()),
        )[:top_per_category]
        per_category[cat_id] = [
            {
                'merchant_key': rec['merchant_key'],
                'merchant': _resolve(rec['merchant_key'], rec['fallback_label'])[0],
                'icon': _resolve(rec['merchant_key'], rec['fallback_label'])[1],
                'total': rec['total'],
                'count': rec['count'],
                'pct': round(rec['total'] / c_tot * 100) if c_tot else 0,
            }
            for rec in top_cat_merchants
        ]

    return merchants, per_category


def _aggregate_members(spend_qs: QuerySet[Expense], period_total: Decimal) -> list[dict[str, Any]]:
    """Aggregate net spend and transaction counts per household member."""
    net_expr = _net_amount_expr()
    members: list[dict[str, Any]] = []
    for row in (
        spend_qs.values('member__id', 'member__first_name', 'member__username')
        .annotate(total=Sum(net_expr), count=Count('id'))
        .order_by('-total')
    ):
        m_tot = row['total'] or ZERO
        if m_tot <= ZERO:
            continue
        members.append({
            'id': row['member__id'],
            'name': row['member__first_name'] or row['member__username'] or 'Shared / unassigned',
            'total': m_tot,
            'count': row['count'],
            'pct': round(m_tot / period_total * 100) if period_total else 0,
        })
    return members


def _aggregate_sources(
    spend_qs: QuerySet[Expense],
    period_total: Decimal = ZERO,
    *,
    detailed: bool = False,
    unknown_label: str = 'Unknown / manual',
) -> list[dict[str, Any]]:
    """Aggregate net spend and counts per payment source (with optional FY share/bar metrics)."""
    net_expr = _net_amount_expr()
    source_rows = [
        r for r in (
            spend_qs.values('payment_source__id')
            .annotate(total=Sum(net_expr), count=Count('id'))
            .order_by('-total')
        )
        if (r['total'] or ZERO) > ZERO
    ]
    source_map = PaymentSource.objects.in_bulk(
        [r['payment_source__id'] for r in source_rows if r['payment_source__id']]
    )
    top_source_total = source_rows[0]['total'] if source_rows else ZERO
    sources: list[dict[str, Any]] = []
    for row in source_rows:
        ps = source_map.get(row['payment_source__id'])
        s_tot = row['total'] or ZERO
        entry: dict[str, Any] = {
            'name': ps.display_name if ps else unknown_label,
            'icon': ps.icon if ps else 'wallet',
            'total': s_tot,
            'count': row['count'],
        }
        if detailed:
            entry.update({
                'short_name': ps.short_name if ps else 'Manual / UPI',
                'kind': ps.kind if ps else 'MANUAL',
                'pct': round(s_tot / period_total * 100) if period_total else 0,
                'bar': round(s_tot / top_source_total * 100) if top_source_total else 0,
            })
        sources.append(entry)
    return sources


def _top_frequent_merchant(flexible_qs: QuerySet[Expense]) -> dict[str, Any] | None:
    """Most-visited flexible merchant (>=2 orders), grouped canonically by merchant_key."""
    net_expr = _net_amount_expr()
    rows = list(
        flexible_qs.exclude(merchant_key='')
        .values('merchant_key')
        .annotate(
            total=Sum(net_expr),
            count=Count('id'),
            label=models.Max('merchant'),
            latest_date=models.Max('txn_date'),
        )
    )
    acc: dict[str, dict[str, Any]] = {}
    for row in rows:
        ckey = _canonical_merchant_key(row['merchant_key'])
        if not ckey:
            continue
        amt = row['total'] or ZERO
        cnt = row['count'] or 0
        lbl = (row['label'] or '').strip()
        ldt = row.get('latest_date')
        cur = acc.get(ckey)
        if cur is None:
            acc[ckey] = {'merchant_key': ckey, 'fallback_label': lbl, 'total': amt, 'count': cnt, 'latest_date': ldt}
        else:
            cur['total'] += amt
            cur['count'] += cnt
            if lbl and (not cur['fallback_label'] or len(lbl) < len(cur['fallback_label'])):
                cur['fallback_label'] = lbl
            if ldt and (cur['latest_date'] is None or ldt > cur['latest_date']):
                cur['latest_date'] = ldt

    candidates = [v for v in acc.values() if v['count'] >= 2 and v['total'] > ZERO]
    if not candidates:
        return None
    best = max(candidates, key=lambda v: (v['count'], v['total']))
    name, icon = _merchant_display_and_icon(best['merchant_key'], best['fallback_label'])
    out: dict[str, Any] = {
        'merchant_key': best['merchant_key'],
        'merchant': name,
        'icon': icon,
        'total': best['total'],
        'count': best['count'],
        'latest_date': best['latest_date'],
    }
    if best['latest_date']:
        out['month_param'] = best['latest_date'].strftime('%Y-%m')
    return out


def merchant_period_breakdown(
    period_qs: QuerySet[Expense],
    merchant_key: str,
    period_total: Decimal = ZERO,
) -> dict[str, Any]:
    """Compute exact Decimal spend summary & per-category split for one merchant within a scoped period_qs.

    Operates strictly on the caller-scoped queryset (tenant + _hides_investments already applied)
    and never queries global metadata when zero visible rows exist, preventing side-channel leaks.
    """
    ckey = _canonical_merchant_key(merchant_key)
    if not ckey:
        return {
            'merchant_key': '',
            'label': '',
            'icon': 'storefront',
            'net_total': ZERO,
            'gross_total': ZERO,
            'refunded_total': ZERO,
            'order_count': 0,
            'total_txn_count': 0,
            'share_pct': 0,
            'categories': [],
        }

    keys = merchant_key_variants(ckey)
    rows = list(
        period_qs.filter(merchant_key__in=keys, refund_of__isnull=True)
        .select_related('category', 'payment_source')
    )
    if not rows:
        return {
            'merchant_key': ckey,
            'label': ckey,
            'icon': 'storefront',
            'net_total': ZERO,
            'gross_total': ZERO,
            'refunded_total': ZERO,
            'order_count': 0,
            'total_txn_count': 0,
            'share_pct': 0,
            'categories': [],
        }

    fallback_label = next((e.merchant.strip() for e in rows if (e.merchant or '').strip()), ckey)
    label, icon = _merchant_display_and_icon(ckey, fallback_label)

    gross_total = ZERO
    debit_net_total = ZERO
    debit_refunds = ZERO
    credit_refunds = ZERO
    order_count = 0
    cat_acc: dict[int | None, dict[str, Any]] = {}

    for e in rows:
        if e.currency != 'INR':
            continue
        cat = e.category
        if e.direction == 'DEBIT' and not e.is_cash_park and (cat is None or cat.kind == 'SPEND'):
            order_count += 1
            gross_total += e.amount
            ref = e.refunded_amount or ZERO
            if ref > ZERO:
                debit_refunds += min(e.amount, ref)
            net = max(ZERO, e.amount - ref)
            debit_net_total += net
            cid = cat.pk if cat else None
            rec = cat_acc.get(cid)
            if rec is None:
                cat_acc[cid] = {
                    'id': cid,
                    'name': cat.name if cat else 'Uncategorised',
                    'icon': (cat.icon or 'category') if cat else 'help',
                    'hue': cat.hue if (cat and cat.hue is not None) else 230,
                    'total': net,
                    'count': 1,
                }
            else:
                rec['total'] += net
                rec['count'] += 1
        elif e.is_credit_refund and e.refund_of_id is None:
            credit_refunds += e.amount

    refunded_total = debit_refunds + credit_refunds
    net_total = max(ZERO, debit_net_total - credit_refunds)
    share_pct = round(net_total / period_total * 100) if (period_total > ZERO and net_total > ZERO) else 0

    categories = sorted(
        cat_acc.values(),
        key=lambda c: (-c['total'], -c['count'], c['name']),
    )
    for c in categories:
        c['pct'] = round(c['total'] / debit_net_total * 100) if debit_net_total > ZERO else 0

    return {
        'merchant_key': ckey,
        'label': label,
        'icon': icon,
        'net_total': net_total,
        'gross_total': gross_total,
        'refunded_total': refunded_total,
        'order_count': order_count,
        'total_txn_count': len(rows),
        'share_pct': share_pct,
        'categories': categories,
    }


def _sum(qs: QuerySet[Expense]) -> Decimal:
    """Net spend accounting for refunds: sum(amount - min(amount, refunded_amount))."""
    res = qs.aggregate(t=Sum(_net_amount_expr()))['t']
    return res or ZERO


def _spend(
    group: AccountGroup,
    start: datetime.date,
    end: datetime.date,
    mail_only: bool,
    hide_investments: bool = False,
) -> QuerySet[Expense]:
    qs = live(group).filter(txn_date__gte=start, txn_date__lte=end, currency='INR').filter(spend_q())
    if hide_investments:
        qs = qs.exclude(category__name=INVESTMENT_CATEGORY)
    return qs.filter(_mail_only_filter_q()) if mail_only else qs


def _same_day_last_year(d: datetime.date) -> datetime.date:
    try:
        return d.replace(year=d.year - 1)
    except ValueError:
        return d.replace(year=d.year - 1, day=28)


def _format_range_label(start: datetime.date, end: datetime.date) -> str:
    if start == end:
        return f'{start.day} {start.strftime("%b %Y")}'
    if start.year == end.year:
        if start.month == end.month:
            return f'{start.day}–{end.day} {end.strftime("%b %Y")}'
        return f'{start.day} {start.strftime("%b")} – {end.day} {end.strftime("%b %Y")}'
    return f'{start.day} {start.strftime("%b %Y")} – {end.day} {end.strftime("%b %Y")}'


def _period_summary(
    group: AccountGroup,
    start: datetime.date,
    end: datetime.date,
    p_start: datetime.date,
    p_end: datetime.date,
    label: str,
    prev_label: str,
    year: int,
    month: int,
    mail_only: bool = False,
    today: datetime.date | None = None,
    hide_investments: bool = False,
    is_month: bool = True,
) -> dict[str, Any]:
    """Calculate spend metrics, comparison against prior period, and category/EMI breakdown for [start, end]."""
    today = today or timezone.localdate()
    month_all = live(group).filter(txn_date__gte=start, txn_date__lte=end)
    if mail_only:
        month_all = month_all.filter(_mail_only_filter_q())
    if hide_investments:
        month_all = month_all.exclude(category__name=INVESTMENT_CATEGORY)

    qs = month_all.filter(currency='INR')
    spend_qs = qs.filter(spend_q())
    days = (end - start).days + 1
    net_expr = _net_amount_expr()
    if days <= 62:
        by_day: dict[int, Decimal] = defaultdict(lambda: ZERO)
        total = ZERO
        gross_total = ZERO
        debit_refunds = ZERO
        for d, amt, ref in spend_qs.values_list('txn_date', 'amount', 'refunded_amount'):
            gross_total += amt
            if ref and ref > ZERO:
                debit_refunds += ref
            if ref and ref >= amt:
                continue
            net = amt - (ref or ZERO)
            total += net
            idx = (d - start).days + 1
            if 1 <= idx <= days:
                by_day[idx] += net
        daily = [by_day.get(i, ZERO) for i in range(1, days + 1)]
    else:
        agg = spend_qs.aggregate(
            net=Sum(net_expr),
            gross=Sum('amount'),
            debit_refunds=Sum(
                Case(
                    When(refunded_amount__gt=ZERO, then=F('refunded_amount')),
                    default=ZERO,
                    output_field=models.DecimalField(max_digits=12, decimal_places=2),
                )
            ),
        )
        total = agg['net'] or ZERO
        gross_total = agg['gross'] or ZERO
        debit_refunds = agg['debit_refunds'] or ZERO
        daily = []

    prev_qs = _spend(group, p_start, p_end, mail_only, hide_investments=hide_investments)
    prev_days = (p_end - p_start).days + 1
    pace_active = is_month and start <= today <= end
    elapsed = today.day if pace_active else 0
    if prev_days <= 62:
        prev_by_day: dict[int, Decimal] = defaultdict(lambda: ZERO)
        prev_by_cat_acc: dict[str | None, Decimal] = defaultdict(lambda: ZERO)
        prev_total = ZERO
        for d, amt, ref, cat_name in prev_qs.values_list('txn_date', 'amount', 'refunded_amount', 'category__name'):
            if ref and ref >= amt:
                continue
            net = amt - (ref or ZERO)
            if (not pace_active) or d.day <= elapsed:
                prev_by_cat_acc[cat_name] += net
            prev_total += net
            idx = (d - p_start).days + 1
            if 1 <= idx <= prev_days:
                prev_by_day[idx] += net
        prev_daily = [prev_by_day.get(i, ZERO) for i in range(1, prev_days + 1)]
        prev_by_cat = dict(prev_by_cat_acc)
    else:
        prev_total = _sum(prev_qs)
        prev_daily = []
        compare_qs = prev_qs.filter(txn_date__day__lte=elapsed) if pace_active else prev_qs
        prev_by_cat = dict(compare_qs.values_list('category__name').annotate(t=Sum(net_expr)))

    # A calendar month in progress is compared with last month up to the same day, not its full total.
    pace = None
    if pace_active:
        prev_to_date = sum(prev_daily[:elapsed], ZERO)
        pace = {
            'day': elapsed,
            'days': days,
            'prev_to_date': prev_to_date,
            'delta': total - prev_to_date,
            'gap': abs(total - prev_to_date),
            'delta_pct': round((total - prev_to_date) / prev_to_date * 100) if prev_to_date else None,
            'projected': total + max(ZERO, prev_total - prev_to_date) if prev_total else None,
        }

    merchants, per_cat_merchants = _aggregate_merchants(
        spend_qs, total, top_overall=10, top_per_category=4,
    )

    categories = []
    for row in (
        spend_qs.values('category__id', 'category__name', 'category__icon', 'category__hue')
        .annotate(total=Sum(net_expr), count=Count('id'))
        .order_by('-total')
    ):
        cat_total = row['total'] or ZERO
        if cat_total <= ZERO:
            continue
        name = row['category__name'] or 'Uncategorised'
        prev = prev_by_cat.get(row['category__name']) or ZERO
        categories.append({
            'id': row['category__id'],
            'name': name,
            'icon': row['category__icon'] or 'help',
            'hue': row['category__hue'] if row['category__hue'] is not None else 230,
            'total': cat_total,
            'count': row['count'],
            'pct': round(cat_total / total * 100) if total else 0,
            'prev': prev,
            'delta': cat_total - prev,
            'gap': abs(cat_total - prev),
            'top_merchants': per_cat_merchants.get(row['category__id'], []),
        })

    members = _aggregate_members(spend_qs, total)
    sources = _aggregate_sources(spend_qs)

    risers = [c for c in categories if c['delta'] >= RISER_FLOOR]
    flexible = spend_qs.exclude(category__name__in=FIXED_CATEGORIES).exclude(is_emi=True)
    frequent = _top_frequent_merchant(flexible)

    flexible_q = (
        Q(currency='INR', direction='DEBIT', is_cash_park=False, is_emi=False)
        & (Q(category__isnull=True) | (Q(category__kind='SPEND') & ~Q(category__name__in=FIXED_CATEGORIES)))
    )
    summary_aggs = month_all.aggregate(
        credit_refunds=Sum('amount', filter=credit_refunds_q()),
        refund_count=Count('id', filter=all_refunds_q()),
        flexible_net=Sum(net_expr, filter=flexible_q),
        income=Sum(net_expr, filter=Q(currency='INR', direction='CREDIT', category__kind='INCOME')),
        transfers=Sum(net_expr, filter=Q(currency='INR', direction='DEBIT', is_cash_park=False, category__kind='TRANSFER')),
        uncategorised=Count('id', filter=Q(currency='INR', direction='DEBIT', is_cash_park=False, category__isnull=True)),
        from_statements=Count('id', filter=Q(currency='INR', source='STATEMENT')),
    )
    credit_refunds = summary_aggs['credit_refunds'] or ZERO
    refunded_total = debit_refunds + credit_refunds
    total = max(ZERO, total - credit_refunds)
    refund_count = summary_aggs['refund_count'] or 0

    # Credit card EMI metrics (single query split in Python)
    emi_rows = list(month_all.filter(is_emi=True, direction='DEBIT').select_related('payment_source'))
    ongoing_by_loan = defaultdict(lambda: {
        'ref': '', 'num': None, 'total_installments': None, 'pending_installments': None,
        'principal': ZERO, 'interest': ZERO, 'total': ZERO, 'payment_source': None,
        'item_id': None, 'items': []
    })
    converted_purchases = []
    for e in emi_rows:
        if e.emi_component == 'PURCHASE':
            converted_purchases.append(e)
            continue
        key = (e.emi_reference, e.emi_installment_num)
        rec = ongoing_by_loan[key]
        rec['ref'] = e.emi_reference
        rec['num'] = e.emi_installment_num
        if e.emi_total_installments and not rec['total_installments']:
            rec['total_installments'] = e.emi_total_installments
        if not rec['item_id']:
            rec['item_id'] = e.pk
        rec['payment_source'] = e.payment_source
        if e.emi_component == 'INTEREST':
            rec['interest'] += e.amount
        else:
            rec['principal'] += e.amount
        rec['total'] += e.amount
        rec['items'].append(e)

    missing_tenure_refs = {rec['ref'] for rec in ongoing_by_loan.values() if not rec['total_installments'] and rec['ref']}
    known_tenures: dict[str, int] = {}
    if missing_tenure_refs:
        known_tenures_qs = Expense.objects.filter(
            group=group, is_emi=True, emi_total_installments__isnull=False, emi_reference__in=missing_tenure_refs
        )
        if hide_investments:
            known_tenures_qs = known_tenures_qs.exclude(category__name=INVESTMENT_CATEGORY)
        known_tenures = dict(
            known_tenures_qs
            .order_by('updated_at')
            .values_list('emi_reference', 'emi_total_installments')
        )
    for rec in ongoing_by_loan.values():
        if not rec['total_installments'] and rec['ref'] in known_tenures:
            rec['total_installments'] = known_tenures[rec['ref']]
        if rec['total_installments'] and rec['num'] is not None:
            rec['pending_installments'] = max(0, rec['total_installments'] - rec['num'])

    ongoing_emis = sorted(ongoing_by_loan.values(), key=lambda x: -x['total'])
    emi_installments_total = sum((x['total'] for x in ongoing_emis), ZERO)

    converted_purchases.sort(key=lambda e: -e.amount)
    converted_total = sum((e.amount for e in converted_purchases), ZERO)

    emi_count = len(emi_rows)
    emi_summary = {
        'count': emi_count,
        'ongoing': ongoing_emis,
        'ongoing_total': emi_installments_total,
        'converted': converted_purchases,
        'converted_total': converted_total,
        'monthly_commitment': emi_installments_total,
    }

    return {
        'year': year,
        'month': month,
        'start': start,
        'end': end,
        'days': days,
        'label': label,
        'prev_label': prev_label,
        'total': total,
        'gross_total': gross_total,
        'refunded_total': refunded_total,
        'refund_count': refund_count,
        'emi_summary': emi_summary,
        'emi_count': emi_count,
        'prev_total': prev_total,
        'delta': total - prev_total,
        'delta_pct': round((total - prev_total) / prev_total * 100) if prev_total else None,
        'pace': pace,
        'per_day': (summary_aggs['flexible_net'] or ZERO) / (pace['day'] if pace else days),
        'biggest': flexible.select_related('category').order_by('-amount').first(),
        'frequent': frequent,
        'riser': max(risers, key=lambda c: c['delta']) if risers else None,
        'prev_daily': [float(v) for v in prev_daily],
        'income': summary_aggs['income'] or ZERO,
        'transfers': summary_aggs['transfers'] or ZERO,
        'count': sum(c['count'] for c in categories),
        'categories': categories,
        'members': members,
        'sources': sources,
        'merchants': merchants,
        'daily': [float(v) for v in daily],
        'flagged': list(month_all.filter(is_flagged=True).select_related('category', 'payment_source', 'member')
                        .order_by('-txn_date')),
        'uncategorised': summary_aggs['uncategorised'] or 0,
        'from_statements': summary_aggs['from_statements'] or 0,
        'foreign': list(month_all.exclude(currency='INR')
                        .values('currency').annotate(total=Sum('amount'), count=Count('id'))),
        'cash_park': cash_park_summary(group, start, end),
    }


def month_summary(
    group: AccountGroup,
    year: int,
    month: int,
    mail_only: bool = False,
    today: datetime.date | None = None,
    hide_investments: bool = False,
) -> dict[str, Any]:
    """Calculate comprehensive monthly metrics, pace against previous month, and category breakdown."""
    start, end = month_bounds(year, month)
    py, pm = shift_month(year, month, -1)
    p_start, p_end = month_bounds(py, pm)
    return _period_summary(
        group,
        start=start,
        end=end,
        p_start=p_start,
        p_end=p_end,
        label=start.strftime('%B %Y'),
        prev_label=p_start.strftime('%B'),
        year=year,
        month=month,
        mail_only=mail_only,
        today=today,
        hide_investments=hide_investments,
        is_month=True,
    )


def range_summary(
    group: AccountGroup,
    start: datetime.date,
    end: datetime.date,
    mail_only: bool = False,
    today: datetime.date | None = None,
    hide_investments: bool = False,
) -> dict[str, Any]:
    """Calculate spend metrics and category breakdown for an arbitrary inclusive [start, end] range."""
    if start > end:
        start, end = end, start
    span_days = (end - start).days + 1
    p_end = start - datetime.timedelta(days=1)
    p_start = p_end - datetime.timedelta(days=span_days - 1)
    return _period_summary(
        group,
        start=start,
        end=end,
        p_start=p_start,
        p_end=p_end,
        label=_format_range_label(start, end),
        prev_label=f'prev {span_days}d',
        year=end.year,
        month=end.month,
        mail_only=mail_only,
        today=today,
        hide_investments=hide_investments,
        is_month=False,
    )


def monthly_trend(
    group: AccountGroup,
    year: int,
    month: int,
    n: int = 6,
    mail_only: bool = False,
    today: datetime.date | None = None,
    hide_investments: bool = False,
) -> dict[str, Any]:
    """Spend for the n months ending at (year, month), oldest first."""
    today = today or timezone.localdate()
    sy, sm = shift_month(year, month, -(n - 1))
    _, end = month_bounds(year, month)
    net_expr = _net_amount_expr()
    totals = {
        (row['mo'].year, row['mo'].month): row['t'] or ZERO
        for row in _spend(group, datetime.date(sy, sm, 1), end, mail_only, hide_investments=hide_investments)
        .annotate(mo=TruncMonth('txn_date')).values('mo').annotate(t=Sum(net_expr))
    }
    out = []
    for i in range(n):
        y, m = shift_month(sy, sm, i)
        out.append({
            'year': y,
            'month': m,
            'param': f'{y:04d}-{m:02d}',
            'label': datetime.date(y, m, 1).strftime('%b'),
            'total': totals.get((y, m), ZERO),
            'partial': (y, m) == (today.year, today.month),
            'selected': (y, m) == (year, month),
        })
    complete = [t['total'] for t in out if not t['partial'] and t['total']]
    return {'months': out, 'avg': (sum(complete, ZERO) / len(complete)) if complete else ZERO}


def fy_summary(
    group: AccountGroup,
    fy_start: int,
    today: datetime.date | None = None,
    hide_investments: bool = False,
) -> dict[str, Any]:
    """Annual financial summary spanning the Indian FY (April to March)."""
    today = today or timezone.localdate()
    start, end = datetime.date(fy_start, 4, 1), datetime.date(fy_start + 1, 3, 31)
    qs = _spend(group, start, end, mail_only=False, hide_investments=hide_investments)
    net_expr = _net_amount_expr()
    month_keys = [shift_month(fy_start, 4, i) for i in range(12)]

    by_cat_month = defaultdict(lambda: defaultdict(lambda: ZERO))
    month_counts: dict[tuple[int, int], int] = defaultdict(int)
    month_cat_totals: dict[tuple[int, int], list[tuple[Decimal, str, str, int]]] = defaultdict(list)
    meta: dict[str, dict[str, Any]] = {}
    for row in (
        qs.values(
            'txn_date__year',
            'txn_date__month',
            'category__id',
            'category__name',
            'category__icon',
            'category__hue',
        ).annotate(t=Sum(net_expr), n=Count('id'))
    ):
        row_t = row['t'] or ZERO
        if row_t <= ZERO:
            continue
        name = row['category__name'] or 'Uncategorised'
        key = (row['txn_date__year'], row['txn_date__month'])
        icon = row['category__icon'] or 'help'
        hue = row['category__hue'] if row['category__hue'] is not None else 230
        by_cat_month[name][key] += row_t
        month_counts[key] += row['n']
        month_cat_totals[key].append((row_t, name, icon, hue))
        info = meta.setdefault(name, {
            'id': row['category__id'],
            'icon': icon,
            'count': 0,
            'hue': hue,
        })
        info['count'] += row['n']

    by_month = defaultdict(lambda: ZERO)
    for per_month in by_cat_month.values():
        for key, amount in per_month.items():
            by_month[key] += amount
    total = sum(by_month.values(), ZERO)
    total_count = sum(month_counts.values())

    months = []
    for y, m in month_keys:
        first = datetime.date(y, m, 1)
        m_total = by_month.get((y, m), ZERO)
        cat_candidates = month_cat_totals.get((y, m), [])
        top_c = max(cat_candidates, key=lambda x: x[0]) if cat_candidates else None
        months.append({
            'year': y,
            'month': m,
            'param': f'{y:04d}-{m:02d}',
            'label': first.strftime('%b'),
            'full_label': first.strftime('%B %Y'),
            'total': m_total,
            'count': month_counts.get((y, m), 0),
            'started': first <= today,
            'partial': (y, m) == (today.year, today.month),
            'top_cat': top_c[1] if top_c else '',
            'top_cat_icon': top_c[2] if top_c else '',
            'top_cat_hue': top_c[3] if top_c else 230,
        })
    started = [m for m in months if m['started'] and m['total']]
    complete = [m for m in started if not m['partial']]
    peak = max((m['total'] for m in months), default=ZERO)
    avg_month_val = (
        (sum((m['total'] for m in complete), ZERO) / len(complete))
        if complete
        else (started[0]['total'] if started else ZERO)
    )
    for m in months:
        m['bar'] = round(m['total'] / peak * 100) if peak else 0
        m['is_peak'] = bool(peak > ZERO and m['total'] == peak)
        m['vs_avg_pct'] = (
            round((m['total'] - avg_month_val) / avg_month_val * 100)
            if (avg_month_val > ZERO and m['started'] and m['total'] > ZERO)
            else None
        )

    # Previous FY over the same stretch of the year, so a part-finished FY compares fairly.
    cutoff = min(end, today)
    prev_qs = _spend(
        group, datetime.date(fy_start - 1, 4, 1), _same_day_last_year(cutoff), False,
        hide_investments=hide_investments,
    )
    prev_total = _sum(prev_qs)
    prev_by_cat = {
        (name or 'Uncategorised'): amt
        for name, amt in prev_qs.values_list('category__name').annotate(t=Sum(net_expr))
        if amt
    }

    merchants, per_cat_merchants = _aggregate_merchants(
        qs, total, top_overall=10, top_per_category=4,
    )
    for m_rec in merchants:
        if not m_rec['month_param']:
            m_rec['month_param'] = f'{fy_start:04d}-04'

    # Average over months since tracking began this FY, so a late start doesn't dilute it.
    first_data = next((i for i, m in enumerate(months) if m['total']), 0)
    months_elapsed = max(1, len([m for m in months[first_data:] if m['started']]))
    categories = []
    for name, per_month in sorted(by_cat_month.items(), key=lambda kv: -sum(kv[1].values(), ZERO)):
        cat_total = sum(per_month.values(), ZERO)
        series = [per_month.get(k, ZERO) for k in month_keys]
        top = max(series) or 1
        prev_cat = prev_by_cat.get(name, ZERO)
        delta_cat = cat_total - prev_cat
        spark_months = []
        for (y, m), v in zip(month_keys, series, strict=True):
            first = datetime.date(y, m, 1)
            spark_months.append({
                'label': first.strftime('%b'),
                'param': f'{y:04d}-{m:02d}',
                'amount': v,
                'pct': round(v / top * 100) if v else 0,
                'started': first <= today,
            })
        cat_id = meta[name]['id']
        categories.append({
            'name': name,
            **meta[name],
            'total': cat_total,
            'pct': round(cat_total / total * 100) if total else 0,
            'avg_month': cat_total / months_elapsed,
            'spark': [round(v / top * 100) for v in series],
            'spark_months': spark_months,
            'active_months': sum(1 for v in series if v > ZERO),
            'prev': prev_cat,
            'delta': delta_cat,
            'gap': abs(delta_cat),
            'top_merchants': per_cat_merchants.get(cat_id, []),
        })

    stack_names = [c['name'] for c in categories[:STACK_CATEGORIES]]
    stack = [
        {
            'label': c['name'],
            'hue': c['hue'],
            'values': [float(by_cat_month[c['name']].get(k, ZERO)) for k in month_keys],
        }
        for c in categories[:STACK_CATEGORIES]
    ]
    rest = [
        float(sum((v.get(k, ZERO) for n, v in by_cat_month.items() if n not in stack_names), ZERO))
        for k in month_keys
    ]
    if any(rest):
        stack.append({'label': 'Everything else', 'hue': None, 'values': rest})

    # Annual highlight insights (day-to-day burn, biggest buy, most visited, top riser)
    flexible = qs.exclude(category__name__in=FIXED_CATEGORIES).exclude(is_emi=True)
    elapsed_days = max(1, (min(end, today) - start).days + 1) if today >= start else 1
    per_day = (_sum(flexible) / Decimal(str(elapsed_days))) if total > ZERO else ZERO
    biggest = (
        flexible.select_related('category').order_by('-amount').first()
        or qs.select_related('category').order_by('-amount').first()
    )
    frequent = _top_frequent_merchant(flexible)
    risers = [c for c in categories if c['prev'] > ZERO and c['delta'] >= RISER_FLOOR]
    riser = max(risers, key=lambda c: c['delta']) if risers else None

    # Payment sources & household members breakdown
    sources = _aggregate_sources(qs, total, detailed=True, unknown_label='Manual / Cash & UPI')
    members = _aggregate_members(qs, total)

    subscriptions = subscription_summary(
        group, fy_start, qs=qs, today=today, month_keys=month_keys, hide_investments=hide_investments,
    )
    subscriptions['share_pct'] = round(float(subscriptions['total'] / total * 100), 1) if total > ZERO else 0
    low_candidates = complete if len(complete) >= 2 else (started if len(started) >= 2 else [])
    low_month = min(low_candidates, key=lambda m: m['total']) if low_candidates else None
    latest_active_month = started[-1]['param'] if started else f'{fy_start:04d}-04'

    return {
        'fy_start': fy_start,
        'start': start,
        'end': end,
        'label': fy_label(fy_start),
        'total': total,
        'count': total_count,
        'months': months,
        'started_months_count': len([m for m in months if m['started']]),
        'active_months_count': len(started),
        'complete_months_count': len(complete),
        'latest_month_param': latest_active_month,
        'categories': categories,
        'stack': stack,
        'avg_month': avg_month_val,
        'top_month': max(started, key=lambda m: m['total']) if started else None,
        'low_month': low_month,
        'per_day': per_day,
        'biggest': biggest,
        'biggest_month_param': biggest.txn_date.strftime('%Y-%m') if biggest else latest_active_month,
        'frequent': frequent,
        'riser': riser,
        'prev_label': fy_label(fy_start - 1),
        'prev_total': prev_total,
        'prev_delta': total - prev_total,
        'prev_gap': abs(total - prev_total),
        'prev_delta_pct': round((total - prev_total) / prev_total * 100) if prev_total else None,
        'in_progress': start <= today <= end,
        'merchants': merchants,
        'sources': sources,
        'members': members,
        'subscriptions': subscriptions,
        'cash_park': cash_park_summary(group, start, end),
    }


def available_fys(group: AccountGroup, hide_investments: bool = False) -> list[int]:
    """Return sorted list of available Indian FY start years for this household."""
    qs = live(group)
    if hide_investments:
        qs = qs.exclude(category__name=INVESTMENT_CATEGORY)
    years = {fy_start_year(d) for d in qs.dates('txn_date', 'month')}
    years.add(fy_start_year(timezone.localdate()))
    return sorted(years)
