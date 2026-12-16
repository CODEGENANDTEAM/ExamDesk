#!/usr/bin/env bash
# Install (or re-install) ExamDesk on this server behind Caddy with HTTPS,
# next to AxonDesk (separate Compose project, database, Redis and Caddy site).
#
#   ./deploy/install.sh examdesk.codexonic.cloud
#   ./deploy/install.sh examdesk.codexonic.cloud --port 8101     # 8100 already taken
#   ./deploy/install.sh examdesk.codexonic.cloud --college "Govt. College of Science"
#   ./deploy/install.sh examdesk.local --no-caddy                # no reverse proxy (testing)
#
# First run generates deploy/.env.production with random secrets (chmod 600)
# and two passwords, printed once: the platform superuser (Django admin only)
# and the first college admin. Re-running keeps the existing secrets.
#
# Before running: the domain's A record must point at this server, or Caddy
# cannot obtain the certificate.

# shellcheck source=lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

DOMAIN=""
PORT=""
USE_CADDY=1
COLLEGE="My College"

while [ $# -gt 0 ]; do
  case "$1" in
    --port) PORT="${2:?--port needs a value}"; shift 2 ;;
    --no-caddy) USE_CADDY=0; shift ;;
    --college) COLLEGE="${2:?--college needs a value}"; shift 2 ;;
    -h|--help) sed -n '2,15p' "$0"; exit 0 ;;
    -*) die "Unknown option: $1" ;;
    *) if [ -z "$DOMAIN" ]; then DOMAIN="$1"; else die "Unexpected argument: $1"; fi; shift ;;
  esac
done

[ -n "$DOMAIN" ] || DOMAIN="$(env_get EXAMDESK_DOMAIN)"
[ -n "$DOMAIN" ] || die "Usage: $0 <domain> [--port N] [--no-caddy] [--college NAME]"
case "$DOMAIN" in
  *[!A-Za-z0-9.-]*|.*|*.|"") die "'$DOMAIN' is not a valid hostname" ;;
esac
if [ -n "$PORT" ]; then
  case "$PORT" in *[!0-9]*|"") die "--port must be a number" ;; esac
fi

require docker openssl curl
docker compose version >/dev/null 2>&1 || die "The docker compose plugin is missing."
if [ "$USE_CADDY" -eq 1 ]; then
  require caddy
  [ -d "$CADDY_SITES_DIR" ] || die "$CADDY_SITES_DIR does not exist. The main Caddyfile must 'import $CADDY_SITES_DIR/*.caddy' (AxonDesk's setup does this)."
  [ -w "$CADDY_SITES_DIR" ] || die "Cannot write $CADDY_SITES_DIR. Run with sudo, or use --no-caddy."
fi

cd "$REPO_ROOT" || exit 1

# ---------------------------------------------------------------- secrets
if [ -f "$ENV_FILE" ]; then
  info "Keeping existing secrets in ${ENV_FILE#"$REPO_ROOT"/}"
  existing_port="$(env_get EXAMDESK_PORT)"
  PORT="${PORT:-${existing_port:-$DEFAULT_PORT}}"
  tmp="$(mktemp)"
  grep -vE '^(EXAMDESK_DOMAIN|EXAMDESK_PORT|DJANGO_ALLOWED_HOSTS|DJANGO_CSRF_TRUSTED_ORIGINS)=' "$ENV_FILE" > "$tmp"
  {
    cat "$tmp"
    echo "EXAMDESK_DOMAIN=$DOMAIN"
    echo "EXAMDESK_PORT=$PORT"
    echo "DJANGO_ALLOWED_HOSTS=$DOMAIN,127.0.0.1,localhost"
    echo "DJANGO_CSRF_TRUSTED_ORIGINS=https://$DOMAIN"
  } > "$ENV_FILE"
  rm -f "$tmp"
  FIRST_RUN=0
else
  PORT="${PORT:-$DEFAULT_PORT}"
  if port_taken "$PORT"; then
    die "Port $PORT is already in use on this server (AxonDesk uses 8000). Pick another: --port 8101"
  fi
  info "Generating secrets into ${ENV_FILE#"$REPO_ROOT"/}"
  SU_PASSWORD="$(rand_hex 12)"
  ADMIN_PASSWORD="$(rand_hex 12)"
  umask 077
  cat > "$ENV_FILE" <<ENV
