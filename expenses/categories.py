"""Expense category definitions, automated rule resolution, conflict detection, and UPI ambiguity triage."""
from __future__ import annotations

import datetime
import logging
import re
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import transaction
from django.db.models import Count, F
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver
from django.utils import timezone

from . import ai
from .analytics import INVESTMENT_CATEGORY, SUBSCRIPTION_BRANDS
from .knowledge import MULTI_CATEGORY_PLATFORM_KEYS
from .models import Expense, ExpenseCategory, ManualSubscription, MerchantRule
from .parsing import (
    NON_SUBSCRIPTION_RETAIL_KEYS,
    _GEMINI_RETAIL_EXCLUSIONS,
    _is_google_gemini_descriptor,
    brand_category,
    canonical_merchant_key,
    classify_upi_payee,
    is_cc_bill_payment,
)

if TYPE_CHECKING:
    from tracker.models import AccountGroup, User

logger = logging.getLogger(__name__)

# Core system/accounting categories that must not be deleted/renamed by users.
SYSTEM_CATEGORIES: frozenset[str] = frozenset({
    'Credit Card Payment',
    'Transfers',
    'Investments',
})

_GENERIC_MERCHANT_KEYS: frozenset[str] = frozenset({'', 'UNKNOWN', 'UNKNOWNMERCHANT', 'UNKNOWNPAYEE'})

# Bare payment gateways / wallets that proxy arbitrary underlying merchants — never auto-cache AI rules
# or collapse distinct transactions under one bucket.
_BARE_GATEWAY_KEYS: frozenset[str] = frozenset({
    'RAZORPAY', 'RZP', 'PAYU', 'PYU', 'CASHFREE', 'BILLDESK', 'CCAVENUE',
    'JUSPAY', 'EASEBUZZ', 'PINELABS', 'PAYTM', 'PHONEPE', 'GPAY',
    'GOOGLEPAY', 'BHARATPE', 'INSTAMOJO', 'STRIPE', 'MOBIKWIK', 'FREECHARGE',
})

_PERSONAL_VPA_KEY_SUFFIXES: tuple[str, ...] = (
    'OKHDFCBANK', 'OKICICI', 'OKAXIS', 'OKSBI', 'PTHDFC', 'PTAXIS',
    'PTSBI', 'PTYES', 'AIRTEL', 'PAYTM', 'YBL', 'IBL', 'AXL', 'UPI', 'APL', 'JIO',
)

_GENERIC_SUBJECT_PHRASES: frozenset[str] = frozenset({
    'update on your hdfc bank credit card',
    'update on your hdfc bank debit card',
    'update on your hdfc bank account',
    'hdfc bank instaalert',
    'icici bank credit card transaction alert',
    'icici bank transaction alert',
    'sbi card transaction alert',
    'axis bank transaction alert',
    'kotak bank transaction alert',
    'transaction alert',
    'debit alert',
    'credit alert',
    'account update',
    'card alert',
})

_GENERIC_SUBJECT_PREFIXES: tuple[str, ...] = (
    'update on your ',
    'transaction alert on your ',
    'transaction alert for your ',
    'debit alert on your ',
    'credit alert on your ',
)

_SUBJECT_PREFIX_RE = re.compile(
    r'^(?:fwd|fw|re|alert|important|notification|update|instaalert)\s*[:\-–—]\s*',
    re.I,
)


def _is_masked_or_personal_vpa(label: str, key: str) -> bool:
    """Return True for masked/personal UPI VPA labels or numeric-suffix VPA keys (strictly O(N))."""
    low = (label or '').strip().lower()
    if low.startswith('upi · ') or '@' in low:
        return True
    k = (key or '').strip().upper()
    for suffix in _PERSONAL_VPA_KEY_SUFFIXES:
        if k.endswith(suffix) and len(k) > len(suffix):
            prefix = k[:-len(suffix)]
            if len(prefix) >= 3 and prefix[-3:].isdigit():
                return True
    return False


def _compact_subject(subject: str | None) -> str:
    """Strip standard bank alert boilerplate from email_subject and cap at 100 chars (strictly O(N))."""
    s = ' '.join((subject or '').split()).strip()
    if not s:
        return ''
    for _ in range(2):
        nxt = _SUBJECT_PREFIX_RE.sub('', s).strip()
        if nxt == s:
            break
        s = nxt
    low = s.lower()
    if not low or low in _GENERIC_SUBJECT_PHRASES:
        return ''
    if any(low.startswith(p) and len(low) <= len(p) + 22 for p in _GENERIC_SUBJECT_PREFIXES):
        return ''
    return s[:100]

_CC_BILL_CREDIT_KEYWORDS = (
    'credit card bill', 'credit card payment', 'card payment',
    'bill payment', 'payment received', 'auto-debit', 'autopay', 'vpa club@axisb',
)
# Strictly linear O(N) cue detectors for genuine refunds/reversals/cashback (avoids false hits on "investment returns").
_REFUND_CREDIT_RE = re.compile(
    r'\b(?:refund(?:s|ed|ing)?|revers(?:al|als|ed)|cash[\s\-]?back|charge[\s\-]?back'
    r'|credit[\s\-]?note|(?:order|item|product|purchase)\s+return)\b',
    re.I,
)
_REFUND_WITH_REWARD_RE = re.compile(
    r'\b(?:refund(?:s|ed|ing)?|revers(?:al|als|ed)|cash[\s\-]?back|charge[\s\-]?back'
    r'|credit[\s\-]?note|reward(?:s)?|(?:order|item|product|purchase)\s+return)\b',
    re.I,
)
_HUF_MARKER_RE = re.compile(r'\bhuf\b', re.I)
_ALPHA_WORD_RE = re.compile(r'[a-z]+')
_MEMBER_TOKENS_CACHE_TTL = 300


def has_refund_credit_cue(
    merchant: str = '',
    merchant_raw: str = '',
    email_subject: str = '',
    notes: str = '',
    *,
    include_rewards: bool = False,
) -> bool:
    """Return True when a credit carries an explicit refund, cashback, reversal, chargeback, or credit-note cue."""
    combined = f'{merchant or ""} {merchant_raw or ""} {email_subject or ""} {notes or ""}'
    rx = _REFUND_WITH_REWARD_RE if include_rewards else _REFUND_CREDIT_RE
    return bool(rx.search(combined))


