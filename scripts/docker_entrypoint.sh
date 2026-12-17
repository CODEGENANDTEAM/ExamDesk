#!/bin/sh
set -eu

# UploadDesk storage on the uploads volume (see docker-compose.production.yml).
for dir in "${UPLOADDESK_MEDIA_ROOT:-}" "${UPLOADDESK_TEMP_DIR:-}"; do
  [ -n "$dir" ] && mkdir -p "$dir" 2>/dev/null || true
done

case "${1:-web}" in
  migrate)
    exec python manage.py migrate --noinput
    ;;
  web)
    exec daphne -b 0.0.0.0 -p "${PORT:-8000}" examdesk.asgi:application
    ;;
  scheduler)
    # Server-side auto-submit: closes attempts whose time is up even when the
    # student's browser is gone. Idempotent; a restart mid-cycle is harmless.
    exec python manage.py close_expired_attempts --loop "${SCHEDULER_INTERVAL_SECONDS:-15}"
    ;;
  worker)
    # UploadDesk copy checks (text, reworded passages, code), queued by uploads.
    exec python manage.py uploaddesk_worker --loop "${UPLOADDESK_WORKER_INTERVAL:-5}"
    ;;
  manage)
    shift
    exec python manage.py "$@"
    ;;
  *)
    echo "Unknown service mode: $1" >&2
    exit 64
    ;;
esac
