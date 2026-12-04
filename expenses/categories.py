"""Expense category definitions, automated rule resolution, and machine learning mappings."""
from __future__ import annotations

import logging
import re
from collections import defaultdict
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from django.db import transaction
from django.utils import timezone

from . import ai
from .analytics import INVESTMENT_CATEGORY
from .knowledge import record_ai_brand, record_user_brand
from .models import Expense, ExpenseCategory, MerchantRule
from .parsing import brand_category

if TYPE_CHECKING:
    from tracker.models import AccountGroup, User

logger = logging.getLogger(__name__)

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


def ensure_default_categories(group: AccountGroup) -> None:
    """Ensure standard system categories exist for this household group from CategoryTemplate in database."""
    from .knowledge import ensure_seed_knowledge
    from .models import CategoryTemplate

    ensure_seed_knowledge()
    templates = list(CategoryTemplate.objects.all().order_by('sort_order', 'id'))
    existing = set(ExpenseCategory.objects.filter(group=group).values_list('name', flat=True))
    missing = [
        ExpenseCategory(
            group=group,
            name=t.name,
            kind=t.kind,
            icon=t.icon,
            hue=t.hue,
            sort_order=t.sort_order,
        )
        for t in templates
        if t.name not in existing
    ]
    if missing:
        ExpenseCategory.objects.bulk_create(missing, ignore_conflicts=True)


def categories_by_name(group: AccountGroup) -> dict[str, ExpenseCategory]:
    """Return map of category name -> ExpenseCategory model instance."""
    ensure_default_categories(group)
    return {c.name: c for c in ExpenseCategory.objects.filter(group=group)}


def _rule_for(group: AccountGroup, merchant_key: str) -> MerchantRule | None:
    if not merchant_key:
        return None
    return MerchantRule.objects.select_related('category').filter(group=group, merchant_key=merchant_key).first()


def categorise_expense(expense: Expense, cats: dict[str, ExpenseCategory] | None = None) -> None:
    """Assign a category without AI: learned rule → built-in brand/keyword → income default.

    Leaves category None (source NONE) when nothing matches so the AI batch can pick it up.
    """
    cats = cats or categories_by_name(expense.group)
    rule = _rule_for(expense.group, expense.merchant_key)
    if rule:
        expense.category = rule.category
        expense.category_source = 'RULE' if rule.source == 'USER' else 'AI'
        expense.category_confidence = 1.0 if rule.source == 'USER' else None
        MerchantRule.objects.filter(pk=rule.pk).update(hits=rule.hits + 1)
        return

    name = brand_category(expense.merchant_key, f'{expense.merchant} {expense.merchant_raw}')
    if not name and expense.channel == 'ATM':
        name = 'Cash Withdrawal'
    if not name and expense.direction == 'CREDIT':
        combined = f'{expense.merchant} {expense.merchant_raw} {expense.email_subject} {expense.notes}'.lower()
        is_refund_kw = any(kw in combined for kw in ('refund', 'reversal', 'cashback', 'return', 'reversed'))
        if expense.payment_source and expense.payment_source.kind == 'CREDIT_CARD' and not is_refund_kw:
            name = 'Credit Card Payment'
            if not expense.merchant or expense.merchant in ('Unknown merchant', 'Unknown'):
                expense.merchant = 'Credit Card Bill Payment'
        elif any(kw in combined for kw in ('credit card bill', 'card payment', 'bill payment', 'payment received', 'auto-debit', 'autopay', 'vpa club@axisb', 'cred')):
            name = 'Credit Card Payment'
            if not expense.merchant or expense.merchant in ('Unknown merchant', 'Unknown'):
                expense.merchant = 'Credit Card Bill Payment'
        else:
            name = 'Income & Refunds'

    if name and name in cats:
        expense.category = cats[name]
        expense.category_source = 'KEYWORD'
        expense.category_confidence = 0.7


