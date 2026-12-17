"""Download the embedding model for reworded-copy detection (pinned, SHA-256 checked).

The production image already contains it (Dockerfile.production); use this for
local development and CI:

    python manage.py uploaddesk_fetch_model [--dir PATH]
"""
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from uploaddesk import model_manifest


class Command(BaseCommand):
    help = "Download the pinned MiniLM ONNX model and vocabulary into UPLOADDESK_MODEL_DIR."

    def add_arguments(self, parser):
        parser.add_argument("--dir", default=settings.UPLOADDESK_MODEL_DIR)

    def handle(self, *args, **options):
        try:
            model_manifest.fetch(options["dir"], log=self.stdout.write)
        except (OSError, RuntimeError) as exc:
            raise CommandError(str(exc)) from exc
