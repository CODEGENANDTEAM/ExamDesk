#!/usr/bin/env bash
# Show whether ExamDesk is up, and recent logs.
#
#   ./deploy/status.sh            # services, health, last backup
#   ./deploy/status.sh logs web   # follow one service's logs (web|scheduler|uploaddesk-worker|postgres|redis)

# shellcheck source=lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
require docker

if [ "${1:-}" = "logs" ]; then
  dc logs -f --tail 100 "${2:-web}"
  exit 0
fi

info "Services"
dc ps --format 'table {{.Service}}\t{{.State}}\t{{.Status}}'

info "Readiness"
if out="$(probe_ready 2>/dev/null)"; then ok "ready: $out"; else warn "readiness check failed - try: ./deploy/status.sh logs web"; fi

domain="$(env_get EXAMDESK_DOMAIN)"
if [ -n "$domain" ] && curl -fsS --max-time 10 "https://$domain/healthz/live/" >/dev/null 2>&1; then
  ok "https://$domain answers"
elif [ -n "$domain" ]; then
  warn "https://$domain does not answer (DNS, Caddy, or certificate)"
fi

up_domain="$(env_get UPLOADDESK_DOMAIN)"
if [ -n "$up_domain" ] && curl -fsS --max-time 10 "https://$up_domain/healthz/live/" >/dev/null 2>&1; then
  ok "https://$up_domain (UploadDesk) answers"
elif [ -n "$up_domain" ]; then
  warn "https://$up_domain (UploadDesk) does not answer (DNS, Caddy, or certificate)"
fi

info "Last backup"
last="$(latest_backup)"
if [ -n "$last" ]; then ok "$last"; else warn "none yet - run ./deploy/backup.sh (and sudo ./deploy/backup.sh --install-cron)"; fi
