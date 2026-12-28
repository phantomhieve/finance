"""Pure data migration: seed Amazon Grocery brand aliases and GROCERY/GROCERIES keywords.

Strictly ZERO DDL operations (PostgreSQL 18.6 safe) and strictly uses apps.get_model.
"""
from django.db import migrations

AMAZON_GROCERY_BRANDS_SEED = [
    ('AMAZONPAYGROCERY', 'Amazon Fresh', 'Groceries', 'shopping_basket'),
    ('AMAZONPAYGROCERIES', 'Amazon Fresh', 'Groceries', 'shopping_basket'),
    ('AMAZONGROCERY', 'Amazon Fresh', 'Groceries', 'shopping_basket'),
    ('AMAZONGROCERIES', 'Amazon Fresh', 'Groceries', 'shopping_basket'),
    ('AMZNGROCERY', 'Amazon Fresh', 'Groceries', 'shopping_basket'),
]

GROCERY_KEYWORDS_SEED = [
    ('GROCERY', 'Groceries', 'shopping_basket', 155),
    ('GROCERIES', 'Groceries', 'shopping_basket', 156),
]


def seed_amazon_grocery_knowledge(apps, schema_editor):
    BrandKnowledge = apps.get_model('expenses', 'BrandKnowledge')
    KeywordKnowledge = apps.get_model('expenses', 'KeywordKnowledge')

    for mkey, display_name, cat_name, icon in AMAZON_GROCERY_BRANDS_SEED:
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

    for kw, cat_name, icon, sort_order in GROCERY_KEYWORDS_SEED:
        KeywordKnowledge.objects.update_or_create(
            keyword=kw,
            defaults={
                'category_name': cat_name,
                'icon': icon,
                'sort_order': sort_order,
            },
        )

    try:
        from expenses.knowledge import invalidate_caches
        invalidate_caches()
    except Exception:
        pass


class Migration(migrations.Migration):

    dependencies = [
        ('expenses', '0017_platform_canonical_folding_data'),
    ]

    operations = [
        migrations.RunPython(seed_amazon_grocery_knowledge, reverse_code=migrations.RunPython.noop),
    ]