def _member_tokens_cache_key(group_id: int) -> str:
    return f'exp_group_member_tokens:{group_id}'


def _get_group_member_name_tokens(group: AccountGroup) -> list[tuple[list[str], list[str]]]:
    """Return cached (first_name_tokens, last_name_tokens) pairs for members of *group*."""
    key = _member_tokens_cache_key(group.pk)
    created = getattr(group, 'created_at', None)
    stamp = created.isoformat() if created is not None else ''
    cached = cache.get(key)
    if isinstance(cached, tuple) and len(cached) == 2 and cached[0] == stamp:
        return cached[1]
    token_pairs: list[tuple[list[str], list[str]]] = []
    for first_name, last_name in group.members.values_list('first_name', 'last_name'):
        f_tokens = [w for w in _ALPHA_WORD_RE.findall((first_name or '').lower()) if len(w) >= 3]
        l_tokens = [w for w in _ALPHA_WORD_RE.findall((last_name or '').lower()) if len(w) >= 3]
        if f_tokens or l_tokens:
            token_pairs.append((f_tokens, l_tokens))
    cache.set(key, (stamp, token_pairs), timeout=_MEMBER_TOKENS_CACHE_TTL)
    return token_pairs


def _invalidate_group_member_tokens(group_id: int | None) -> None:
    if group_id is not None:
        cache.delete(_member_tokens_cache_key(group_id))


@receiver(post_save, sender=get_user_model())
def _clear_member_tokens_on_user_save(sender, instance, **kwargs) -> None:
    _invalidate_group_member_tokens(getattr(instance, 'group_id', None))


@receiver(post_delete, sender=get_user_model())
def _clear_member_tokens_on_user_delete(sender, instance, **kwargs) -> None:
    _invalidate_group_member_tokens(getattr(instance, 'group_id', None))


def _is_household_member_or_huf_credit(expense: Expense) -> bool:
    """Return True when a non-card CREDIT sender matches an HUF or a household member's full name."""
    raw = f'{expense.merchant or ""} {expense.merchant_raw or ""}'.strip()
    if not raw:
        return False
    if _HUF_MARKER_RE.search(raw):
        return True
    if not expense.group_id:
        return False
    sender_words = set(_ALPHA_WORD_RE.findall(raw.lower()))
    if not sender_words:
        return False
    for f_tokens, l_tokens in _get_group_member_name_tokens(expense.group):
        if f_tokens and l_tokens:
            if all(tok in sender_words for tok in f_tokens) and all(tok in sender_words for tok in l_tokens):
                return True
        elif len(f_tokens) >= 2 and all(tok in sender_words for tok in f_tokens):
            return True
    return False


@dataclass(frozen=True)
class LearnResult:
    """Outcome of a user category assignment on an Expense and its MerchantRule."""

    refiled: int = 0
    rule_status: str = 'unchanged'  # 'learned' | 'updated' | 'conflicted' | 'txn_only' | 'unchanged' | 'skipped'
    conflict_categories: list[str] = field(default_factory=list)


def get_default_categories() -> list[tuple[str, str, str, int]]:
    """Return default category specifications loaded from CategoryTemplate in database."""
    from .knowledge import get_category_templates

    return get_category_templates()


class _DefaultCategoriesProxy(list):
    """Backwards-compatible dynamic list proxy that retrieves categories from CategoryTemplate in database."""

    def __iter__(self):
        return iter(get_default_categories())

    def __len__(self):
        return len(get_default_categories())

    def __getitem__(self, idx):
        return get_default_categories()[idx]


# Dynamic list proxy so external references (e.g. services.py) pull directly from DB
DEFAULT_CATEGORIES = _DefaultCategoriesProxy()


def _seeded_cache_key(group: AccountGroup) -> str:
    created = getattr(group, 'created_at', None)
    stamp = created.isoformat() if created is not None else ''
    return f'exp_cats_seeded_v2:{group.pk}:{stamp}'


def ensure_default_categories(group: AccountGroup) -> None:
    """Ensure standard system categories exist for this household group from CategoryTemplate in database."""
    cache_key = _seeded_cache_key(group)
    if cache.get(cache_key):
        return

    templates = get_default_categories()
    existing = set(ExpenseCategory.objects.filter(group=group).values_list('name', flat=True))
    missing = [
        ExpenseCategory(
            group=group,
            name=name,
            kind=kind,
            icon=icon,
            hue=hue,
            sort_order=idx * 10 + 10,
        )
        for idx, (name, kind, icon, hue) in enumerate(templates)
        if name not in existing
    ]
    if missing:
        ExpenseCategory.objects.bulk_create(missing, ignore_conflicts=True)
    if templates:
        cache.set(cache_key, True, timeout=300)


def categories_by_name(group: AccountGroup) -> dict[str, ExpenseCategory]:
    """Return map of category name -> ExpenseCategory model instance."""
    ensure_default_categories(group)
    return {c.name: c for c in ExpenseCategory.objects.filter(group=group)}


def _rule_for(group: AccountGroup, merchant_key: str) -> MerchantRule | None:
    if not merchant_key or merchant_key in _GENERIC_MERCHANT_KEYS:
        return None
    return MerchantRule.objects.select_related('category').filter(group=group, merchant_key=merchant_key).first()


def _is_cc_bill_payment(expense: Expense) -> bool:
    return bool(
        is_cc_bill_payment(
            expense.merchant_raw or '',
            merchant=expense.merchant or '',
            merchant_key=expense.merchant_key or '',
            raw_hint=expense.email_subject or '',
        )
    )


def _classify_upi_payee(expense: Expense) -> str:
    """Return 'CC_BILL' | 'MERCHANT' | 'AMBIGUOUS_UPI' via parsing.classify_upi_payee."""
    return classify_upi_payee(
        expense.merchant_raw or '',
        merchant=expense.merchant or '',
        merchant_key=expense.merchant_key or '',
        raw_hint=expense.email_subject or '',
    )


