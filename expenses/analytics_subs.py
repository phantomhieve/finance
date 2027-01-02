"""Recurring subscription analytics, tier-change detection, and 12-month cadence matrix."""
from __future__ import annotations

from collections import defaultdict
import datetime
from decimal import Decimal
import re
from typing import TYPE_CHECKING, Any

from django.db.models import F, Q, QuerySet
from django.utils import timezone

from .models import Expense, ManualSubscription

if TYPE_CHECKING:
    from tracker.models import AccountGroup

ZERO = Decimal('0')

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


def _match_ecosystem_subscription_brand(
    words: set[str],
    m_key: str,
    compact_raw: str,
) -> tuple[str, str] | None:
    """Resolve Google / Apple / Disney ecosystem descriptors into canonical service labels."""
    from .parsing import _is_google_gemini_descriptor

    if 'DISNEY' in words:
        return 'Disney+ Hotstar', 'tv'
    if ('GOOGLE' in words and ('GEMINI' in words or 'AI' in words)) or _is_google_gemini_descriptor(
        m_key or compact_raw, words,
    ):
        return 'Google Gemini', 'smart_toy'
    if 'GOOGLE' in words:
        if 'WORKSPACE' in words:
            return 'Google Workspace', 'cloud'
        if 'CLOUD' in words:
            return 'Google Cloud', 'cloud'
        if 'ONE' in words or 'STORAGE' in words:
            return 'Google One', 'cloud'
        if 'PLAY' in words:
            return 'Google Play', 'play_arrow'
    if 'APPLE' in words:
        if 'ONE' in words:
            return 'Apple One', 'phone_iphone'
        if 'ICLOUD' in words:
            return 'Apple iCloud', 'cloud'
        return 'Apple', 'phone_iphone'
    return None


def _resolve_subscription_service(e: Expense) -> tuple[str, str]:
    """Resolve normalized service display name and icon for a subscription expense."""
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

    eco_match = _match_ecosystem_subscription_brand(words, m_key, compact_raw)
    if eco_match is not None:
        return eco_match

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
    return q & Q(is_cash_park=False) & ~Q(channel='ATM')


def _new_service_bucket() -> dict[str, Any]:
    return {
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
    }


def _collect_subscription_charges(sub_expenses: list[Expense]) -> dict[str, Any]:
    """Group live FY subscription expenses by month and canonical service bucket."""
    by_month_items: dict[tuple[int, int], list[dict[str, Any]]] = defaultdict(list)
    by_service: dict[str, dict[str, Any]] = defaultdict(_new_service_bucket)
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

    return {
        'by_month_items': by_month_items,
        'by_service': by_service,
        'total_spend': total_spend,
        'total_count': total_count,
        'logged_msub_keys': logged_msub_keys,
        'linked_msub_months': linked_msub_months,
        'linked_msub_amounts': linked_msub_amounts,
        'seen_linked_exp_ids': seen_linked_exp_ids,
    }


def _enrich_manual_subscriptions(
    group: AccountGroup,
    start: datetime.date,
    end: datetime.date,
    today: datetime.date,
    month_keys: list[tuple[int, int]],
    collected: dict[str, Any],
    *,
    hide_investments: bool = False,
) -> tuple[list[ManualSubscription], list[Expense]]:
    """Attach current-month progress & link candidates to ManualSubscriptions and fill scheduled due months."""
    from .analytics import INVESTMENT_CATEGORY
    from .subscriptions import find_link_candidates, subscription_month_progress

    manual_qs = ManualSubscription.objects.filter(group=group).select_related('category', 'payment_source')
    if hide_investments:
        manual_qs = manual_qs.exclude(category__name=INVESTMENT_CATEGORY)
    manual_subs = list(manual_qs)
    cur_ym = (today.year, today.month)

    by_month_items = collected['by_month_items']
    by_service = collected['by_service']
    logged_msub_keys = collected['logged_msub_keys']
    linked_msub_months = collected['linked_msub_months']
    linked_msub_amounts = collected['linked_msub_amounts']
    seen_linked_exp_ids = collected['seen_linked_exp_ids']

    linked_rows_fy: list[Expense] = []
    # Also inspect all live linked DEBIT expenses (even if recategorised) so manual subscriptions never double-count.
    if manual_subs:
        linked_qs = Expense.objects.filter(
            group=group,
            is_deleted=False,
            direction='DEBIT',
            is_cash_park=False,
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
                is_cash_park=False,
                manual_subscription__isnull=True,
                txn_date__year=today.year,
                txn_date__month=today.month,
            )
            .exclude(source='MANUAL')
            .exclude(channel='ATM')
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
            collected['total_spend'] += msub.amount
            collected['total_count'] += 1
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

    return manual_subs, cur_month_debits


def _build_subscription_months(
    month_keys: list[tuple[int, int]],
    by_month_items: dict[tuple[int, int], list[dict[str, Any]]],
    total_spend: Decimal,
    today: datetime.date,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], Decimal, set[tuple[int, int]]]:
    """Assemble the 12-month subscription ledger rows plus started-month average and recency window."""
    months: list[dict[str, Any]] = []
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
    return months, started_months, avg_month, recent_month_keys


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


def _build_service_tier_timeline(
    svc_name: str,
    rec: dict[str, Any],
    month_keys: list[tuple[int, int]],
    today: datetime.date,
    recent_month_keys: set[tuple[int, int]],
    started_months_count: int,
) -> dict[str, Any]:
    """Build per-service cadence cells, price-change deltas, compressed tier runs, and monthly run-rate."""
    months_data: list[dict[str, Any]] = []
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
        run_rate_monthly = latest_amount if (is_recently_active or started_months_count <= 2) else ZERO

    return {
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
    }


def subscription_summary(
    group: AccountGroup,
    fy_start: int,
    qs: QuerySet[Expense] | None = None,
    today: datetime.date | None = None,
    month_keys: list[tuple[int, int]] | None = None,
    hide_investments: bool = False,
) -> dict[str, Any]:
    """Month-wise recurring subscription metrics and cadence matrix across the Indian FY."""
    from .analytics import _spend, shift_month

    today = today or timezone.localdate()
    start = datetime.date(fy_start, 4, 1)
    end = datetime.date(fy_start + 1, 3, 31)
    if qs is None:
        qs = _spend(group, start, end, mail_only=False, hide_investments=hide_investments)
    if month_keys is None:
        month_keys = [shift_month(fy_start, 4, i) for i in range(12)]

    sub_expenses = list(
        qs.filter(subscription_q())
        .filter(is_cash_park=False)
        .exclude(channel='ATM')
        .exclude(refunded_amount__gte=F('amount'), amount__gt=ZERO)
        .select_related('category', 'payment_source', 'manual_subscription', 'manual_subscription__category')
        .order_by('txn_date', 'id')
    )

    collected = _collect_subscription_charges(sub_expenses)
    manual_subs, cur_month_debits = _enrich_manual_subscriptions(
        group, start, end, today, month_keys, collected, hide_investments=hide_investments,
    )
    total_spend = collected['total_spend']
    total_count = collected['total_count']
    months, started_months, avg_month, recent_month_keys = _build_subscription_months(
        month_keys, collected['by_month_items'], total_spend, today,
    )

    services = [
        _build_service_tier_timeline(
            svc_name, rec, month_keys, today, recent_month_keys, len(started_months),
        )
        for svc_name, rec in sorted(collected['by_service'].items(), key=lambda kv: -kv[1]['total'])
    ]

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
