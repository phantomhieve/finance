"""Schema migration: transfer pairing, triage review reasons, and rule conflict tracking."""
import django.db.models.deletion
from django.db import migrations, models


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
    ]
