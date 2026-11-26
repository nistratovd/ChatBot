from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.utils import timezone

from app.web.models import RequestWindow, UsedConfirmation


class Command(BaseCommand):
    help = "Clean up expired sessions, rate counters, and confirmation claims."

    def handle(self, *args, **options):
        now = timezone.now()
        RequestWindow.objects.filter(expires_at__lt=now).delete()
        UsedConfirmation.objects.filter(expires_at__lt=now).delete()
        call_command("clearsessions")
