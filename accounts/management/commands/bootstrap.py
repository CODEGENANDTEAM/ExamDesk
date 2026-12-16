"""Idempotent first-run setup used by deploy/install.sh.

Creates the platform superuser (Django admin only) and, if no college exists,
a first college with its college-admin account. Passwords come from the
environment so they are never on the command line.
"""
import os

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from accounts.models import College, Role, User


class Command(BaseCommand):
    help = "Create the platform superuser and the first college admin (idempotent)."

    def add_arguments(self, parser):
        parser.add_argument("--college", default="My College")
        parser.add_argument("--superuser", default=os.getenv("EXAMDESK_SUPERUSER", "platform"))
        parser.add_argument("--admin", default=os.getenv("EXAMDESK_ADMIN_USER", "admin"))

    @transaction.atomic
    def handle(self, *args, college, superuser, admin, **options):
        su_password = os.getenv("EXAMDESK_SUPERUSER_PASSWORD", "")
        admin_password = os.getenv("EXAMDESK_ADMIN_PASSWORD", "")
        if not User.objects.filter(username=superuser).exists():
            if len(su_password) < 12:
                raise CommandError("EXAMDESK_SUPERUSER_PASSWORD (12+ characters) is required")
            User.objects.create_superuser(username=superuser, password=su_password, email="")
            self.stdout.write(f"created platform superuser '{superuser}'")
        if not College.objects.exists():
            c = College.objects.create(name=college)
            self.stdout.write(f"created college '{c.name}'")
        c = College.objects.order_by("id").first()
        if not User.objects.filter(username=admin).exists():
            if len(admin_password) < 12:
                raise CommandError("EXAMDESK_ADMIN_PASSWORD (12+ characters) is required")
            User.objects.create_user(username=admin, password=admin_password, college=c, role=Role.ADMIN, first_name="College admin")
            self.stdout.write(f"created college admin '{admin}' for '{c.name}'")
        self.stdout.write("bootstrap complete")