def _user_examples(group: AccountGroup, limit: int = 40) -> list[list[str]]:
    """Collect recent user-confirmed merchant → category examples for few-shot AI categorization."""
    examples: list[list[str]] = []
    seen_keys: set[str] = set()

    rules = (
        MerchantRule.objects.filter(group=group, source='USER')
        .select_related('category')
        .order_by('-updated_at')[:limit]
    )
    for r in rules:
        key = r.merchant_key or (r.merchant_label or '').strip().upper()
        if not key or key in seen_keys:
            continue
        seen_keys.add(key)
        examples.append([r.merchant_label or r.merchant_key, r.category.name])

    if len(examples) < limit:
        manual_rows = (
            Expense.objects.filter(
                group=group,
                is_deleted=False,
                category_source='USER',
                category__isnull=False,
            )
            .exclude(merchant='')
            .select_related('category')
            .order_by('-updated_at')[:limit * 2]
        )
        for e in manual_rows:
            key = e.merchant_key or e.merchant.strip().upper()
            if not key or key in seen_keys:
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


def _recurring_hints(group: AccountGroup, eligible: list[Expense], generic_keys: set[str]) -> dict[int, str]:
    """Build compact recurrence hints for AI categorisation from prior months & mandate signals."""
    real_keys = {e.merchant_key for e in eligible if e.merchant_key and e.merchant_key not in generic_keys}
    history_by_key: dict[str, list[tuple[tuple[int, int], Decimal]]] = defaultdict(list)
    if real_keys:
        hist_rows = (
            Expense.objects.filter(
                group=group,
                is_deleted=False,
                direction='DEBIT',
                merchant_key__in=real_keys,
            )
            .values_list('merchant_key', 'txn_date', 'amount')
            .order_by('-txn_date')[:500]
        )
        for mk, dt, amt in hist_rows:
            history_by_key[mk].append(((dt.year, dt.month), amt))

    hints: dict[int, str] = {}
    for e in eligible:
        if e.direction != 'DEBIT':
            continue
        parts: list[str] = []
        if e.merchant_key and e.merchant_key in history_by_key and e.amount > 0:
            cur_ym = (e.txn_date.year, e.txn_date.month)
            similar_months = {
                ym for ym, amt in history_by_key[e.merchant_key]
                if ym != cur_ym and abs(amt - e.amount) <= e.amount * Decimal('0.15')
            }
            if similar_months:
                n = len(similar_months)
                parts.append(f"billed ~₹{int(round(e.amount))} in {n} other month{'s' if n != 1 else ''}")
        signal_text = f"{e.merchant_raw or ''} {e.email_subject or ''}"
        if e.channel == 'AUTO_DEBIT' or _RECURRING_SIGNAL_RE.search(signal_text):
            parts.append('autopay/subscription signal')
        if parts:
            hints[e.pk] = '; '.join(parts)
    return hints


