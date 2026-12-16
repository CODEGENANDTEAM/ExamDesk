#!/bin/sh
set -eu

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
  manage)
    shift
    exec python manage.py "$@"
    ;;
  *)
    echo "Unknown service mode: $1" >&2
    exit 64
    ;;
esac