def is_ambiguous_upi_debit(
    expense: Expense,
    *,
    active_rule_keys: set[str] | None = None,
) -> bool:
    """Return True when an unsettled UPI DEBIT is an opaque/P2P VPA that should ask 'Expense or Transfer?'."""
    if expense.is_deleted or expense.direction != 'DEBIT' or expense.channel != 'UPI':
        return False
    if expense.category_id is not None or expense.category_source in ('USER', 'MATCH', 'RULE'):
        return False
    if expense.manual_subscription_id is not None or expense.paired_expense_id is not None:
        return False

    mkey = expense.merchant_key or ''
    if mkey and mkey not in _GENERIC_MERCHANT_KEYS:
        if active_rule_keys is not None:
            if mkey in active_rule_keys:
                return False
        else:
            rule = _rule_for(expense.group, mkey)
            if rule and not rule.is_conflicted:
                return False

    if brand_category(mkey, f'{expense.merchant} {expense.merchant_raw}'):
        return False

    return _classify_upi_payee(expense) == 'AMBIGUOUS_UPI'


def mark_ambiguous_upi_pending(
    group: AccountGroup,
    since_date: datetime.date | None = None,
) -> int:
    """Flag unsettled, uncategorised ambiguous UPI debits for 1-tap 'Expense or Transfer?' triage."""
    qs = Expense.objects.filter(
        group=group,
        is_deleted=False,
        direction='DEBIT',
        channel='UPI',
        category__isnull=True,
        category_source='NONE',
        review_reason='',
        manual_subscription__isnull=True,
        paired_expense__isnull=True,
    )
    if since_date is not None:
        qs = qs.filter(txn_date__gte=since_date)
    candidates = list(qs)
    if not candidates:
        return 0

    rules = list(MerchantRule.objects.filter(group=group).values_list('merchant_key', 'is_conflicted'))
    active_rule_keys = {k for k, conflicted in rules if not conflicted}
    conflicted_keys = {k for k, conflicted in rules if conflicted}

    now = timezone.now()
    to_update: list[Expense] = []
    marked_upi = 0
    for e in candidates:
        if e.merchant_key and e.merchant_key in conflicted_keys:
            e.review_reason = 'RULE_CONFLICT'
            e.updated_at = now
            to_update.append(e)
        elif is_ambiguous_upi_debit(e, active_rule_keys=active_rule_keys):
            e.review_reason = 'UPI_AMBIGUOUS'
            e.updated_at = now
            to_update.append(e)
            marked_upi += 1

    if to_update:
        Expense.objects.bulk_update(to_update, ['review_reason', 'updated_at'])
    return marked_upi


def categorise_expense(expense: Expense, cats: dict[str, ExpenseCategory] | None = None) -> None:
    """Assign a category without AI: learned rule → built-in brand/keyword → credit default.

    - MerchantRule lookup applies to DEBIT rows so DEBIT spend rules never hijack CREDIT refunds.
    - Conflicted rules act as a circuit breaker: stop immediately (no BrandKnowledge/Keyword fallback)
      and set ``review_reason='RULE_CONFLICT'`` so the user is asked.
    - Leaves category None (source NONE) when nothing matches so settlement / UPI triage / AI can handle it.
    """
    cats = cats or categories_by_name(expense.group)
    if getattr(expense, 'is_cash_park', False):
        return

    if expense.direction == 'DEBIT':
        mkey = (expense.merchant_key or '').strip().upper()
        canon_key = canonical_merchant_key(mkey)
        is_multi_platform = mkey in MULTI_CATEGORY_PLATFORM_KEYS or canon_key in MULTI_CATEGORY_PLATFORM_KEYS
        rule = _rule_for(expense.group, expense.merchant_key)
        if rule:
            if rule.is_conflicted:
                expense.category = None
                expense.category_source = 'NONE'
                expense.category_confidence = None
                expense.review_reason = 'RULE_CONFLICT'
                return
            if not (rule.source == 'AI' and is_multi_platform):
                expense.category = rule.category
                expense.category_source = 'RULE' if rule.source == 'USER' else 'AI'
                expense.category_confidence = 1.0 if rule.source == 'USER' else None
                expense.review_reason = ''
                MerchantRule.objects.filter(pk=rule.pk).update(hits=F('hits') + 1)
                return

        is_card_spend = bool(expense.payment_source and expense.payment_source.kind == 'CREDIT_CARD')
        if not is_card_spend and _is_cc_bill_payment(expense):
            name = 'Credit Card Payment'
        else:
            name = brand_category(expense.merchant_key, f'{expense.merchant} {expense.merchant_raw}')

        if name and name in cats:
            expense.category = cats[name]
            expense.category_source = 'KEYWORD'
            expense.category_confidence = 0.7
            expense.review_reason = ''
            return

        # Prior household Subscriptions history fallback (only reached when no MerchantRule
        # — active OR conflicted — exists and no brand/keyword matched). Handles variable-tier
        # renewals (e.g. ₹1,800 -> ₹6,000) for smaller/custom SaaS tools that were previously
        # categorized under Subscriptions without hijacking multi-purpose retail stores.
        if (
            mkey
            and mkey not in _GENERIC_MERCHANT_KEYS
            and mkey not in NON_SUBSCRIPTION_RETAIL_KEYS
            and 'Subscriptions' in cats
        ):
            prior_qs = Expense.objects.filter(
                group=expense.group,
                is_deleted=False,
                direction='DEBIT',
                merchant_key=mkey,
                category__isnull=False,
            )
            if expense.pk:
                prior_qs = prior_qs.exclude(pk=expense.pk)
            has_prior_sub = prior_qs.filter(
                category__name='Subscriptions',
                category_source__in=('USER', 'RULE', 'KEYWORD', 'AI'),
            ).exists()
            if has_prior_sub:
                has_conflicting_user = prior_qs.filter(
                    category_source='USER',
                ).exclude(category__name='Subscriptions').exists()
                if not has_conflicting_user:
                    expense.category = cats['Subscriptions']
                    expense.category_source = 'RULE'
                    expense.category_confidence = 0.85
                    expense.review_reason = ''
        return

    # CREDIT direction: never apply a DEBIT spend rule; distinguish genuine refunds,
    # credit card bill payments, and bank/HUF/P2P transfers cleanly.
    name: str | None = None
    if expense.refund_of_id is not None:
        name = 'Refunds'
    else:
        combined = f'{expense.merchant} {expense.merchant_raw} {expense.email_subject} {expense.notes}'.lower()
        is_refund_kw = has_refund_credit_cue(
            expense.merchant, expense.merchant_raw, expense.email_subject, expense.notes,
        )
        is_explicit_cc = _is_cc_bill_payment(expense) or any(kw in combined for kw in _CC_BILL_CREDIT_KEYWORDS)
        is_card = bool(expense.payment_source and expense.payment_source.kind == 'CREDIT_CARD')
        brand_hit = brand_category(expense.merchant_key, f'{expense.merchant} {expense.merchant_raw}')
        if is_refund_kw:
            name = 'Refunds'
        elif is_explicit_cc:
            name = 'Credit Card Payment'
            if not expense.merchant or expense.merchant in ('Unknown merchant', 'Unknown'):
                expense.merchant = 'Credit Card Bill Payment'
        elif not is_card and _is_household_member_or_huf_credit(expense):
            name = 'Transfers'
        elif brand_hit and brand_hit in cats:
            # Transfer/investment brands (CRED/Cheq/Zerodha/Groww) keep their transfer category;
            # known retail/spend brands (Amazon, Meesho, Flipkart, Swiggy, Zomato, Blinkit, MakeMyTrip, ...)
            # are Refunds on both cards and bank accounts.
            name = brand_hit if cats[brand_hit].kind == 'TRANSFER' else 'Refunds'
        elif is_card:
            name = 'Credit Card Payment'
            if not expense.merchant or expense.merchant in ('Unknown merchant', 'Unknown'):
                expense.merchant = 'Credit Card Bill Payment'
        else:
            # Bank account / HUF / P2P / NEFT / IMPS / RTGS / salary / dividend deposits without a
            # refund cue, refund_of link, or known retail SPEND brand are Transfers (never Refunds).
            name = 'Transfers'

    if name and name in cats:
        expense.category = cats[name]
        expense.category_source = 'KEYWORD'
        expense.category_confidence = 0.7
        expense.review_reason = ''


