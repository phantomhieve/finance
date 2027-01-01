"""Financial calculation standards and analytics for expenses (monthly summaries, FY trends, pacing)."""
from __future__ import annotations

import calendar
import datetime
import re
from collections import defaultdict
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from django.db import models
from django.db.models import Case, Count, F, Q, QuerySet, Sum, When
from django.db.models.functions import TruncMonth
from django.utils import timezone

from pftracker.utils import fy_label
from .models import Expense, ManualSubscription, PaymentSource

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
    return Q(direction='DEBIT') & (Q(category__isnull=True) | Q(category__kind='SPEND'))


def credit_refunds_q() -> Q:
    """Filter Q for incoming CREDIT transactions that qualify as refunds (excludes transfers and card bill payments)."""
    return (
        Q(direction='CREDIT')
        & Q(paired_expense__isnull=True)
        & ~Q(category__kind='TRANSFER')
        & ~Q(category__name__in=('Credit Card Payment', 'Transfers'))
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
        if e.direction == 'DEBIT' and (cat is None or cat.kind == 'SPEND'):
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
    return qs.exclude(source='MANUAL') if mail_only else qs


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
        month_all = month_all.exclude(source='MANUAL')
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

    members = []
    for row in (spend_qs.values('member__id', 'member__first_name', 'member__username')
                .annotate(total=Sum(net_expr), count=Count('id')).order_by('-total')):
        if (row['total'] or ZERO) <= ZERO:
            continue
        members.append({
            'id': row['member__id'],
            'name': row['member__first_name'] or row['member__username'] or 'Shared / unassigned',
            'total': row['total'],
            'count': row['count'],
            'pct': round(row['total'] / total * 100) if total else 0,
        })

    sources = []
    source_rows = list(spend_qs.values('payment_source__id').annotate(total=Sum(net_expr), count=Count('id'))
                       .order_by('-total'))
    source_map = PaymentSource.objects.in_bulk([r['payment_source__id'] for r in source_rows if r['payment_source__id']])
    for row in source_rows:
        if (row['total'] or ZERO) <= ZERO:
            continue
        ps = source_map.get(row['payment_source__id'])
        sources.append({
            'name': ps.display_name if ps else 'Unknown / manual',
            'icon': ps.icon if ps else 'wallet',
            'total': row['total'],
            'count': row['count'],
        })

    risers = [c for c in categories if c['delta'] >= RISER_FLOOR]
    flexible = spend_qs.exclude(category__name__in=FIXED_CATEGORIES).exclude(is_emi=True)
    frequent = _top_frequent_merchant(flexible)

    flexible_q = (
        Q(currency='INR', direction='DEBIT', is_emi=False)
        & (Q(category__isnull=True) | (Q(category__kind='SPEND') & ~Q(category__name__in=FIXED_CATEGORIES)))
    )
    summary_aggs = month_all.aggregate(
        credit_refunds=Sum('amount', filter=credit_refunds_q()),
        refund_count=Count('id', filter=all_refunds_q()),
        flexible_net=Sum(net_expr, filter=flexible_q),
        income=Sum(net_expr, filter=Q(currency='INR', direction='CREDIT', category__kind='INCOME')),
        transfers=Sum(net_expr, filter=Q(currency='INR', direction='DEBIT', category__kind='TRANSFER')),
        uncategorised=Count('id', filter=Q(currency='INR', direction='DEBIT', category__isnull=True)),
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


SUBSCRIPTION_BRANDS: dict[str, tuple[str, str]] = {
    'NETFLIX': ('Netflix', 'tv'),
    'SPOTIFY': ('Spotify', 'headphones'),
    'HOTSTAR': ('Disney+ Hotstar', 'tv'),
    'JIOHOTSTAR': ('JioHotstar', 'tv'),
    'YOUTUBE': ('YouTube Premium', 'smart_display'),
    'GOOGLEGEMINI': ('Google Gemini', 'smart_toy'),
    'GEMINIADVANCED': ('Google Gemini', 'smart_toy'),
    'GEMINIPRO': ('Google Gemini', 'smart_toy'),
    'GEMINIULTRA': ('Google Gemini', 'smart_toy'),
    'GEMINIPLUS': ('Google Gemini', 'smart_toy'),
    'GEMINIAI': ('Google Gemini', 'smart_toy'),
    'GEMINIPLAN': ('Google Gemini', 'smart_toy'),
    'GOOGLEAI': ('Google Gemini', 'smart_toy'),
    'GOOGLEAIPRO': ('Google Gemini', 'smart_toy'),
    'GOOGLEAIULTRA': ('Google Gemini', 'smart_toy'),
    'GOOGLEAIPLUS': ('Google Gemini', 'smart_toy'),
    'GOOGLEONE': ('Google One', 'cloud'),
    'GOOGLEWORKSPACE': ('Google Workspace', 'cloud'),
    'GOOGLECLOUD': ('Google Cloud', 'cloud'),
    'GOOGLEPLAY': ('Google Play', 'play_arrow'),
    'APPLECOMBILL': ('Apple', 'phone_iphone'),
    'APPLECOM': ('Apple', 'phone_iphone'),
    'APPLEONE': ('Apple One', 'phone_iphone'),
    'ITUNES': ('Apple', 'music_note'),
    'ICLOUD': ('Apple iCloud', 'cloud'),
    'OPENAI': ('OpenAI', 'smart_toy'),
    'CHATGPT': ('OpenAI', 'smart_toy'),
    'CLAUDE': ('Claude', 'smart_toy'),
    'ANTHROPIC': ('Claude', 'smart_toy'),
    'PERPLEXITY': ('Perplexity', 'smart_toy'),
    'CURSOR': ('Cursor', 'code'),
    'MIDJOURNEY': ('Midjourney', 'palette'),
    'GITHUBCOPILOT': ('GitHub', 'terminal'),
    'GITHUB': ('GitHub', 'terminal'),
    'JETBRAINS': ('JetBrains', 'code'),
    'ELEVENLABS': ('ElevenLabs', 'graphic_eq'),
    'REPLIT': ('Replit', 'code'),
    'SUPERGROK': ('Grok', 'smart_toy'),
    'XAI': ('Grok', 'smart_toy'),
    'AMAZONPRIME': ('Amazon Prime', 'video_camera_front'),
    'PRIMEVIDEO': ('Prime Video', 'video_camera_front'),
    'AWS': ('AWS', 'cloud'),
    'AMAZONWEBSERVICES': ('AWS', 'cloud'),
    'AWSEMEA': ('AWS', 'cloud'),
    'AWSINDIA': ('AWS', 'cloud'),
    'MICROSOFT365': ('Microsoft 365', 'laptop_mac'),
    'OFFICE365': ('Microsoft 365', 'laptop_mac'),
    'MICROSOFT': ('Microsoft 365', 'laptop_mac'),
    'SONYLIV': ('SonyLIV', 'tv'),
    'ZEE5': ('ZEE5', 'tv'),
    'AUDIBLE': ('Audible', 'auto_stories'),
    'MEDIUMCOM': ('Medium', 'article'),
    'MEDIUM': ('Medium', 'article'),
    'ADOBE': ('Adobe', 'brush'),
    'CANVA': ('Canva', 'palette'),
    'NOTION': ('Notion', 'description'),
    'FIGMA': ('Figma', 'design_services'),
    'LINKEDINPREMIUM': ('LinkedIn Premium', 'work'),
    'LINKEDIN': ('LinkedIn Premium', 'work'),
    'DROPBOX': ('Dropbox', 'cloud'),
    'ZOOM': ('Zoom', 'videocam'),
    'SLACK': ('Slack', 'forum'),
    'CLOUDFLARE': ('Cloudflare', 'cloud'),
    'DIGITALOCEAN': ('DigitalOcean', 'dns'),
    'VERCEL': ('Vercel', 'cloud'),
    'YOUSTABLE': ('YouStable', 'dns'),
    'DUOLINGO': ('Duolingo', 'school'),
    'SUBSTACK': ('Substack', 'article'),
    'GRAMMARLY': ('Grammarly', 'edit_note'),
    'PROTONMAIL': ('Proton', 'shield'),
    'PROTONVPN': ('Proton', 'vpn_lock'),
    'NORDVPN': ('NordVPN', 'vpn_lock'),
    'EXPRESSVPN': ('ExpressVPN', 'vpn_lock'),
    '1PASSWORD': ('1Password', 'password'),
    'TIMESPRIME': ('Times Prime', 'loyalty'),
    'SWIGGYONE': ('Swiggy One', 'loyalty'),
    'ZOMATOGOLD': ('Zomato Gold', 'loyalty'),
    'CULTFIT': ('Cult.fit', 'fitness_center'),
    'STRAVA': ('Strava', 'directions_run'),
    'AIRTEL': ('Airtel', 'cell_tower'),
    'AIRTELMOBILE': ('Airtel', 'cell_tower'),
    'AIRTELBLACK': ('Airtel Black', 'cell_tower'),
    'AIRTELBROADBAND': ('Airtel Broadband', 'wifi'),
    'AIRTELXSTREAM': ('Airtel Broadband', 'wifi'),
    'JIO': ('Jio', 'cell_tower'),
    'JIOFIBER': ('JioFiber', 'wifi'),
    'ACTFIBERNET': ('ACT Fibernet', 'wifi'),
    'TATAPLAY': ('Tata Play', 'tv'),
    'HATHWAY': ('Hathway', 'wifi'),
    'VODAFONEIDEA': ('Vi', 'cell_tower'),
}

_SUBSCRIPTION_BRANDS_BY_LEN: list[tuple[str, tuple[str, str]]] = sorted(
    SUBSCRIPTION_BRANDS.items(), key=lambda kv: len(kv[0]), reverse=True,
)
_WHOLE_WORD_SUB_KEYS: frozenset[str] = frozenset({'JIO', 'XAI', 'ZOOM', 'ZEE5', 'MEDIUM', 'SLACK', 'CANVA', 'AWS'})
_TIER_SINGLE_TOKENS: frozenset[str] = frozenset({
    'pro', 'plus', 'ultra', 'max', 'basic', 'standard', 'premium', 'team',
    'enterprise', 'starter', 'plan', 'tier', 'monthly', 'annual', 'yearly',
    'subscription', 'sub', 'renewal', 'add-on', 'addon', 'top-up', 'topup',
    'billing', 'membership',
})
_TIER_TWO_WORD_TOKENS: frozenset[tuple[str, str]] = frozenset({
    ('add', 'on'),
    ('top', 'up'),
})
_PRICE_CHANGE_MIN_ABS = Decimal('10.00')
_PRICE_CHANGE_MIN_RATIO = Decimal('0.02')


def _is_meaningful_price_change(prev_amt: Decimal, cur_amt: Decimal) -> bool:
    """Return True when two monthly amounts differ beyond small forex/GST rounding jitter."""
    if prev_amt <= ZERO or cur_amt <= ZERO:
        return False
    diff = abs(cur_amt - prev_amt)
    return diff > _PRICE_CHANGE_MIN_ABS and diff > (prev_amt * _PRICE_CHANGE_MIN_RATIO)


def _is_tier_amount_token(token: str) -> bool:
    """Return True when token is a trailing numeric/INR plan amount (e.g. '1800', '₹1,800.00')."""
    s = token[1:] if token.startswith('₹') else token
    if not s or not s[0].isdecimal():
        return False
    int_part, sep, frac_part = s.partition('.')
    if sep and (not frac_part or not frac_part.isdecimal()):
        return False
    return all(ch.isdecimal() or ch == ',' for ch in int_part)


def _prev_token_bounds(text: str, limit: int) -> tuple[int, int] | None:
    """Return (start, end) of the last non-whitespace token strictly before index limit."""
    end = limit
    while end > 0 and text[end - 1].isspace():
        end -= 1
    if end == 0:
        return None
    start = end
    while start > 0 and not text[start - 1].isspace():
        start -= 1
    return start, end


def _strip_tier_suffix(name: str) -> str:
    """Strip trailing plan-tier qualifiers (e.g. 'Acme Pro'/'Acme Ultra' -> 'Acme') when a base name remains."""
    raw = (name or '').strip()
    if not raw:
        return ''
    # Backward O(N) token scan with O(1) memory avoids regex backtracking completely.
    # Only tokens preceded by whitespace (start > 0) are eligible for stripping.
    end = len(raw)
    while True:
        bounds = _prev_token_bounds(raw, end)
        if bounds is None or bounds[0] == 0:
            break
        tok_start, tok_end = bounds
        tok = raw[tok_start:tok_end].lower()
        if tok in _TIER_SINGLE_TOKENS or _is_tier_amount_token(tok):
            end = tok_start
            continue
        if tok in ('on', 'up'):
            prev_bounds = _prev_token_bounds(raw, tok_start)
            if (
                prev_bounds is not None
                and prev_bounds[0] > 0
                and tok_start - prev_bounds[1] == 1
                and (raw[prev_bounds[0]:prev_bounds[1]].lower(), tok) in _TIER_TWO_WORD_TOKENS
            ):
                end = prev_bounds[0]
                continue
        break
    cleaned = raw[:end].rstrip().strip(' -·:')
    return cleaned if len(cleaned) >= 2 else raw


def _resolve_subscription_service(e: Expense) -> tuple[str, str]:
    """Resolve normalized service display name and icon for a subscription expense."""
    from .parsing import _is_google_gemini_descriptor

    m_key = (e.merchant_key or '').strip().upper()
    if m_key in SUBSCRIPTION_BRANDS:
        return SUBSCRIPTION_BRANDS[m_key]

    raw_text = f'{e.merchant} {e.merchant_raw}'.upper()
    words = set(re.findall(r'[A-Z0-9]+', raw_text))
    compact_raw = re.sub(r'[^A-Z0-9]', '', raw_text)

    for brand_key, (name, icon) in _SUBSCRIPTION_BRANDS_BY_LEN:
        if len(brand_key) <= 4 or brand_key in _WHOLE_WORD_SUB_KEYS:
            if brand_key in words or m_key == brand_key:
                return name, icon
        elif brand_key in m_key or brand_key in compact_raw:
            return name, icon

    if 'DISNEY' in words:
        return 'Disney+ Hotstar', 'tv'
    if 'GOOGLE' in words and ('GEMINI' in words or 'AI' in words):
        return 'Google Gemini', 'smart_toy'
    if _is_google_gemini_descriptor(m_key or compact_raw, words):
        return 'Google Gemini', 'smart_toy'
    if 'GOOGLE' in words and 'WORKSPACE' in words:
        return 'Google Workspace', 'cloud'
    if 'GOOGLE' in words and 'CLOUD' in words:
        return 'Google Cloud', 'cloud'
    if 'GOOGLE' in words and ('ONE' in words or 'STORAGE' in words):
        return 'Google One', 'cloud'
    if 'GOOGLE' in words and 'PLAY' in words:
        return 'Google Play', 'play_arrow'
    if 'APPLE' in words and 'ONE' in words:
        return 'Apple One', 'phone_iphone'
    if 'APPLE' in words and 'ICLOUD' in words:
        return 'Apple iCloud', 'cloud'
    if 'APPLE' in words:
        return 'Apple', 'phone_iphone'

    name = e.merchant.strip() if e.merchant else ''
    if not name and e.merchant_raw:
        name = e.merchant_raw.strip()
    if name and e.category_id and e.category and 'subscription' in e.category.name.lower():
        name = _strip_tier_suffix(name)
    if not name:
        name = 'Subscription'
    icon = e.icon or 'subscriptions'
    return name, icon


def subscription_q() -> Q:
    """Shared Q filter identifying recurring subscription & telecom/broadband expenses."""
    q = (
        Q(category__name__icontains='subscription')
        | Q(merchant_key__in=SUBSCRIPTION_BRANDS.keys())
        | Q(dedupe_key__startswith='msub:')
        | Q(manual_subscription__isnull=False)
    )
    for term in (
        'netflix', 'spotify', 'hotstar', 'jiohotstar', 'youtube', 'openai', 'chatgpt',
        'google gemini', 'google one', 'google ai', 'google workspace', 'google cloud',
        'claude', 'anthropic', 'perplexity', 'cursor', 'midjourney',
        'icloud', 'apple one', 'microsoft 365', 'sonyliv', 'zee5', 'audible',
        'swiggy one', 'zomato gold', 'times prime',
        'prime video', 'amazon prime', 'airtel', 'jiofiber', 'act fibernet', 'tata play',
    ):
        q |= Q(merchant__icontains=term)
    return q


def subscription_summary(
    group: AccountGroup,
    fy_start: int,
    qs: QuerySet[Expense] | None = None,
    today: datetime.date | None = None,
    month_keys: list[tuple[int, int]] | None = None,
    hide_investments: bool = False,
) -> dict[str, Any]:
    """Month-wise recurring subscription metrics and cadence matrix across the Indian FY."""
    today = today or timezone.localdate()
    start = datetime.date(fy_start, 4, 1)
    end = datetime.date(fy_start + 1, 3, 31)
    if qs is None:
        qs = _spend(group, start, end, mail_only=False, hide_investments=hide_investments)
    if month_keys is None:
        month_keys = [shift_month(fy_start, 4, i) for i in range(12)]

    sub_q = subscription_q()

    sub_expenses = list(
        qs.filter(sub_q)
        .exclude(refunded_amount__gte=F('amount'), amount__gt=ZERO)
        .select_related('category', 'payment_source', 'manual_subscription', 'manual_subscription__category')
        .order_by('txn_date', 'id')
    )

    by_month_items: dict[tuple[int, int], list[dict[str, Any]]] = defaultdict(list)
    by_service: dict[str, dict[str, Any]] = defaultdict(lambda: {
        'name': '',
        'icon': 'subscriptions',
        'total': ZERO,
        'count': 0,
        'latest_amount': ZERO,
        'by_month': defaultdict(lambda: ZERO),
        'actual_by_month': defaultdict(lambda: ZERO),
        'charges_by_month': defaultdict(list),
        'merchants_seen': set(),
        'is_manual': False,
        'manual_id': None,
        'manual_sub': None,
        'category_name': '',
        'frequency_label': '',
        'logged_months': set(),
    })

    total_spend = ZERO
    total_count = 0
    logged_msub_keys: set[str] = set()
    linked_msub_months: dict[tuple[int, int, int], str] = {}
    linked_msub_amounts: dict[int, dict[tuple[int, int], Decimal]] = defaultdict(lambda: defaultdict(lambda: ZERO))

    seen_linked_exp_ids: set[int] = set()
    for e in sub_expenses:
        net = max(ZERO, e.amount - (e.refunded_amount or ZERO))
        if net <= ZERO:
            continue
        if e.dedupe_key and e.dedupe_key.startswith('msub:'):
            logged_msub_keys.add(e.dedupe_key)
        key = (e.txn_date.year, e.txn_date.month)
        if e.manual_subscription_id:
            seen_linked_exp_ids.add(e.pk)
            prev_mode = linked_msub_months.get((e.manual_subscription_id, key[0], key[1]))
            cur_mode = 'CASH' if e.source == 'MANUAL' else 'ONLINE'
            linked_msub_months[(e.manual_subscription_id, key[0], key[1])] = (
                cur_mode if prev_mode is None or prev_mode == cur_mode else 'MIXED'
            )
            linked_msub_amounts[e.manual_subscription_id][key] += net
            svc_name = e.manual_subscription.name
            svc_icon = e.manual_subscription.icon
        else:
            svc_name, svc_icon = _resolve_subscription_service(e)
        item = {
            'id': e.pk,
            'service': svc_name,
            'merchant': e.merchant,
            'icon': svc_icon,
            'amount': net,
            'txn_date': e.txn_date,
            'day_label': e.txn_date.strftime('%d %b'),
            'payment_source': e.payment_source.display_name if e.payment_source else '',
            'category_name': e.category.name if e.category else '',
            'is_manual': bool(e.manual_subscription_id or (e.dedupe_key and e.dedupe_key.startswith('msub:'))),
        }
        by_month_items[key].append(item)
        total_spend += net
        total_count += 1

        rec = by_service[svc_name]
        rec['name'] = svc_name
        rec['icon'] = svc_icon
        rec['total'] += net
        rec['count'] += 1
        rec['latest_amount'] = net
        rec['by_month'][key] += net
        rec['actual_by_month'][key] += net
        rec['charges_by_month'][key].append({
            'id': e.pk,
            'amount': net,
            'day_label': item['day_label'],
            'merchant': e.merchant,
            'is_scheduled': False,
        })
        if e.merchant:
            rec['merchants_seen'].add(e.merchant)
        if e.category and not rec['category_name']:
            rec['category_name'] = e.category.name
        rec['logged_months'].add(key)

    manual_qs = ManualSubscription.objects.filter(group=group).select_related('category', 'payment_source')
    if hide_investments:
        manual_qs = manual_qs.exclude(category__name=INVESTMENT_CATEGORY)
    manual_subs = list(manual_qs)
    cur_ym = (today.year, today.month)
    from .subscriptions import find_link_candidates, subscription_month_progress

    linked_rows_fy: list[Expense] = []
    # Also inspect all live linked DEBIT expenses (even if recategorised) so manual subscriptions never double-count.
    if manual_subs:
        linked_qs = Expense.objects.filter(
            group=group,
            is_deleted=False,
            direction='DEBIT',
            txn_date__gte=start,
            txn_date__lte=end,
        ).filter(
            Q(manual_subscription_id__in=[s.pk for s in manual_subs]) | Q(dedupe_key__startswith='msub:')
        ).select_related('category', 'payment_source').order_by('txn_date', 'id')
        if hide_investments:
            linked_qs = linked_qs.exclude(category__name=INVESTMENT_CATEGORY)
        linked_rows_fy = list(linked_qs)
        for exp in linked_rows_fy:
            if exp.dedupe_key and exp.dedupe_key.startswith('msub:'):
                logged_msub_keys.add(exp.dedupe_key)
            if exp.manual_subscription_id and exp.pk not in seen_linked_exp_ids:
                seen_linked_exp_ids.add(exp.pk)
                m_id = exp.manual_subscription_id
                ym_k = (exp.txn_date.year, exp.txn_date.month)
                prev_mode = linked_msub_months.get((m_id, ym_k[0], ym_k[1]))
                cur_mode = 'CASH' if exp.source == 'MANUAL' else 'ONLINE'
                if prev_mode is None:
                    linked_msub_months[(m_id, ym_k[0], ym_k[1])] = cur_mode
                elif prev_mode != cur_mode:
                    linked_msub_months[(m_id, ym_k[0], ym_k[1])] = 'MIXED'
                net_m = max(ZERO, exp.net_amount)
                if net_m > ZERO:
                    linked_msub_amounts[m_id][ym_k] = linked_msub_amounts[m_id].get(ym_k, ZERO) + net_m

    cur_month_debits: list[Expense] = []
    if any(msub.is_active and msub.due_in_month(today.year, today.month) for msub in manual_subs):
        cur_month_debits = list(
            Expense.objects.filter(
                group=group,
                is_deleted=False,
                direction='DEBIT',
                manual_subscription__isnull=True,
                txn_date__year=today.year,
                txn_date__month=today.month,
            )
            .exclude(source='MANUAL')
            .select_related('category', 'payment_source')
            .order_by('-txn_date', '-id')
        )
        if hide_investments:
            cur_month_debits = [e for e in cur_month_debits if not (e.category and e.category.name == INVESTMENT_CATEGORY)]

    for msub in manual_subs:
        prog = subscription_month_progress(
            msub, today.year, today.month, linked_expenses=linked_rows_fy, hide_investments=hide_investments,
        )
        now_status = prog['status']
        msub.current_month_status = now_status
        msub.logged_this_month = now_status != 'PENDING'
        msub.current_month_paid = prog['paid_total']
        msub.current_month_remaining = prog['remaining']
        msub.current_month_progress_pct = prog['progress_pct']
        msub.current_month_payment_count = prog['payment_count']
        msub.current_month_linked = prog['linked_expenses']
        msub.current_month_has_placeholder = prog['has_manual_placeholder']

        msub_actuals = linked_msub_amounts.get(msub.pk, {})
        ordered_actual_months = [ym for ym in month_keys if msub_actuals.get(ym, ZERO) > ZERO]
        # Avoid falsely flagging an in-progress partial current month as a permanent plan downgrade.
        completed_actual_months = [
            ym for ym in ordered_actual_months
            if not (ym == cur_ym and now_status == 'PARTIAL')
        ]
        latest_linked = (
            msub_actuals[completed_actual_months[-1]]
            if completed_actual_months
            else (msub_actuals[ordered_actual_months[-1]] if ordered_actual_months else None)
        )
        msub.latest_linked_amount = latest_linked
        msub.current_month_amount = prog['paid_total'] if prog['paid_total'] > ZERO else None
        msub.has_amount_change = bool(
            completed_actual_months
            and latest_linked is not None
            and _is_meaningful_price_change(msub.amount, latest_linked)
        )
        msub.amount_delta = (latest_linked - msub.amount) if msub.has_amount_change and latest_linked is not None else ZERO
        msub.amount_delta_abs = abs(msub.amount_delta)

        is_due_now = msub.is_active and msub.due_in_month(today.year, today.month)
        if is_due_now and now_status in ('PENDING', 'PARTIAL'):
            msub.link_candidates = find_link_candidates(
                msub,
                today.year,
                today.month,
                month_expenses=cur_month_debits,
                remaining_amount=prog['remaining'],
                hide_investments=hide_investments,
            )
            msub.has_online_replacement = False
        elif is_due_now and now_status == 'CASH' and prog['has_manual_placeholder']:
            msub.link_candidates = find_link_candidates(
                msub,
                today.year,
                today.month,
                month_expenses=cur_month_debits,
                remaining_amount=msub.amount,
                strict_only=True,
                hide_investments=hide_investments,
            )
            msub.has_online_replacement = bool(msub.link_candidates)
        else:
            msub.link_candidates = []
            msub.has_online_replacement = False
        if not msub.is_active:
            continue
        rec = by_service[msub.name]
        rec['name'] = msub.name
        rec['icon'] = msub.icon
        rec['is_manual'] = True
        rec['manual_id'] = msub.pk
        rec['manual_sub'] = msub
        rec['category_name'] = msub.category.name if msub.category else (rec['category_name'] or 'Subscriptions')
        rec['frequency_label'] = msub.get_frequency_display()
        if rec['latest_amount'] == ZERO:
            rec['latest_amount'] = msub.amount
        for y, m in month_keys:
            if (y, m) > cur_ym or not msub.due_in_month(y, m):
                continue
            dkey = f'msub:{msub.pk}:{y:04d}-{m:02d}'
            if dkey in logged_msub_keys or (msub.pk, y, m) in linked_msub_months or (y, m) in rec['logged_months']:
                continue
            day_num = min(msub.billing_day or 1, 28)
            sched_date = datetime.date(y, m, day_num)
            key = (y, m)
            by_month_items[key].append({
                'id': None,
                'manual_id': msub.pk,
                'service': msub.name,
                'merchant': msub.name,
                'icon': msub.icon,
                'amount': msub.amount,
                'txn_date': sched_date,
                'day_label': sched_date.strftime('%d %b'),
                'payment_source': msub.payment_source.display_name if msub.payment_source else 'Manual',
                'category_name': msub.category.name if msub.category else '',
                'is_manual': True,
                'is_scheduled': True,
            })
            total_spend += msub.amount
            total_count += 1
            rec['total'] += msub.amount
            rec['count'] += 1
            # Never overwrite an actual linked charge's latest_amount with an unlogged scheduled placeholder.
            if not rec['actual_by_month']:
                rec['latest_amount'] = msub.amount
            rec['by_month'][key] += msub.amount
            rec['charges_by_month'][key].append({
                'id': None,
                'amount': msub.amount,
                'day_label': sched_date.strftime('%d %b'),
                'merchant': msub.name,
                'is_scheduled': True,
            })

    months = []
    for y, m in month_keys:
        first = datetime.date(y, m, 1)
        m_items = by_month_items.get((y, m), [])
        m_total = sum((it['amount'] for it in m_items), ZERO)
        months.append({
            'year': y,
            'month': m,
            'param': f'{y:04d}-{m:02d}',
            'label': first.strftime('%b'),
            'full_label': first.strftime('%B %Y'),
            'total': m_total,
            'count': len(m_items),
            'items': m_items,
            'started': first <= today,
            'partial': (y, m) == (today.year, today.month),
        })

    started_months = [m for m in months if m['started']]
    active_months_count = max(1, len(started_months))
    avg_month = (total_spend / Decimal(str(active_months_count))).quantize(Decimal('0.01')) if started_months else ZERO
    recent_month_keys = {
        (m['year'], m['month']) for m in started_months[-2:]
    } if started_months else set()

    def _compute_search_query(svc_name: str, merchants_seen: set[str], msub_obj: ManualSubscription | None) -> str:
        if not merchants_seen:
            return (msub_obj.match_keyword or svc_name) if msub_obj else svc_name
        low_svc = svc_name.lower()
        if all(low_svc in m.lower() for m in merchants_seen):
            return svc_name
        if len(merchants_seen) == 1:
            return next(iter(merchants_seen))
        token_sets = [set(re.findall(r'[a-z0-9]+', m.lower())) for m in merchants_seen]
        common = set.intersection(*token_sets) if token_sets else set()
        meaningful_common = [w for w in sorted(common, key=len, reverse=True) if len(w) >= 3]
        if meaningful_common:
            return meaningful_common[0]
        if msub_obj and msub_obj.match_keyword:
            return msub_obj.match_keyword
        return svc_name

    services = []
    for svc_name, rec in sorted(by_service.items(), key=lambda kv: -kv[1]['total']):
        months_data = []
        months_active = 0
        prev_actual_amt: Decimal | None = None
        actual_series: list[tuple[str, str, Decimal, str]] = []
        all_paid_series: list[tuple[str, str, Decimal, str]] = []

        for y, m in month_keys:
            amt = rec['by_month'].get((y, m), ZERO)
            actual_amt = rec['actual_by_month'].get((y, m), ZERO)
            is_paid = amt > ZERO
            is_scheduled = is_paid and actual_amt == ZERO
            if is_paid:
                months_active += 1
            first = datetime.date(y, m, 1)
            mo_label = first.strftime('%b')
            mo_param = f'{y:04d}-{m:02d}'

            changed_from_prev = ''
            prev_amount: Decimal | None = None
            delta_from_prev: Decimal | None = None
            if is_paid and not is_scheduled:
                if prev_actual_amt is not None and _is_meaningful_price_change(prev_actual_amt, amt):
                    changed_from_prev = 'up' if amt > prev_actual_amt else 'down'
                    prev_amount = prev_actual_amt
                    delta_from_prev = amt - prev_actual_amt
                prev_actual_amt = amt
                actual_series.append((mo_label, mo_param, amt, changed_from_prev))
            if is_paid:
                all_paid_series.append((mo_label, mo_param, amt, changed_from_prev))

            charges = rec['charges_by_month'].get((y, m), [])
            months_data.append({
                'year': y,
                'month': m,
                'param': mo_param,
                'label': mo_label,
                'amount': amt,
                'paid': is_paid,
                'started': first <= today,
                'is_scheduled': is_scheduled,
                'charge_count': len(charges),
                'changed_from_prev': changed_from_prev,
                'prev_amount': prev_amount,
                'delta_from_prev': delta_from_prev,
                'delta_from_prev_abs': abs(delta_from_prev) if delta_from_prev is not None else ZERO,
            })

        # Compute variable-tier / plan-change metrics strictly from actual paid months when present.
        series = actual_series or all_paid_series
        latest_amount = series[-1][2] if series else rec['latest_amount']
        latest_month_label = series[-1][0] if series else ''
        min_amount = min((amt for _, _, amt, _ in series), default=latest_amount)
        max_amount = max((amt for _, _, amt, _ in series), default=latest_amount)

        previous_amount: Decimal | None = None
        for _, _, amt, _ in reversed(series[:-1]):
            if _is_meaningful_price_change(amt, latest_amount):
                previous_amount = amt
                break

        price_delta: Decimal | None = None
        price_delta_abs = ZERO
        price_delta_pct: int | None = None
        change_direction = ''
        if previous_amount is not None:
            price_delta = latest_amount - previous_amount
            price_delta_abs = abs(price_delta)
            price_delta_pct = int((price_delta * Decimal('100') / previous_amount).quantize(Decimal('1')))
            change_direction = 'up' if price_delta > ZERO else 'down'

        has_price_change = bool(change_direction) or _is_meaningful_price_change(min_amount, max_amount)

        # Build run-length compressed plan timeline (e.g. Oct ₹1,800 -> Nov ₹6,000 or Apr-Jul ₹1,800 -> Aug-Nov ₹6,000)
        tier_runs: list[dict[str, Any]] = []
        for mo_lbl, mo_param, amt, chg in series:
            if tier_runs and not _is_meaningful_price_change(tier_runs[-1]['amount'], amt):
                run = tier_runs[-1]
                run['end_label'] = mo_lbl
                run['months_label'] = f"{run['start_label']}–{mo_lbl}"
                run['count'] += 1
                run['amount'] = amt
            else:
                tier_runs.append({
                    'start_label': mo_lbl,
                    'end_label': mo_lbl,
                    'months_label': mo_lbl,
                    'param': mo_param,
                    'amount': amt,
                    'count': 1,
                    'changed': chg,
                })

        avg_active_month = (
            (rec['total'] / Decimal(str(months_active))).quantize(Decimal('0.01'))
            if months_active
            else ZERO
        )
        msub_obj = rec['manual_sub']
        if msub_obj is not None:
            if msub_obj.frequency == 'QUARTERLY':
                run_rate_monthly = (latest_amount / Decimal('3')).quantize(Decimal('0.01'))
            elif msub_obj.frequency == 'YEARLY':
                run_rate_monthly = (latest_amount / Decimal('12')).quantize(Decimal('0.01'))
            else:
                run_rate_monthly = latest_amount
        else:
            is_recently_active = any(
                (mv['year'], mv['month']) in recent_month_keys and mv['paid']
                for mv in months_data
            )
            run_rate_monthly = latest_amount if (is_recently_active or len(started_months) <= 2) else ZERO

        services.append({
            'name': svc_name,
            'icon': rec['icon'],
            'total': rec['total'],
            'count': rec['count'],
            'latest_amount': latest_amount,
            'latest_month_label': latest_month_label,
            'previous_amount': previous_amount,
            'price_delta': price_delta,
            'price_delta_abs': price_delta_abs,
            'price_delta_pct': price_delta_pct,
            'change_direction': change_direction,
            'has_price_change': has_price_change,
            'min_amount': min_amount,
            'max_amount': max_amount,
            'avg_active_month': avg_active_month,
            'tier_runs': tier_runs,
            'run_rate_monthly': run_rate_monthly,
            'search_query': _compute_search_query(svc_name, rec['merchants_seen'], msub_obj),
            'months_active': months_active,
            'months_data': months_data,
            'is_manual': rec['is_manual'],
            'manual_id': rec['manual_id'],
            'category_name': rec['category_name'],
            'frequency_label': rec['frequency_label'],
        })

    price_changed_count = sum(1 for s in services if s['has_price_change'])
    current_monthly_run_rate = sum((s['run_rate_monthly'] for s in services), ZERO)

    return {
        'total': total_spend,
        'count': total_count,
        'services_count': len(services),
        'avg_month': avg_month,
        'current_monthly_run_rate': current_monthly_run_rate,
        'price_changed_count': price_changed_count,
        'months': months,
        'services': services,
        'auto_services': [s for s in services if not s['is_manual']],
        'manual_subscriptions': manual_subs,
        'manual_monthly_commitment': sum((s.monthly_equivalent for s in manual_subs if s.is_active), ZERO),
        'pending_this_month_count': sum(
            1 for s in manual_subs
            if s.is_active
            and s.current_month_status in ('PENDING', 'PARTIAL')
            and s.due_in_month(today.year, today.month)
        ),
        'partial_this_month_count': sum(
            1 for s in manual_subs
            if s.is_active
            and s.current_month_status == 'PARTIAL'
            and s.due_in_month(today.year, today.month)
        ),
        'unlinked_month_expenses': cur_month_debits[:25],
        'has_subscriptions': total_spend > ZERO or len(sub_expenses) > 0 or len(manual_subs) > 0,
    }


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
        for (y, m), v in zip(month_keys, series):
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
    source_rows = [
        r for r in (
            qs.values('payment_source__id')
            .annotate(total=Sum(net_expr), count=Count('id'))
            .order_by('-total')
        )
        if (r['total'] or ZERO) > ZERO
    ]
    source_map = PaymentSource.objects.in_bulk([r['payment_source__id'] for r in source_rows if r['payment_source__id']])
    top_source_total = source_rows[0]['total'] if source_rows else ZERO
    sources = []
    for row in source_rows:
        ps = source_map.get(row['payment_source__id'])
        s_tot = row['total'] or ZERO
        sources.append({
            'name': ps.display_name if ps else 'Manual / Cash & UPI',
            'short_name': ps.short_name if ps else 'Manual / UPI',
            'icon': ps.icon if ps else 'wallet',
            'kind': ps.kind if ps else 'MANUAL',
            'total': s_tot,
            'count': row['count'],
            'pct': round(s_tot / total * 100) if total else 0,
            'bar': round(s_tot / top_source_total * 100) if top_source_total else 0,
        })

    members = []
    for row in (
        qs.values('member__id', 'member__first_name', 'member__username')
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
            'pct': round(m_tot / total * 100) if total else 0,
        })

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
    }


def available_fys(group: AccountGroup, hide_investments: bool = False) -> list[int]:
    """Return sorted list of available Indian FY start years for this household."""
    qs = live(group)
    if hide_investments:
        qs = qs.exclude(category__name=INVESTMENT_CATEGORY)
    years = {d.year if d.month >= 4 else d.year - 1 for d in qs.dates('txn_date', 'month')}
    today = timezone.localdate()
    years.add(today.year if today.month >= 4 else today.year - 1)
    return sorted(years)
