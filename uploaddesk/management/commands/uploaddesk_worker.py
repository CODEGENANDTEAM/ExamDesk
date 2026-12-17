import signal
import time

from django.core.management.base import BaseCommand

from uploaddesk import jobs


class Command(BaseCommand):
    help = "Run UploadDesk copy-check jobs. With --loop N, keep running and poll every N seconds."

    def add_arguments(self, parser):
        parser.add_argument("--loop", type=float, default=0, help="Poll interval in seconds; 0 runs the queue once and exits.")

    def handle(self, *args, **options):
        interval = options["loop"]
        stop = {"now": False}

        def _stop(*_):
            stop["now"] = True

        signal.signal(signal.SIGTERM, _stop)
        signal.signal(signal.SIGINT, _stop)
        requeued = jobs.requeue_stale()
        if requeued:
            self.stdout.write(f"requeued {requeued} stale job(s)")
        # Load the embedding model once, up front (not on the first upload).
        from uploaddesk.embeddings import get_engine

        self.stdout.write(f"uploaddesk worker: embedding engine {get_engine().name}")
        while True:
            jobs.queue_final_checks()
            n = jobs.run_pending(limit=10)
            if n:
                self.stdout.write(f"ran {n} job(s)")
            if not interval or stop["now"]:
                return
            if not n:
                time.sleep(interval)