def _user_examples(group: AccountGroup, limit: int = 40) -> list[list[str]]:
    """Collect recent non-conflicted user-confirmed SPEND merchant → category examples for few-shot AI."""
    examples: list[list[str]] = []
    seen_keys: set[str] = set()
    conflicted_keys = set(
        MerchantRule.objects.filter(group=group, is_conflicted=True).values_list('merchant_key', flat=True)
    )
    multi_user_cat_keys = set(
        Expense.objects.filter(
            group=group,
            is_deleted=False,
            direction='DEBIT',
            category_source='USER',
            category__isnull=False,
        )
        .exclude(merchant_key='')
        .values('merchant_key')
        .annotate(n_cats=Count('category_id', distinct=True))
        .filter(n_cats__gt=1)
        .values_list('merchant_key', flat=True)
    )
    conflicted_keys |= multi_user_cat_keys

    rules = (
        MerchantRule.objects.filter(
            group=group,
            source='USER',
            is_conflicted=False,
            category__kind='SPEND',
        )
        .select_related('category')
        .order_by('-updated_at')[:limit * 2]
    )
    for r in rules:
        key = (r.merchant_key or (r.merchant_label or '').strip().upper()).strip().upper()
        label = (r.merchant_label or r.merchant_key or '').strip()
        if (
            not key
            or key in seen_keys
            or key in conflicted_keys
            or key in _GENERIC_MERCHANT_KEYS
            or key in _BARE_GATEWAY_KEYS
            or _is_masked_or_personal_vpa(label, key)
        ):
            continue
        seen_keys.add(key)
        examples.append([label, r.category.name])
        if len(examples) >= limit:
            return examples

    if len(examples) < limit:
        manual_rows = (
            Expense.objects.filter(
                group=group,
                is_deleted=False,
                direction='DEBIT',
                category_source='USER',
                category__isnull=False,
                category__kind='SPEND',
            )
            .exclude(merchant='')
            .select_related('category')
            .order_by('-updated_at')[:limit * 3]
        )
        for e in manual_rows:
            key = (e.merchant_key or e.merchant.strip().upper()).strip().upper()
            canon_key = canonical_merchant_key(key)
            if (
                not key
                or key in seen_keys
                or key in conflicted_keys
                or canon_key in conflicted_keys
                or key in _GENERIC_MERCHANT_KEYS
                or key in _BARE_GATEWAY_KEYS
                or key in MULTI_CATEGORY_PLATFORM_KEYS
                or canon_key in MULTI_CATEGORY_PLATFORM_KEYS
                or _is_masked_or_personal_vpa(e.merchant, key)
            ):
                continue
            seen_keys.add(key)
            examples.append([e.merchant, e.category.name])
            if len(examples) >= limit:
                break

    return examples


_RECURRING_SIGNAL_RE = re.compile(
    r'\b(auto[\s\-]?pay|auto[\s\-]?debit|e[\s\-]?mandate|mandate|standing\s+instruction|'
    r'si\s+hub|subscription|renewal|recurring|membership|workspace|cloud|saas)\b',
    re.I,
)


