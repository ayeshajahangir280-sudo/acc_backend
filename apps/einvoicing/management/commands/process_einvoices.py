from django.core.management.base import BaseCommand

from apps.einvoicing import services


class Command(BaseCommand):
    help = "Send due e-invoice retries and poll the ASP for delivery / FTA reporting status. Run every few minutes from a scheduler."

    def handle(self, *args, **options):
        sent, polled = services.process_due()
        self.stdout.write(f"retried {sent}, polled {polled}")
