import time

from django.core.management.base import BaseCommand

from exams.services import purge_expired_snapshots, sweep_expired


class Command(BaseCommand):
    help = (
        "Submit attempts whose time is up (server-side auto-submit) and delete camera snapshots past their "
        "retention. --loop N repeats every N seconds."
    )

    def add_arguments(self, parser):
        parser.add_argument("--loop", type=int, default=0, help="Repeat every N seconds (0 = run once).")

    def handle(self, *args, loop=0, **options):
        while True:
            try:
                count = sweep_expired()
                if count:
                    self.stdout.write(f"auto-submitted {count} attempt(s)")
            except Exception as exc:  # keep the scheduler alive across DB blips
                self.stderr.write(f"sweep failed: {exc}")
            try:
                purged = purge_expired_snapshots()
                if purged:
                    self.stdout.write(f"deleted {purged} expired camera snapshot(s)")
            except Exception as exc:
                self.stderr.write(f"snapshot purge failed: {exc}")
            if not loop:
                return
            time.sleep(loop)