def _recurring_hints(group: AccountGroup, eligible: list[Expense], generic_keys: set[str] | frozenset[str]) -> dict[int, str]:
    """Build compact recurrence & plan-tier-change hints for AI categorisation from prior months & mandate signals."""
    real_keys = {e.merchant_key for e in eligible if e.merchant_key and e.merchant_key not in generic_keys}
    history_by_key: dict[str, list[tuple[tuple[int, int], Decimal, str]]] = defaultdict(list)
    if real_keys:
        hist_rows = (
            Expense.objects.filter(
                group=group,
                is_deleted=False,
                direction='DEBIT',
                merchant_key__in=real_keys,
            )
            .values_list('merchant_key', 'txn_date', 'amount', 'category__name')
            .order_by('-txn_date')[:500]
        )
        for mk, dt, amt, cat_name in hist_rows:
            history_by_key[mk].append(((dt.year, dt.month), amt, cat_name or ''))

    active_manual_subs = list(
        ManualSubscription.objects.filter(group=group, is_active=True)
        .select_related('category')
        .only('id', 'name', 'match_keyword', 'amount', 'category_id', 'category__name')
    )

    hints: dict[int, str] = {}
    for e in eligible:
        if e.direction != 'DEBIT':
            continue
        parts: list[str] = []
        mkey = (e.merchant_key or '').strip().upper()
        if mkey and mkey in history_by_key and e.amount > 0:
            cur_ym = (e.txn_date.year, e.txn_date.month)
            other_rows = [
                (ym, amt, cat_name)
                for ym, amt, cat_name in history_by_key[mkey]
                if ym != cur_ym and amt > 0
            ]
            similar_months = {
                ym for ym, amt, _ in other_rows
                if abs(amt - e.amount) <= e.amount * Decimal('0.15')
            }
            if similar_months:
                n = len(similar_months)
                parts.append(f"billed ~₹{int(round(e.amount))} in {n} other month{'s' if n != 1 else ''}")
            elif other_rows and mkey not in NON_SUBSCRIPTION_RETAIL_KEYS:
                # Detect cross-month variable-tier plan changes (e.g. ₹1,800 -> ₹6,000) without flagging busy retail.
                counts_by_month: dict[tuple[int, int], int] = defaultdict(int)
                for ym, _, _ in other_rows:
                    counts_by_month[ym] += 1
                sub_prior = [row for row in other_rows if row[2] == 'Subscriptions']
                low_cadence = max(counts_by_month.values(), default=0) <= 2
                if sub_prior:
                    prev_ym, prev_amt, _ = sub_prior[0]
                    mo_lbl = datetime.date(prev_ym[0], prev_ym[1], 1).strftime('%b %Y')
                    parts.append(
                        f"previously billed ₹{int(round(prev_amt))} in {mo_lbl} (Subscriptions) "
                        f"— amount changed to ₹{int(round(e.amount))} (possible plan tier change)"
                    )
                elif low_cadence and e.amount >= Decimal('20'):
                    prev_ym, prev_amt, _ = other_rows[0]
                    if prev_amt > 0 and Decimal('0.10') * prev_amt <= e.amount <= Decimal('15') * prev_amt:
                        n_mo = len(counts_by_month)
                        parts.append(
                            f"billed monthly in {n_mo} other month{'s' if n_mo != 1 else ''} "
                            f"at ₹{int(round(prev_amt))} → now ₹{int(round(e.amount))} (possible plan tier change)"
                        )

        # Hint if merchant or notes match an active household ManualSubscription (full, partial, or tier change),
        # using word-boundary matching for non-VPA tokens and blocking retail/non-subscription false hits.
        if active_manual_subs:
            from .subscriptions import _split_keywords

            raw_text = f'{e.merchant or ""} {e.merchant_raw or ""} {e.notes or ""}'
            raw_low = raw_text.lower()
            raw_words = set(re.findall(r'[A-Z0-9]+', raw_text.upper()))
            vpa_haystack = f'{raw_low} {(e.merchant_key or "").lower()}'
            notes_low = (e.notes or '').strip().lower()
            inferred_cat = (
                None if mkey in SUBSCRIPTION_BRANDS else brand_category(mkey, f'{e.merchant or ""} {e.merchant_raw or ""}')
            )
            for msub in active_manual_subs:
                sub_cat_name = msub.category.name if msub.category_id and msub.category else 'Subscriptions'
                kw_tokens = _split_keywords(msub.match_keyword)
                name_tok = (msub.name or '').strip().lower()
                tokens_to_check = [t.lower() for t in kw_tokens]
                if len(name_tok) >= 3 and name_tok not in tokens_to_check:
                    tokens_to_check.append(name_tok)
                matched_sub_hint = False
                for token in tokens_to_check:
                    if len(token) < 3:
                        continue
                    if '@' in token:
                        if token in vpa_haystack:
                            matched_sub_hint = True
                            break
                        continue
                    if mkey in NON_SUBSCRIPTION_RETAIL_KEYS:
                        continue
                    if inferred_cat and inferred_cat != sub_cat_name and not notes_low:
                        continue
                    if (
                        'gemini' in token
                        and mkey != 'GOOGLEGEMINI'
                        and ((raw_words & _GEMINI_RETAIL_EXCLUSIONS) or not _is_google_gemini_descriptor(mkey, raw_words))
                    ):
                        continue
                    if re.search(rf'(?<![a-z0-9]){re.escape(token)}(?![a-z0-9])', raw_low):
                        matched_sub_hint = True
                        break
                if matched_sub_hint:
                    amt_note = f'₹{int(round(msub.amount))}/mo'
                    partial_cue = ' (possible partial payment)' if e.amount < msub.amount else ''
                    parts.append(
                        f"matches household subscription '{msub.name}' "
                        f"(#{msub.pk}, {sub_cat_name}, {amt_note}){partial_cue}"
                    )
                    break
            else:
                # If user wrote descriptive notes on an uncategorised/UPI debit (e.g. "partial for househelp" / "advance"),
                # attach unpaid/partial household commitments so AI can map subscription_id intelligently.
                if notes_low and mkey not in NON_SUBSCRIPTION_RETAIL_KEYS:
                    unpaid_briefs = [
                        f"#{ms.pk} {ms.name} ({ms.category.name if ms.category_id and ms.category else 'Subscriptions'}, ₹{int(round(ms.amount))})"
                        for ms in active_manual_subs[:8]
                    ]
                    if unpaid_briefs:
                        parts.append('household commitments: ' + ', '.join(unpaid_briefs))

        signal_text = f"{e.merchant_raw or ''} {e.email_subject or ''}"
        if e.channel == 'AUTO_DEBIT' or _RECURRING_SIGNAL_RE.search(signal_text):
            parts.append('autopay/subscription signal')
        if parts:
            hints[e.pk] = '; '.join(parts)
    return hints


