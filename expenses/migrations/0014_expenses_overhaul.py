"""Schema & data migration: transfer pairing, triage review reasons, rule conflict tracking, and streamlined 13-category taxonomy."""
import re

import django.db.models.deletion
from django.db import migrations, models

# (name, kind, icon, hue, sort_order)
CANONICAL_CATEGORIES = [
    ('Groceries', 'SPEND', 'shopping_basket', 120, 10),
    ('Eating Out', 'SPEND', 'restaurant', 20, 20),
    ('Shopping', 'SPEND', 'shopping_bag', 300, 30),
    ('Fuel', 'SPEND', 'local_gas_station', 30, 40),
    ('Travel', 'SPEND', 'flight', 190, 50),
    ('Bills & Utilities', 'SPEND', 'receipt_long', 45, 60),
    ('Subscriptions', 'SPEND', 'subscriptions', 280, 70),
    ('Kids', 'SPEND', 'child_care', 50, 80),
    ('Househelp', 'SPEND', 'cleaning_services', 170, 90),
    ('Refunds', 'INCOME', 'replay', 140, 100),
    ('Investments', 'TRANSFER', 'trending_up', 150, 200),
    ('Transfers', 'TRANSFER', 'swap_horiz', 215, 210),
    ('Credit Card Payment', 'TRANSFER', 'credit_score', 250, 220),
]

OLD_TO_NEW_CATEGORY_MAP = {
    'Food & Dining': 'Eating Out',
    'Transport': 'Travel',
    'Rent & Housing': 'Bills & Utilities',
    'Household & Services': 'Househelp',
    'Health': 'Bills & Utilities',
    'Personal Care': 'Shopping',
    'Entertainment': 'Shopping',
    'Education': 'Kids',
    'Insurance': 'Bills & Utilities',
    'EMI & Loans': 'Bills & Utilities',
    'Gifts & Donations': 'Shopping',
    'Fees & Charges': 'Bills & Utilities',
    'Cash Withdrawal': 'Bills & Utilities',
    'Other': 'Shopping',
    'Income & Refunds': 'Refunds',
}

BRAND_CATEGORY_OVERRIDES = {
    'IKEA': ('Shopping', 'chair'),
    'CULTFIT': ('Subscriptions', 'fitness_center'),
    'CUREFIT': ('Subscriptions', 'fitness_center'),
}

NEW_BRANDS = [
    ('CLUBAXISB', 'CRED', 'Credit Card Payment', 'credit_card'),
    ('CREDCLUB', 'CRED', 'Credit Card Payment', 'credit_card'),
    ('DREAMPLUG', 'CRED', 'Credit Card Payment', 'credit_card'),
    ('CHEQ', 'Cheq', 'Credit Card Payment', 'credit_card'),
    ('UPICC', 'Credit card bill', 'Credit Card Payment', 'credit_card'),
    ('BPPY', 'Credit card bill', 'Credit Card Payment', 'credit_card'),
    ('CCPAY', 'Credit card bill', 'Credit Card Payment', 'credit_card'),
    ('PAYTMCC', 'Credit card bill', 'Credit Card Payment', 'credit_card'),
    ('FIRSTCRY', 'FirstCry', 'Kids', 'child_care'),
]

DROPPED_KEYWORDS = ('ATM', 'CASHWDL', 'ATMWDL')

NEW_KEYWORDS = [
    ('MAID', 'Househelp', 'cleaning_services', 465),
    ('COOK', 'Househelp', 'cleaning_services', 466),
    ('DRIVER', 'Househelp', 'cleaning_services', 467),
    ('HOUSEHELP', 'Househelp', 'cleaning_services', 468),
    ('CARWASH', 'Househelp', 'cleaning_services', 469),
]

POISONED_CC_AI_RULE_KEYS = frozenset({
    'CLUBAXISB', 'CRED', 'CREDCLUB', 'DREAMPLUG', 'CHEQ',
    'UPICC', 'BPPY', 'CCPAY', 'PAYTMCC',
    'CREDITCARDPAYMENT', 'CREDITCARD', 'CCPAYMENT', 'CCPMT',
})

_POISONED_VPA_KEY_RE = re.compile(
    r'(?:^\d{3,}|[A-Z0-9]*\d{3,})(?:YBL|IBL|AXL|OKAXIS|OKICICI|OKHDFCBANK|OKSBI|UPI|PAYTM|PTHDFC|PTSBI|PTAXIS|PTYES|APL|AIRTEL|JIO)$'
)


