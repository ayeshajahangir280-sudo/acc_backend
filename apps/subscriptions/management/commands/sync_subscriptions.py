from django.core.management.base import BaseCommand

from apps.subscriptions import services


class Command(BaseCommand):
    help = "Record subscriptions that entered their grace period or expired. Enforcement does not depend on this; it keeps the stored status and history current."

    def handle(self, *args, **options):
        self.stdout.write(f"updated {services.sync_all()}")