def categorise_expenses_with_ai(group: AccountGroup, pending: list[Expense]) -> int:
    """Categorise truly uncategorised expenses via AI; never overwrite manual/existing categories."""
    eligible = [
        e for e in pending
        if not e.is_deleted and e.category_id is None and e.category_source == 'NONE'
    ]
    if not eligible or not ai.ai_available():
        return 0

    cats = categories_by_name(group)
    examples = _user_examples(group)
    _GENERIC_KEYS = {'UNKNOWN', 'UNKNOWNMERCHANT'}
    recurrence_hints = _recurring_hints(group, eligible, _GENERIC_KEYS)
    by_key: dict[tuple[str, str], list[Expense]] = {}
    items: list[dict[str, Any]] = []

    for e in eligible:
        has_real_key = bool(e.merchant_key and e.merchant_key not in _GENERIC_KEYS)
        bucket_key = (e.merchant_key, e.direction) if has_real_key else (f'#{e.pk}', e.direction)
        if bucket_key in by_key:
            by_key[bucket_key].append(e)
            continue
        by_key[bucket_key] = [e]
        payload: dict[str, Any] = {
            'id': e.pk,
            'merchant': e.merchant or e.merchant_raw or '(unknown)',
            'raw': e.merchant_raw,
            'amount': float(e.amount),
            'direction': e.direction,
            'channel': e.channel,
        }
        if e.pk in recurrence_hints:
            payload['recurring_hint'] = recurrence_hints[e.pk]
        items.append(payload)

    answers = ai.categorise(items, list(cats), examples)
    updated = 0
    for item in items:
        answer = answers.get(item['id'])
        if not answer:
            continue
        name, confidence = answer
        if name not in cats:
            continue
        lead = next(e for e in eligible if e.pk == item['id'])
        has_real_key = bool(lead.merchant_key and lead.merchant_key not in _GENERIC_KEYS)
        bucket_key = (lead.merchant_key, lead.direction) if has_real_key else (f'#{lead.pk}', lead.direction)
        group_rows = by_key[bucket_key]
        target_cat = cats[name]
        for e in group_rows:
            changed = Expense.objects.filter(
                pk=e.pk,
                is_deleted=False,
                category__isnull=True,
                category_source='NONE',
            ).update(
                category=target_cat,
                category_source='AI',
                category_confidence=confidence,
                updated_at=timezone.now(),
            )
            if changed:
                e.category = target_cat
                e.category_source = 'AI'
                e.category_confidence = confidence
                updated += 1

        if has_real_key and confidence >= 0.6:
            has_conflicting_user_choice = (
                Expense.objects.filter(
                    group=group,
                    is_deleted=False,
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
                record_ai_brand(
                    merchant_key=lead.merchant_key,
                    display_name=lead.merchant or lead.merchant_raw,
                    category_name=name,
                    confidence=confidence,
                )
    return updated


def ai_categorise_pending(group: AccountGroup, limit: int = 200) -> int:
    """Ask Gemini to categorise uncategorised rows; cache confident answers as AI rules."""
    pending = list(
        Expense.objects.filter(group=group, is_deleted=False, category__isnull=True, category_source='NONE')
        .order_by('-txn_date')[:limit]
    )
    return categorise_expenses_with_ai(group, pending)


@transaction.atomic
def learn_category(expense: Expense, category: ExpenseCategory, user: User, apply_to_similar: bool = False) -> int:
    """User picked a category: remember it for this merchant and re-file past non-user rows."""
    hides_investments = bool(user and not getattr(user, 'can_view_portfolio', False))
    if hides_investments and category.name == INVESTMENT_CATEGORY:
        return 0
    if hides_investments and expense.category_id and expense.category.name == INVESTMENT_CATEGORY:
        return 0

    expense.category = category
    expense.category_source = 'USER'
    expense.category_confidence = 1.0
    expense.save(update_fields=['category', 'category_source', 'category_confidence', 'updated_at'])
    if not expense.merchant_key:
        return 0

    if not apply_to_similar:
        stale_ai_rules = MerchantRule.objects.filter(
            group=expense.group,
            merchant_key=expense.merchant_key,
            source='AI',
        ).exclude(category=category)
        if hides_investments:
            stale_ai_rules = stale_ai_rules.exclude(category__name=INVESTMENT_CATEGORY)
        stale_ai_rules.delete()
        return 0

    existing_rule = MerchantRule.objects.filter(
        group=expense.group, merchant_key=expense.merchant_key,
    ).select_related('category').first()
    if hides_investments and existing_rule and existing_rule.category.name == INVESTMENT_CATEGORY:
        return 0

    record_user_brand(
        merchant_key=expense.merchant_key,
        display_name=expense.merchant or expense.merchant_key,
        category_name=category.name,
    )
    MerchantRule.objects.update_or_create(
        group=expense.group,
        merchant_key=expense.merchant_key,
        defaults={
            'category': category,
            'source': 'USER',
            'created_by': user,
            'merchant_label': expense.merchant or expense.merchant_key,
        },
    )
    similar_qs = (
        Expense.objects.filter(group=expense.group, merchant_key=expense.merchant_key)
        .exclude(pk=expense.pk)
        .exclude(category_source__in=('USER', 'MATCH'))
    )
    if hides_investments or category.name != INVESTMENT_CATEGORY:
        similar_qs = similar_qs.exclude(category__name=INVESTMENT_CATEGORY)
    return similar_qs.update(category=category, category_source='RULE', category_confidence=1.0)