def categorise_expenses_with_ai(group: AccountGroup, pending: list[Expense]) -> int:
    """Categorise truly uncategorised expenses via AI; never overwrite manual/existing categories,
    never blindly auto-categorise conflicted merchants or opaque/ambiguous UPI debits."""
    raw_eligible = [
        e for e in pending
        if not e.is_deleted
        and e.category_id is None
        and e.category_source == 'NONE'
        and not getattr(e, 'is_cash_park', False)
    ]
    if not raw_eligible:
        return 0

    rules_meta = list(MerchantRule.objects.filter(group=group).values_list('merchant_key', 'is_conflicted'))
    conflicted_keys = {k for k, is_conf in rules_meta if is_conf}
    active_rule_keys = {k for k, is_conf in rules_meta if not is_conf}

    now = timezone.now()
    triage_updates: list[Expense] = []
    eligible: list[Expense] = []

    for e in raw_eligible:
        if e.direction == 'DEBIT' and e.merchant_key and e.merchant_key in conflicted_keys:
            if e.review_reason != 'RULE_CONFLICT':
                e.review_reason = 'RULE_CONFLICT'
                e.updated_at = now
                triage_updates.append(e)
            continue
        if e.review_reason == 'UPI_AMBIGUOUS':
            continue
        # Allow opaque UPI debits that carry descriptive user notes (e.g. "paid partially for maid")
        # to be evaluated by AI so it can categorise and link household commitments intelligently.
        if not (e.notes or '').strip() and is_ambiguous_upi_debit(e, active_rule_keys=active_rule_keys):
            e.review_reason = 'UPI_AMBIGUOUS'
            e.updated_at = now
            triage_updates.append(e)
            continue
        eligible.append(e)

    if triage_updates:
        Expense.objects.bulk_update(triage_updates, ['review_reason', 'updated_at'])

    if not eligible or not ai.ai_available():
        return 0

    cats = categories_by_name(group)
    examples = _user_examples(group)
    recurrence_hints = _recurring_hints(group, eligible, _GENERIC_MERCHANT_KEYS)
    by_key: dict[tuple[str, ...], list[Expense]] = {}
    payload_by_bucket: dict[tuple[str, ...], dict[str, Any]] = {}
    bucket_by_item_id: dict[int, tuple[str, ...]] = {}
    items: list[dict[str, Any]] = []

    for e in eligible:
        mkey_u = (e.merchant_key or '').strip().upper()
        is_cacheable_key = bool(
            mkey_u
            and e.channel != 'ATM'
            and not getattr(e, 'is_cash_park', False)
            and mkey_u not in _GENERIC_MERCHANT_KEYS
            and mkey_u not in _BARE_GATEWAY_KEYS
            and not _is_masked_or_personal_vpa(e.merchant or '', mkey_u)
        )
        compact_subj = _compact_subject(e.email_subject)
        clean_notes = ' '.join((e.notes or '').split()).strip()[:100]
        bucket_key: tuple[str, ...] = (
            (mkey_u, e.direction, compact_subj.lower(), clean_notes.lower())
            if is_cacheable_key
            else (f'#{e.pk}', e.direction)
        )
        if bucket_key in by_key:
            by_key[bucket_key].append(e)
            if e.pk in recurrence_hints and 'recurring_hint' not in payload_by_bucket[bucket_key]:
                payload_by_bucket[bucket_key]['recurring_hint'] = recurrence_hints[e.pk]
            continue
        by_key[bucket_key] = [e]
        bucket_by_item_id[e.pk] = bucket_key
        payload: dict[str, Any] = {
            'id': e.pk,
            'merchant': e.merchant or e.merchant_raw or '(unknown)',
            'raw': e.merchant_raw,
            'amount': float(e.amount),
            'direction': e.direction,
            'channel': e.channel,
        }
        if compact_subj:
            payload['subject'] = compact_subj
        if clean_notes:
            payload['notes'] = clean_notes
        if e.pk in recurrence_hints:
            payload['recurring_hint'] = recurrence_hints[e.pk]
        payload_by_bucket[bucket_key] = payload
        items.append(payload)

    answers = ai.categorise(items, list(cats), examples)
    eligible_by_id = {e.pk: e for e in eligible}
    active_subs_by_id = {
        s.pk: s
        for s in ManualSubscription.objects.filter(group=group, is_active=True).select_related('category')
    }
    now = timezone.now()
    updated = 0

    for item in items:
        answer = answers.get(item['id'])
        if not answer:
            continue
        ai_sub_id: int | None = None
        if len(answer) >= 5:
            name, confidence, ai_needs_review, ai_sub_id, _ai_is_partial = (
                answer[0], float(answer[1]), bool(answer[2]), answer[3], bool(answer[4]),
            )
        elif len(answer) >= 3:
            name, confidence, ai_needs_review = answer[0], float(answer[1]), bool(answer[2])
        else:
            name, confidence = answer[0], float(answer[1])
            ai_needs_review = False

        lead = eligible_by_id[item['id']]
        lead_key = (lead.merchant_key or '').strip().upper()
        lead_canon_key = canonical_merchant_key(lead_key)
        has_real_key = bool(
            lead_key
            and lead_key not in _GENERIC_MERCHANT_KEYS
            and lead_key not in _BARE_GATEWAY_KEYS
            and lead_key not in MULTI_CATEGORY_PLATFORM_KEYS
            and lead_canon_key not in MULTI_CATEGORY_PLATFORM_KEYS
            and not _is_masked_or_personal_vpa(lead.merchant or '', lead_key)
        )
        bucket_key = bucket_by_item_id[item['id']]
        group_rows = by_key[bucket_key]
        row_pks = [e.pk for e in group_rows]

        # Validate optional AI-predicted ManualSubscription link (strict group & non-retail guardrails).
        matched_ai_sub: ManualSubscription | None = None
        if (
            ai_sub_id is not None
            and lead.direction == 'DEBIT'
            and lead.channel != 'ATM'
            and not getattr(lead, 'is_cash_park', False)
            and confidence >= 0.75
            and not ai_needs_review
            and lead_canon_key not in NON_SUBSCRIPTION_RETAIL_KEYS
        ):
            cand_sub = active_subs_by_id.get(int(ai_sub_id))
            if cand_sub is not None:
                from .subscriptions import _conflicts_with_subscription_rule

                if not _conflicts_with_subscription_rule(cand_sub, lead):
                    matched_ai_sub = cand_sub

        # Never silently auto-file ATM cash withdrawals as Transfers or unprompted spend guesses
        # (Cash Park / user notes handle ATM cash), and never auto-cache AI rules for ATM localities.
        if lead.direction == 'DEBIT' and (lead.channel == 'ATM' or getattr(lead, 'is_cash_park', False)):
            if getattr(lead, 'is_cash_park', False):
                continue
            if (
                name in ('Transfers', 'Uncategorised', 'Uncategorized', '')
                or ai_needs_review
                or confidence < 0.65
                or not (lead.notes or '').strip()
            ):
                Expense.objects.filter(
                    pk__in=row_pks,
                    is_deleted=False,
                    category__isnull=True,
                    category_source='NONE',
                ).update(review_reason='LOW_CONFIDENCE', updated_at=now)
                for e in group_rows:
                    e.review_reason = 'LOW_CONFIDENCE'
                continue

        # Never silently assign Transfers or low-confidence guesses on unpaired UPI debits: ask the user instead!
        if lead.direction == 'DEBIT' and lead.channel == 'UPI' and matched_ai_sub is None and (
            name in ('Transfers', 'Uncategorised', 'Uncategorized', '')
            or ai_needs_review
            or confidence < 0.65
        ):
            Expense.objects.filter(
                pk__in=row_pks,
                is_deleted=False,
                category__isnull=True,
                category_source='NONE',
            ).update(review_reason='UPI_AMBIGUOUS', updated_at=now)
            for e in group_rows:
                e.review_reason = 'UPI_AMBIGUOUS'
            continue

        if name not in cats:
            if matched_ai_sub and matched_ai_sub.category_id and matched_ai_sub.category.name in cats:
                name = matched_ai_sub.category.name
            else:
                if ai_needs_review or name in ('Uncategorised', 'Uncategorized'):
                    Expense.objects.filter(
                        pk__in=row_pks,
                        is_deleted=False,
                        category__isnull=True,
                        category_source='NONE',
                    ).update(review_reason='LOW_CONFIDENCE', updated_at=now)
                    for e in group_rows:
                        e.review_reason = 'LOW_CONFIDENCE'
                continue

        target_cat = (
            matched_ai_sub.category
            if (matched_ai_sub and matched_ai_sub.category_id)
            else cats[name]
        )
        row_review_reason = 'LOW_CONFIDENCE' if (ai_needs_review or confidence < 0.55) else ''
        update_kwargs: dict[str, Any] = {
            'category': target_cat,
            'category_source': 'AI',
            'category_confidence': confidence,
            'review_reason': row_review_reason,
            'updated_at': now,
        }
        if matched_ai_sub is not None:
            update_kwargs['manual_subscription'] = matched_ai_sub
        changed = Expense.objects.filter(
            pk__in=row_pks,
            is_deleted=False,
            category__isnull=True,
            category_source='NONE',
        ).update(**update_kwargs)
        if changed:
            for e in group_rows:
                e.category = target_cat
                e.category_source = 'AI'
                e.category_confidence = confidence
                e.review_reason = row_review_reason
                if matched_ai_sub is not None:
                    e.manual_subscription = matched_ai_sub
            updated += changed
            if matched_ai_sub is not None:
                from .subscriptions import reconcile_manual_placeholder_for_month

                seen_ym: set[tuple[int, int]] = set()
                for e in group_rows:
                    if e.source != 'MANUAL':
                        ym_pair = (e.txn_date.year, e.txn_date.month)
                        if ym_pair not in seen_ym:
                            seen_ym.add(ym_pair)
                            reconcile_manual_placeholder_for_month(
                                matched_ai_sub, ym_pair[0], ym_pair[1], trigger_expense=e,
                            )

        # Only cache high-confidence (>=0.85) AI rules for DEBIT SPEND on non-gateway, non-platform, non-VPA, non-ATM merchants.
        if (
            has_real_key
            and lead.direction == 'DEBIT'
            and lead.channel != 'ATM'
            and not getattr(lead, 'is_cash_park', False)
            and target_cat.kind == 'SPEND'
            and confidence >= 0.85
            and not ai_needs_review
            and lead.merchant_key not in conflicted_keys
        ):
            has_conflicting_user_choice = (
                Expense.objects.filter(
                    group=group,
                    is_deleted=False,
                    direction='DEBIT',
                    merchant_key=lead.merchant_key,
                    category_source='USER',
                )
                .exclude(category=target_cat)
                .exists()
            )
            if not has_conflicting_user_choice:
                MerchantRule.objects.get_or_create(
                    group=group,
                    merchant_key=lead.merchant_key,
                    defaults={'category': target_cat, 'source': 'AI', 'merchant_label': lead.merchant},
                )
    return updated


