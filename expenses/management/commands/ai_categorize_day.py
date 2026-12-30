"""Management command to run Gemini AI categorization on uncategorised expenses (intended for daily 2:00 AM cron)."""
from __future__ import annotations

import datetime

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from expenses import ai
from expenses.categories import categorise_expenses_with_ai
from expenses.models import Expense
from tracker.models import AccountGroup

_MANUAL_TRIAGE_REASONS = ('UPI_AMBIGUOUS', 'RULE_CONFLICT')


class Command(BaseCommand):
    help = 'Categorises pending uncategorised expenses using Gemini AI (designed to run daily at 2:00 AM).'

    def add_arguments(self, parser):
        parser.add_argument(
            '--date',
            help='Target specific date (YYYY-MM-DD).',
        )
        parser.add_argument(
            '--days-back',
            type=int,
            default=7,
            help='Rolling lookback window in days if --date and --all-pending are not specified (default: 7).',
        )
        parser.add_argument(
            '--all-pending',
            action='store_true',
            help='Categorise all uncategorised expenses across any date.',
        )
        parser.add_argument(
            '--limit',
            type=int,
            default=500,
            help='Maximum uncategorised transactions to process per household (0 = unlimited, default: 500).',
        )

    def handle(self, *args, **options):
        now_label = timezone.localtime().strftime('%Y-%m-%d %H:%M:%S %Z')
        if not ai.ai_available():
            self.stdout.write(self.style.WARNING(f'[{now_label}] Gemini AI is not configured or available.'))
            return

        today = timezone.localdate()
        target_date = None
        since_date = None
        all_pending = bool(options.get('all_pending', False))
        limit = max(0, int(options.get('limit') or 0))

        if options.get('date'):
            try:
                target_date = datetime.date.fromisoformat(options['date'])
            except ValueError as e:
                raise CommandError(f"Invalid date format: {options['date']}. Use YYYY-MM-DD.") from e
        elif not all_pending:
            days_back = max(0, int(options.get('days_back') or 0))
            since_date = today - datetime.timedelta(days=days_back)

        groups = AccountGroup.objects.all()
        for group in groups:
            self._process_group(group, target_date, since_date, all_pending, limit, now_label)

    def _process_group(
        self,
        group: AccountGroup,
        target_date: datetime.date | None,
        since_date: datetime.date | None,
        all_pending: bool,
        limit: int,
        now_label: str,
    ):
        qs = Expense.objects.filter(
            group=group,
            is_deleted=False,
            category__isnull=True,
            category_source='NONE',
        )
        if all_pending:
            self.stdout.write(f"[{now_label}] [{group.name}] Scanning all uncategorised expenses...")
        elif target_date:
            qs = qs.filter(txn_date=target_date)
            self.stdout.write(f"[{now_label}] [{group.name}] Scanning expenses for {target_date}...")
        elif since_date:
            qs = qs.filter(txn_date__gte=since_date)
            self.stdout.write(f"[{now_label}] [{group.name}] Scanning uncategorised expenses since {since_date}...")

        triaged_count = qs.filter(review_reason__in=_MANUAL_TRIAGE_REASONS).count()
        qs = qs.exclude(review_reason__in=_MANUAL_TRIAGE_REASONS).order_by('-txn_date', '-id')
        if limit:
            qs = qs[:limit]
        pending = list(qs)
        if not pending:
            if triaged_count:
                self.stdout.write(
                    self.style.SUCCESS(
                        f"[{now_label}] [{group.name}] No AI-eligible pending transactions "
                        f"({triaged_count} awaiting manual triage)."
                    )
                )
            else:
                self.stdout.write(self.style.SUCCESS(f"[{now_label}] [{group.name}] No pending transactions to categorise."))
            return

        self.stdout.write(f"[{now_label}] [{group.name}] Found {len(pending)} transactions to evaluate with AI.")
        updated = categorise_expenses_with_ai(group, pending)
        if updated:
            self.stdout.write(
                self.style.SUCCESS(f"[{now_label}] [{group.name}] Successfully categorised {updated}/{len(pending)} transactions.")
            )
        else:
            self.stdout.write(
                self.style.WARNING(
                    f"[{now_label}] [{group.name}] Categorised 0/{len(pending)} transactions (AI returned no valid predictions or failed)."
                )
            )
