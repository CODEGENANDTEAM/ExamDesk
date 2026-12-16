#!/usr/bin/env bash
# Restore an ExamDesk backup made by deploy/backup.sh.
#
#   ./deploy/restore.sh /var/backups/examdesk/20261216T034500Z
#
# Replaces the current database. The web and scheduler are stopped meanwhile.

# shellcheck source=lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

src="${1:-}"
[ -n "$src" ] && [ -f "$src/db.dump" ] || die "Usage: $0 <backup directory containing db.dump>"
require docker
[ -f "$ENV_FILE" ] || die "No $ENV_FILE. Copy $src/env.production to $ENV_FILE first."

db="$(env_get POSTGRES_DB)"; db="${db:-examdesk}"
user="$(env_get POSTGRES_USER)"; user="${user:-examdesk}"

printf 'This replaces the ExamDesk database with %s. Type RESTORE to continue: ' "$src"
read -r answer
[ "$answer" = "RESTORE" ] || die "Cancelled"

info "Stopping web and scheduler"
dc stop web scheduler
dc up -d postgres
info "Restoring database"
dc exec -T postgres pg_restore -U "$user" -d "$db" --clean --if-exists --no-owner < "$src/db.dump"
info "Starting ExamDesk"
dc up -d
wait_healthy 300 && ok "Restored from $src"