# ExamDesk production settings. Generated $(date -u +%Y-%m-%dT%H:%M:%SZ).
# Keep this file private (chmod 600) and backed up.
EXAMDESK_DOMAIN=$DOMAIN
EXAMDESK_PORT=$PORT
EXAMDESK_BIND_ADDRESS=127.0.0.1
EXAMDESK_IMAGE_TAG=local
DJANGO_ALLOWED_HOSTS=$DOMAIN,127.0.0.1,localhost
DJANGO_CSRF_TRUSTED_ORIGINS=https://$DOMAIN
DJANGO_SECRET_KEY=$(rand_hex 40)
POSTGRES_DB=examdesk
POSTGRES_USER=examdesk
POSTGRES_PASSWORD=$(rand_hex 24)
REDIS_PASSWORD=$(rand_hex 24)
AXONDESK_ISSUER=https://axondesk.codexonic.cloud
AXONDESK_JWKS_URL=https://axondesk.codexonic.cloud/.well-known/axondesk-attestation.json
EXAMDESK_SUPERUSER=platform
EXAMDESK_SUPERUSER_PASSWORD=$SU_PASSWORD
EXAMDESK_ADMIN_USER=admin
EXAMDESK_ADMIN_PASSWORD=$ADMIN_PASSWORD
SCHEDULER_INTERVAL_SECONDS=15
LOG_LEVEL=INFO
ENV
  chmod 600 "$ENV_FILE"
  FIRST_RUN=1
fi
ok "settings ready (domain $DOMAIN, local port $PORT)"

# ---------------------------------------------------------------- build + start
info "Building the ExamDesk image"
dc build
ok "image built"

info "Starting PostgreSQL, Redis, migrations, web and scheduler"
dc up -d --remove-orphans
wait_healthy 300 || die "The web service did not start. Fix the error above, then re-run this script."

info "Creating the platform superuser and the first college admin"
dc run --rm --no-deps web manage bootstrap --college "$COLLEGE"

# ---------------------------------------------------------------- Caddy
if [ "$USE_CADDY" -eq 1 ]; then
  info "Publishing https://$DOMAIN through Caddy"
  site="$CADDY_SITES_DIR/$PROJECT.caddy"
  cat > "$site" <<CADDY
# ExamDesk - written by deploy/install.sh. Re-running the installer rewrites it.
$DOMAIN {
	encode zstd gzip
	# Caddy replaces any client-sent X-Forwarded-For with the real peer address;
	# ExamDesk trusts only that last hop for its network allow-list.
	reverse_proxy 127.0.0.1:$PORT
	header {
		-Server
	}
	log {
		output file /var/log/caddy/$PROJECT.log {
			roll_size 20mb
			roll_keep 5
		}
	}
}
CADDY
  chmod 644 "$site"
  mkdir -p /var/log/caddy && chown caddy:caddy /var/log/caddy 2>/dev/null || true
  caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile >/dev/null || die "Caddy rejected $site"
  chown -R caddy:caddy /var/log/caddy 2>/dev/null || true
  systemctl reload caddy
  ok "Caddy reloaded"

  info "Checking https://$DOMAIN (certificate issuance can take a minute)"
  for _ in $(seq 1 24); do
    if curl -fsS --max-time 10 "https://$DOMAIN/healthz/live/" >/dev/null 2>&1; then
      ok "https://$DOMAIN is live"
      LIVE=1; break
    fi
    sleep 5
  done
  if [ "${LIVE:-0}" -ne 1 ]; then
    warn "https://$DOMAIN did not answer yet. Usually DNS: its A record must be this server's IP."
    warn "then: journalctl -u caddy --since -10m"
  fi
else
  probe_ready >/dev/null && ok "app answers on 127.0.0.1:$PORT (no reverse proxy)"
fi

echo
echo "${C_BOLD}ExamDesk is installed.${C_OFF}"
if [ "$USE_CADDY" -eq 1 ]; then echo "  URL:        https://$DOMAIN/"; else echo "  URL:        http://127.0.0.1:$PORT/"; fi
echo "  College admin:   $(env_get EXAMDESK_ADMIN_USER)"
echo "  Platform admin:  $(env_get EXAMDESK_SUPERUSER)  (Django admin at /django-admin/ only)"
if [ "$FIRST_RUN" -eq 1 ]; then
  echo "  Passwords are in ${ENV_FILE#"$REPO_ROOT"/} (EXAMDESK_ADMIN_PASSWORD, EXAMDESK_SUPERUSER_PASSWORD)."
  echo "  Change them after the first sign-in."
fi
echo
echo "  Status: ./deploy/status.sh   Update: ./deploy/update.sh   Backup: ./deploy/backup.sh"
