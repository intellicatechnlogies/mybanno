from django.core.management.base import BaseCommand

from store.views import expire_stale_payment_attempts


class Command(BaseCommand):
    help = "Expire pending Razorpay payments and release their reserved inventory."

    def handle(self, *args, **options):
        expired_count = expire_stale_payment_attempts()
        self.stdout.write(self.style.SUCCESS(f"Expired {expired_count} pending payment(s)."))