def ai_categorise_pending(group: AccountGroup, limit: int = 200) -> int:
    """Ask Gemini to categorise uncategorised rows; cache confident SPEND answers as AI rules."""
    pending = list(
        Expense.objects.filter(
            group=group,
            is_deleted=False,
            category__isnull=True,
            category_source='NONE',
            review_reason='',
        )
        .order_by('-txn_date')[:limit]
    )
    return categorise_expenses_with_ai(group, pending)


@transaction.atomic
def learn_category_detailed(
    expense: Expense,
    category: ExpenseCategory,
    user: User | None,
    apply_to_similar: bool = False,
    learn_rule: bool = True,
) -> LearnResult:
    """Apply a user's category choice and update the household MerchantRule state machine.

    Rules:
    - Always clears ``expense.review_reason`` and marks ``category_source='USER'``.
    - Scopes MerchantRule creation/conflict tracking to ``DEBIT`` rows with non-INCOME categories
      so refunds never corrupt debit merchant rules.
    - 1st user override (no rule or AI rule, no conflicting user history): creates/promotes an active
      ``USER`` rule so category A wins over AI & BrandKnowledge/KeywordKnowledge on future transactions.
    - Re-editing the *same* transaction (``rule.last_expense_id == expense.pk`` with no other conflicting
      USER-categorised debit): updates the active rule cleanly without false conflict.
    - 2nd user override on a *different* transaction to ``B != A`` (when ``apply_to_similar=False``):
      marks the rule ``is_conflicted=True`` and records ``conflict_categories``, disabling blind
      auto-categorisation so future transactions ask the user.
    - Explicit ``apply_to_similar=True`` resets conflict state and re-files past non-USER/MATCH rows.
    """
    hides_investments = bool(user and not getattr(user, 'can_view_portfolio', False))
    if hides_investments and category.name == INVESTMENT_CATEGORY:
        return LearnResult(refiled=0, rule_status='skipped')
    if hides_investments and expense.category_id and expense.category.name == INVESTMENT_CATEGORY:
        return LearnResult(refiled=0, rule_status='skipped')

    expense.category = category
    expense.category_source = 'USER'
    expense.category_confidence = 1.0
    expense.review_reason = ''
    expense.save(update_fields=['category', 'category_source', 'category_confidence', 'review_reason', 'updated_at'])

    if not learn_rule:
        return LearnResult(refiled=0, rule_status='unchanged')

    mkey = expense.merchant_key or ''
    if not mkey or mkey in _GENERIC_MERCHANT_KEYS:
        return LearnResult(refiled=0, rule_status='unchanged')

    # Never let CREDIT refunds / INCOME entries create or conflict DEBIT merchant rules.
    if expense.direction != 'DEBIT' or category.kind == 'INCOME':
        return LearnResult(refiled=0, rule_status='unchanged')

    # Never create, update, or conflict a MerchantRule for ATM withdrawals or Cash Park lots.
    if expense.channel == 'ATM' or getattr(expense, 'is_cash_park', False):
        return LearnResult(refiled=0, rule_status='unchanged')

    existing_rule = (
        MerchantRule.objects.filter(group=expense.group, merchant_key=mkey)
        .select_related('category')
        .first()
    )
    if hides_investments and existing_rule and (
        existing_rule.category.name == INVESTMENT_CATEGORY
        or INVESTMENT_CATEGORY in (existing_rule.conflict_categories or [])
    ):
        return LearnResult(refiled=0, rule_status='skipped')

    label = (expense.merchant or mkey)[:120]

    # Explicit retroactive override ("Also re-file past transactions"): resets any conflict state.
    if apply_to_similar:
        was_existing = existing_rule is not None and existing_rule.source == 'USER' and not existing_rule.is_conflicted
        MerchantRule.objects.update_or_create(
            group=expense.group,
            merchant_key=mkey,
            defaults={
                'category': category,
                'source': 'USER',
                'is_conflicted': False,
                'conflict_categories': [],
                'last_expense': expense,
                'created_by': user,
                'merchant_label': label,
            },
        )
        similar_qs = (
            Expense.objects.filter(
                group=expense.group,
                is_deleted=False,
                direction='DEBIT',
                merchant_key=mkey,
            )
            .exclude(pk=expense.pk)
            .exclude(category_source__in=('USER', 'MATCH'))
        )
        if hides_investments or category.name != INVESTMENT_CATEGORY:
            similar_qs = similar_qs.exclude(category__name=INVESTMENT_CATEGORY)
        refiled = similar_qs.update(
            category=category,
            category_source='RULE',
            category_confidence=1.0,
            review_reason='',
            updated_at=timezone.now(),
        )
        status = 'updated' if was_existing else 'learned'
        return LearnResult(refiled=refiled, rule_status=status)

    # Multi-category platforms (Blinkit, Zepto, Meesho, Amazon, Flipkart, etc.) keep their platform
    # default (or explicit household USER rule) on single-transaction edits so moving one order to
    # another category never hijacks or conflicts future orders on that platform.
    canon_key = canonical_merchant_key(mkey)
    if mkey in MULTI_CATEGORY_PLATFORM_KEYS or canon_key in MULTI_CATEGORY_PLATFORM_KEYS:
        return LearnResult(refiled=0, rule_status='txn_only')

    # Normal single-transaction user override (apply_to_similar=False): never mutates past expenses.
    other_user_qs = (
        Expense.objects.filter(
            group=expense.group,
            is_deleted=False,
            direction='DEBIT',
            merchant_key=mkey,
            category_source='USER',
            category__isnull=False,
        )
        .exclude(pk=expense.pk)
        .exclude(category=category)
    )
    if hides_investments:
        other_user_qs = other_user_qs.exclude(category__name=INVESTMENT_CATEGORY)
    other_user_cats = sorted(set(other_user_qs.values_list('category__name', flat=True)))

    if existing_rule is None or existing_rule.source == 'AI':
        if other_user_cats:
            conflicts = sorted(set(other_user_cats) | {category.name})[:6]
            MerchantRule.objects.update_or_create(
                group=expense.group,
                merchant_key=mkey,
                defaults={
                    'category': category,
                    'source': 'USER',
                    'is_conflicted': True,
                    'conflict_categories': conflicts,
                    'last_expense': expense,
                    'created_by': user,
                    'merchant_label': label,
                },
            )
            return LearnResult(refiled=0, rule_status='conflicted', conflict_categories=conflicts)

        MerchantRule.objects.update_or_create(
            group=expense.group,
            merchant_key=mkey,
            defaults={
                'category': category,
                'source': 'USER',
                'is_conflicted': False,
                'conflict_categories': [],
                'last_expense': expense,
                'created_by': user,
                'merchant_label': label,
            },
        )
        return LearnResult(refiled=0, rule_status='learned')

    # Existing USER rule:
    if existing_rule.is_conflicted:
        merged = sorted(set(existing_rule.conflict_categories or []) | {existing_rule.category.name, category.name} | set(other_user_cats))[:6]
        existing_rule.category = category
        existing_rule.conflict_categories = merged
        existing_rule.last_expense = expense
        existing_rule.merchant_label = label
        existing_rule.save(update_fields=['category', 'conflict_categories', 'last_expense', 'merchant_label', 'updated_at'])
        return LearnResult(refiled=0, rule_status='conflicted', conflict_categories=merged)

    if existing_rule.category_id == category.pk:
        existing_rule.last_expense = expense
        existing_rule.merchant_label = label
        existing_rule.save(update_fields=['last_expense', 'merchant_label', 'updated_at'])
        return LearnResult(refiled=0, rule_status='unchanged')

    # Existing active USER rule disagrees with new category (B != A):
    # If the user is simply correcting the SAME transaction before any other USER txn disagreed, update cleanly.
    if existing_rule.last_expense_id == expense.pk and not other_user_cats:
        existing_rule.category = category
        existing_rule.merchant_label = label
        existing_rule.created_by = user
        existing_rule.save(update_fields=['category', 'merchant_label', 'created_by', 'updated_at'])
        return LearnResult(refiled=0, rule_status='updated')

    # Different transaction categorized as B != A -> proven multi-category merchant: disable auto-rule!
    conflicts = sorted(
        set(existing_rule.conflict_categories or [])
        | {existing_rule.category.name, category.name}
        | set(other_user_cats)
    )[:6]
    existing_rule.category = category
    existing_rule.is_conflicted = True
    existing_rule.conflict_categories = conflicts
    existing_rule.last_expense = expense
    existing_rule.merchant_label = label
    existing_rule.save(
        update_fields=['category', 'is_conflicted', 'conflict_categories', 'last_expense', 'merchant_label', 'updated_at']
    )
    return LearnResult(refiled=0, rule_status='conflicted', conflict_categories=conflicts)


def learn_category(
    expense: Expense,
    category: ExpenseCategory,
    user: User | None,
    apply_to_similar: bool = False,
    learn_rule: bool = True,
) -> int:
    """Backwards-compatible wrapper returning the number of past transactions re-filed."""
    return learn_category_detailed(
        expense,
        category,
        user,
        apply_to_similar=apply_to_similar,
        learn_rule=learn_rule,
    ).refiled
