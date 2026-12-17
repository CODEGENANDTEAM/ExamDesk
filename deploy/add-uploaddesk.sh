#!/usr/bin/env bash
# Serve UploadDesk (document submissions with copy detection) on its own domain,
# from the ExamDesk installation on this server. Same app, database and logins.
#
#   sudo deploy/add-uploaddesk.sh uploaddesk.codexonic.cloud
#   sudo deploy/add-uploaddesk.sh uploaddesk.codexonic.cloud --no-caddy   # no reverse proxy
#
# Before running: ExamDesk is installed and up to date (deploy/update.sh), and
# the domain's A record points at this server (the same IP as examdesk's).
#
# What it does: records UPLOADDESK_DOMAIN in deploy/.env.production and adds it
# to DJANGO_ALLOWED_HOSTS and DJANGO_CSRF_TRUSTED_ORIGINS; creates the AxonDesk
# integrity token if there is none; restarts the containers; writes
# /etc/caddy/sites/uploaddesk.caddy (25 MB request limit) and reloads Caddy;
# checks https://<domain>/healthz/live/.

# shellcheck source=lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

UP=""
USE_CADDY=1
while [ $# -gt 0 ]; do
  case "$1" in
    --no-caddy) USE_CADDY=0; shift ;;
    -h|--help) sed -n '2,16p' "$0"; exit 0 ;;
    -*) die "Unknown option: $1" ;;
    *) if [ -z "$UP" ]; then UP="$1"; else die "Unexpected argument: $1"; fi; shift ;;
  esac
done
[ -n "$UP" ] || die "Usage: $0 <uploaddesk domain> [--no-caddy]"
case "$UP" in
  *[!A-Za-z0-9.-]*|.*|*.) die "'$UP' is not a valid hostname" ;;
esac

require docker openssl curl
[ -f "$ENV_FILE" ] || die "ExamDesk is not installed here yet. Run deploy/install.sh <examdesk domain> first."
DOMAIN="$(env_get EXAMDESK_DOMAIN)"
PORT="$(env_get EXAMDESK_PORT)"; PORT="${PORT:-$DEFAULT_PORT}"
[ -n "$DOMAIN" ] || die "EXAMDESK_DOMAIN is missing from $ENV_FILE"
[ "$UP" != "$DOMAIN" ] || die "UploadDesk needs its own domain, not $DOMAIN"
if [ "$USE_CADDY" -eq 1 ]; then
  require caddy
  [ -w "$CADDY_SITES_DIR" ] || die "Cannot write $CADDY_SITES_DIR. Run with sudo, or use --no-caddy."
fi
cd "$REPO_ROOT" || exit 1

info "Recording $UP in ${ENV_FILE#"$REPO_ROOT"/}"
token="$(env_get AXONDESK_INTEGRITY_TOKEN)"
NEW_TOKEN=0
if [ -z "$token" ]; then token="$(rand_hex 32)"; NEW_TOKEN=1; fi
tmp="$(mktemp)"
grep -vE '^(UPLOADDESK_DOMAIN|DJANGO_ALLOWED_HOSTS|DJANGO_CSRF_TRUSTED_ORIGINS|AXONDESK_INTEGRITY_TOKEN)=' "$ENV_FILE" > "$tmp"
{
  cat "$tmp"
  echo "UPLOADDESK_DOMAIN=$UP"
  echo "DJANGO_ALLOWED_HOSTS=$(allowed_hosts "$DOMAIN" "$UP")"
  echo "DJANGO_CSRF_TRUSTED_ORIGINS=$(csrf_origins "$DOMAIN" "$UP")"
  echo "AXONDESK_INTEGRITY_TOKEN=$token"
} > "$ENV_FILE"
rm -f "$tmp"
chmod 600 "$ENV_FILE"
ok "settings updated"

info "Restarting ExamDesk with UploadDesk (web, scheduler, uploaddesk-worker)"
dc up -d --remove-orphans
wait_healthy 300 || die "The web service did not start. Fix the error above, then re-run this script."

if [ "$USE_CADDY" -eq 1 ]; then
  info "Publishing https://$UP through Caddy"
  write_caddy_site uploaddesk "$UP" "$PORT" 25MB
  info "Checking https://$UP (certificate issuance can take a minute)"
  LIVE=0
  for _ in $(seq 1 24); do
    if curl -fsS --max-time 10 "https://$UP/healthz/live/" >/dev/null 2>&1; then ok "https://$UP is live"; LIVE=1; break; fi
    sleep 5
  done
  if [ "$LIVE" -ne 1 ]; then
    warn "https://$UP did not answer yet. Usually DNS: its A record must be this server's IP."
    warn "then: journalctl -u caddy --since -10m"
  fi
fi

echo
echo "${C_BOLD}UploadDesk is set up.${C_OFF}"
echo "  Students:  https://$UP/   (submission code + roll number + student ID)"
echo "  Faculty:   https://$DOMAIN/staff/uploads/"
if [ "$NEW_TOKEN" -eq 1 ]; then
  echo
  echo "  A new AxonDesk integrity token was written to ${ENV_FILE#"$REPO_ROOT"/} (AXONDESK_INTEGRITY_TOKEN)."
  echo "  Put the SAME value in AxonDesk's deploy/.env.production as AXONDESK_INTEGRITY_TOKEN and restart"
  echo "  AxonDesk, so students it bars cannot upload. Show it with:"
  echo "    sudo grep '^AXONDESK_INTEGRITY_TOKEN=' ${ENV_FILE}"
  echo "  Until then, uploads are refused for colleges with an AxonDesk tenant (fail-closed)."
  echo "  To allow them meanwhile: UPLOADDESK_INTEGRITY_FAIL_MODE=open in the env file, then dc up -d."
fi
