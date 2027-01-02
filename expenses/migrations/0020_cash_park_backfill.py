"""Pure DML migration: backfill eligible live ATM debit rows into Cash Park.

Strictly ZERO DDL operations (PostgreSQL no-DML-after-DDL safe) and strictly uses apps.get_model.
Only promotes live DEBIT INR ATM rows where category is NULL or unpaired Transfers; never touches
user-categorised SPEND rows so historical monthly spend totals never shift.
"""
from collections import defaultdict
from decimal import Decimal

from django.db import migrations
from django.db.models import Q


def backfill_cash_park_forward(apps, schema_editor):
    Expense = apps.get_model('expenses', 'Expense')
    ExpenseCategory = apps.get_model('expenses', 'ExpenseCategory')

    # Any DEBIT targeted by another live row's paired_expense is a paired transfer leg — never touch it.
    paired_debit_ids = set(
        Expense.objects.filter(
            is_deleted=False,
            paired_expense__isnull=False,
        ).values_list('paired_expense_id', flat=True)
    )

    candidates = list(
        Expense.objects.filter(
            is_deleted=False,
            refund_of__isnull=True,
            direction='DEBIT',
            currency='INR',
            channel='ATM',
            is_cash_park=False,
            paired_expense__isnull=True,
        )
        .filter(Q(category__isnull=True) | Q(category__name='Transfers'))
        .only('id', 'group_id', 'category_id', 'category_source', 'review_reason')
    )

    by_group = defaultdict(list)
    for exp in candidates:
        if exp.id in paired_debit_ids:
            continue
        by_group[exp.group_id].append(exp)

    for group_id, rows in by_group.items():
        transfers_cat, _ = ExpenseCategory.objects.get_or_create(
            group_id=group_id,
            name='Transfers',
            defaults={
                'kind': 'TRANSFER',
                'icon': 'swap_horiz',
                'hue': 215,
                'sort_order': 210,
            },
        )
        for row in rows:
            row.is_cash_park = True
            row.category_id = transfers_cat.pk
            if row.category_source != 'USER':
                row.category_source = 'MATCH'
            row.review_reason = ''
        Expense.objects.bulk_update(
            rows,
            ['is_cash_park', 'category_id', 'category_source', 'review_reason'],
        )


def backfill_cash_park_reverse(apps, schema_editor):
    Expense = apps.get_model('expenses', 'Expense')
    CashParkAllocation = apps.get_model('expenses', 'CashParkAllocation')

    atm_ids = list(
        Expense.objects.filter(channel='ATM', is_cash_park=True).values_list('id', flat=True)
    )
    if atm_ids:
        CashParkAllocation.objects.filter(withdrawal_id__in=atm_ids).delete()
        Expense.objects.filter(id__in=atm_ids).update(
            is_cash_park=False,
            cash_park_closed_amount=Decimal('0.00'),
        )


class Migration(migrations.Migration):

    dependencies = [
        ('expenses', '0019_cash_park_schema'),
    ]

    operations = [
        migrations.RunPython(backfill_cash_park_forward, reverse_code=backfill_cash_park_reverse),
    ]
