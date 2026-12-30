import logging

from django.core.management.base import BaseCommand, CommandError

from portfolio.services import sync_zerodha_from_sheets

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = 'Sync all Zerodha accounts from Google Sheets.'

    def handle(self, *args, **options):
        try:
            results = sync_zerodha_from_sheets()
        except Exception as e:
            logger.exception("Sheets sync failed")
            raise CommandError(f"Sheets sync failed: {e}") from e

        errors = []
        for r in results:
            if 'error' in r:
                msg = f"{r['account']} — {r['error']}"
                errors.append(msg)
                self.stderr.write(self.style.ERROR(f"Failed: {msg}"))
            else:
                self.stdout.write(self.style.SUCCESS(
                    f"Synced {r['account']}: "
                    f"{r['stocks']} stocks, "
                    f"{r['index_mf']} index MFs, "
                    f"{r['other_mf']} other MFs"
                ))

        if not results:
            self.stdout.write(self.style.WARNING(
                "No accounts configured with sheet IDs. "
                "Add sheet_id via Django admin for your Zerodha accounts."
            ))

        if errors:
            raise CommandError(
                f"Sheets sync failed for {len(errors)} account(s): " + "; ".join(errors)
            )
