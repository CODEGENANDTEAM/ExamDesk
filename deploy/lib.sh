#!/usr/bin/env bash
# Shared helpers for the ExamDesk deploy scripts. Sourced, not executed.
# Adapted from AxonDesk's deploy/lib.sh: same layout, separate Compose project,
# env file, backup directory and Caddy site file, so both apps share one VPS.

set -euo pipefail

DEPLOY_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$DEPLOY_DIR/.." && pwd)"
ENV_FILE="${EXAMDESK_ENV_FILE:-$DEPLOY_DIR/.env.production}"
PROJECT="${EXAMDESK_PROJECT:-examdesk}"
COMPOSE_FILE="$REPO_ROOT/docker-compose.production.yml"
BACKUP_DIR="${EXAMDESK_BACKUP_DIR:-/var/backups/examdesk}"
# Non-root users in the docker group cannot write /var/backups.
if [ -z "${EXAMDESK_BACKUP_DIR:-}" ] && [ "$(id -u)" -ne 0 ] && ! { mkdir -p "$BACKUP_DIR" 2>/dev/null && [ -w "$BACKUP_DIR" ]; }; then
  BACKUP_DIR="$HOME/examdesk-backups"
fi
CADDY_SITES_DIR="${CADDY_SITES_DIR:-/etc/caddy/sites}"
# AxonDesk listens on 127.0.0.1:8000 on the shared VPS; ExamDesk takes 8100.
DEFAULT_PORT=8100

if [ -t 1 ]; then
  C_BOLD=$'\033[1m'; C_GREEN=$'\033[32m'; C_YELLOW=$'\033[33m'; C_RED=$'\033[31m'; C_OFF=$'\033[0m'
else
  C_BOLD=""; C_GREEN=""; C_YELLOW=""; C_RED=""; C_OFF=""
fi

info() { printf '%s==>%s %s\n' "$C_BOLD" "$C_OFF" "$*"; }
ok()   { printf '%s ok%s  %s\n' "$C_GREEN" "$C_OFF" "$*"; }
warn() { printf '%swarn%s %s\n' "$C_YELLOW" "$C_OFF" "$*" >&2; }
die()  { printf '%sfail%s %s\n' "$C_RED" "$C_OFF" "$*" >&2; exit 1; }

require() {
  for cmd in "$@"; do
    command -v "$cmd" >/dev/null 2>&1 || die "'$cmd' is not installed. Install Docker, Caddy and openssl first (AxonDesk's deploy/setup-server.sh does this)."
  done
}

# docker compose, always against this project, compose file and env file.
dc() {
  docker compose -p "$PROJECT" -f "$COMPOSE_FILE" --env-file "$ENV_FILE" "$@"
}

# Read one KEY=value from the env file without sourcing it.
env_get() {
  local key="$1"
  [ -f "$ENV_FILE" ] || return 0
  { grep -E "^${key}=" "$ENV_FILE" || true; } | tail -n1 | cut -d= -f2-  # a missing key is "", not an error (set -e + pipefail)
}

rand_hex() { openssl rand -hex "$1"; }

# Is something other than our own web container already listening on this port?
port_taken() {
  local port="$1"
  command -v ss >/dev/null 2>&1 || return 1
  ss -ltnH "sport = :$port" 2>/dev/null | grep -q . || return 1
  # Our own container holding it (re-run) is fine.
  local ours
  ours="$(dc ps -q web 2>/dev/null | head -n1 || true)"
  if [ -n "$ours" ] && docker port "$ours" 2>/dev/null | grep -q ":$port\$"; then
    return 1
  fi
  return 0
}

wait_healthy() {
  local timeout="${1:-240}" waited=0 state=""
  info "Waiting for the web service to report healthy (up to ${timeout}s)"
  while [ "$waited" -lt "$timeout" ]; do
    state="$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' \
      "$(dc ps -q web 2>/dev/null | head -n1)" 2>/dev/null || true)"
    case "$state" in
      healthy) ok "web is healthy"; return 0 ;;
      unhealthy) break ;;
    esac
    sleep 5; waited=$((waited + 5))
  done
  warn "web did not become healthy (last state: ${state:-unknown}). Recent logs:"
  dc logs --tail 60 web migrate >&2 || true
  return 1
}

# Probe the app the way Caddy reaches it.
probe_ready() {
  local port host
  port="$(env_get EXAMDESK_PORT)"; port="${port:-$DEFAULT_PORT}"
  host="$(env_get EXAMDESK_DOMAIN)"; host="${host:-127.0.0.1}"
  curl -fsS --max-time 10 -H "Host: $host" -H "X-Forwarded-Proto: https" \
    "http://127.0.0.1:${port}/healthz/ready/"
}

# DJANGO_ALLOWED_HOSTS / DJANGO_CSRF_TRUSTED_ORIGINS for ExamDesk plus, when set, UploadDesk.
allowed_hosts() {
  local up="${2:-}"
  echo "$1${up:+,$up},127.0.0.1,localhost"
}
csrf_origins() {
  local up="${2:-}"
  echo "https://$1${up:+,https://$up}"
}

# Write and activate one Caddy site file: write_caddy_site <file-name> <domain> <port> [<request body limit>]
write_caddy_site() {
  local name="$1" domain="$2" port="$3" body="${4:-}" site
  site="$CADDY_SITES_DIR/$name.caddy"
  {
    echo "# $name - written by deploy/install.sh or deploy/add-uploaddesk.sh. Re-running them rewrites it."
    echo "$domain {"
    echo "	encode zstd gzip"
    if [ -n "$body" ]; then
      echo "	# Uploads are refused above this size before they reach the app."
      echo "	request_body {"
      echo "		max_size $body"
      echo "	}"
    fi
    echo "	# Caddy replaces any client-sent X-Forwarded-For with the real peer address;"
    echo "	# ExamDesk trusts only that last hop for its network allow-list."
    echo "	reverse_proxy 127.0.0.1:$port"
    echo "	header {"
    echo "		-Server"
    echo "	}"
    echo "	log {"
    echo "		output file /var/log/caddy/$name.log {"
    echo "			roll_size 20mb"
    echo "			roll_keep 5"
    echo "		}"
    echo "	}"
    echo "}"
  } > "$site"
  chmod 644 "$site"
  mkdir -p /var/log/caddy && chown caddy:caddy /var/log/caddy 2>/dev/null || true
  caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile >/dev/null || die "Caddy rejected $site"
  chown -R caddy:caddy /var/log/caddy 2>/dev/null || true
  systemctl reload caddy
  ok "Caddy reloaded ($site)"
}

latest_backup() {
  [ -d "$BACKUP_DIR" ] || return 0
  find "$BACKUP_DIR" -mindepth 1 -maxdepth 1 -type d | sort | tail -n1
}