def migrate_categories_and_rules_forward(apps, schema_editor):
    AccountGroup = apps.get_model('tracker', 'AccountGroup')
    CategoryTemplate = apps.get_model('expenses', 'CategoryTemplate')
    BrandKnowledge = apps.get_model('expenses', 'BrandKnowledge')
    KeywordKnowledge = apps.get_model('expenses', 'KeywordKnowledge')
    ExpenseCategory = apps.get_model('expenses', 'ExpenseCategory')
    Expense = apps.get_model('expenses', 'Expense')
    MerchantRule = apps.get_model('expenses', 'MerchantRule')
    ManualSubscription = apps.get_model('expenses', 'ManualSubscription')

    canonical_names = {name for name, _, _, _, _ in CANONICAL_CATEGORIES}

    # 1. Replace CategoryTemplate rows with canonical 13 categories
    CategoryTemplate.objects.exclude(name__in=canonical_names).delete()
    for name, kind, icon, hue, sort_order in CANONICAL_CATEGORIES:
        CategoryTemplate.objects.update_or_create(
            name=name,
            defaults={
                'kind': kind,
                'icon': icon,
                'hue': hue,
                'sort_order': sort_order,
            },
        )

    # 2. Remap BrandKnowledge + apply specific brand overrides + seed new brands
    for old_cat, new_cat in OLD_TO_NEW_CATEGORY_MAP.items():
        BrandKnowledge.objects.filter(category_name=old_cat).update(category_name=new_cat)
    for mkey, (cat_name, icon) in BRAND_CATEGORY_OVERRIDES.items():
        BrandKnowledge.objects.filter(merchant_key=mkey).update(category_name=cat_name, icon=icon)
    for mkey, display_name, cat_name, icon in NEW_BRANDS:
        BrandKnowledge.objects.update_or_create(
            merchant_key=mkey,
            defaults={
                'display_name': display_name,
                'category_name': cat_name,
                'icon': icon,
                'source': 'SEED',
                'confidence': 1.0,
            },
        )

    # 3. Drop ATM/cash auto-keywords, remap remaining KeywordKnowledge, seed Househelp keywords
    KeywordKnowledge.objects.filter(keyword__in=DROPPED_KEYWORDS).delete()
    for old_cat, new_cat in OLD_TO_NEW_CATEGORY_MAP.items():
        KeywordKnowledge.objects.filter(category_name=old_cat).update(category_name=new_cat)
    for kw, cat_name, icon, sort_order in NEW_KEYWORDS:
        KeywordKnowledge.objects.update_or_create(
            keyword=kw,
            defaults={
                'category_name': cat_name,
                'icon': icon,
                'sort_order': sort_order,
            },
        )

    # 4. Lossless, collision-safe per-group category migration (preserving custom non-default categories)
    for group in AccountGroup.objects.all():
        target_cats = {}
        for name, kind, icon, hue, sort_order in CANONICAL_CATEGORIES:
            existing = ExpenseCategory.objects.filter(group=group, name__iexact=name).first()
            if existing:
                if existing.name != name:
                    # Only rename casing if no exact-name duplicate exists
                    if not ExpenseCategory.objects.filter(group=group, name=name).exclude(pk=existing.pk).exists():
                        existing.name = name
                existing.kind = kind
                existing.icon = icon
                existing.hue = hue
                existing.sort_order = sort_order
                existing.save(update_fields=['name', 'kind', 'icon', 'hue', 'sort_order'])
                target_cats[name] = existing
            else:
                target_cats[name] = ExpenseCategory.objects.create(
                    group=group,
                    name=name,
                    kind=kind,
                    icon=icon,
                    hue=hue,
                    sort_order=sort_order,
                )

        for old_name, new_name in OLD_TO_NEW_CATEGORY_MAP.items():
            old_cat = ExpenseCategory.objects.filter(group=group, name=old_name).first()
            if not old_cat:
                continue
            new_cat = target_cats[new_name]
            if old_cat.pk == new_cat.pk:
                continue

            Expense.objects.filter(group=group, category=old_cat).update(category=new_cat)
            ManualSubscription.objects.filter(group=group, category=old_cat).update(category=new_cat)
            if old_name == 'Other':
                # Delete catch-all rules rather than locking them to Shopping
                MerchantRule.objects.filter(group=group, category=old_cat).delete()
            else:
                MerchantRule.objects.filter(group=group, category=old_cat).update(category=new_cat)
            old_cat.delete()

    # 5. Clean up poisoned AI MerchantRules (CC bill VPAs & masked/numeric P2P VPAs / AI Transfer guesses)
    poisoned_rule_ids = []
    for rule in MerchantRule.objects.filter(source='AI').select_related('category'):
        key = (rule.merchant_key or '').upper()
        label = (rule.merchant_label or '').strip()
        cat_name = rule.category.name if rule.category_id else ''
        if (
            key in POISONED_CC_AI_RULE_KEYS
            or cat_name == 'Transfers'
            or label.lower().startswith('upi · ')
            or '@' in label
            or bool(_POISONED_VPA_KEY_RE.match(key))
        ):
            poisoned_rule_ids.append(rule.pk)
    if poisoned_rule_ids:
        MerchantRule.objects.filter(pk__in=poisoned_rule_ids).delete()

    # Invalidate in-memory knowledge caches if loaded in this process
    try:
        from expenses.knowledge import invalidate_caches
        invalidate_caches()
    except Exception:
        pass


class Migration(migrations.Migration):

    dependencies = [
        ('expenses', '0013_expense_exp_grp_del_dir_date_idx_and_more'),
    ]

    operations = [
        migrations.AddField(
            model_name='expense',
            name='paired_expense',
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name='paired_from',
                to='expenses.expense',
            ),
        ),
        migrations.AddField(
            model_name='expense',
            name='review_reason',
            field=models.CharField(
                blank=True,
                choices=[
                    ('', 'None'),
                    ('UPI_AMBIGUOUS', 'Expense or Transfer?'),
                    ('RULE_CONFLICT', 'Multiple categories'),
                    ('LOW_CONFIDENCE', 'Uncertain category'),
                ],
                default='',
                max_length=24,
            ),
        ),
        migrations.AddIndex(
            model_name='expense',
            index=models.Index(fields=['group', 'is_deleted', 'review_reason'], name='exp_grp_del_rev_idx'),
        ),
        migrations.AddField(
            model_name='merchantrule',
            name='conflict_categories',
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AddField(
            model_name='merchantrule',
            name='is_conflicted',
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name='merchantrule',
            name='last_expense',
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name='+',
                to='expenses.expense',
            ),
        ),
        migrations.RunPython(migrate_categories_and_rules_forward, reverse_code=migrations.RunPython.noop),
    ]
