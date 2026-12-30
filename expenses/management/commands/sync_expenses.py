import logging

from django.core.management.base import BaseCommand, CommandError

from expenses.models import GmailAccount
from expenses.subscriptions import auto_log_due_subscriptions
from expenses.sync import sync_account

logger = logging.getLogger(__name__)
CRON_MAX_MESSAGES = 2000


class Command(BaseCommand):
    help = 'Pulls new bank / card alert emails from every connected Gmail inbox and records them as expenses.'

    def add_arguments(self, parser):
        parser.add_argument('--email', help='Only sync this connected address.')
        parser.add_argument('--budget', type=int, default=0, help='Seconds per mailbox before stopping (0 = no limit).')

    def handle(self, *args, **options):
        accounts = GmailAccount.objects.filter(is_active=True).select_related('group')
        if options.get('email'):
            accounts = accounts.filter(email=options['email'].lower())
        failures = []
        if not accounts:
            self.stdout.write('No active Gmail accounts to sync.')
        else:
            for account in accounts:
                result = sync_account(account, time_budget=options['budget'] or None, max_messages=CRON_MAX_MESSAGES)
                if result.error:
                    msg = f'{account.email}: {result.error}'
                    logger.error('Gmail sync failed for %s: %s', account.email, result.error)
                    self.stderr.write(self.style.ERROR(msg))
                    failures.append(msg)
                    continue
                self.stdout.write(self.style.SUCCESS(
                    f'{account.email}: {result.transactions} transactions, {result.statements} statements, '
                    f'{result.payments} payments, {result.ignored} ignored, {result.errors} errors'
                    f'{"" if result.complete else " (partial — will continue next run)"}'
                ))
        if not options.get('email'):
            auto_logged = auto_log_due_subscriptions()
            if auto_logged:
                self.stdout.write(self.style.SUCCESS(f'Auto-logged {auto_logged} due cash subscription(s).'))
        if failures:
            raise CommandError(f'Gmail sync failed for {len(failures)} account(s): ' + '; '.join(failures))
