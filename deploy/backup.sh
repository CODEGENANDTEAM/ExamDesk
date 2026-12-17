#!/usr/bin/env bash
# Back up the ExamDesk database and the secrets file.
#
#   ./deploy/backup.sh                      # one backup now
#   sudo ./deploy/backup.sh --install-cron  # daily at 03:45, keeps 14 days
#
# Output: $EXAMDESK_BACKUP_DIR (default /var/backups/examdesk)/<timestamp>/
#   db.dump          pg_dump custom format (restore with deploy/restore.sh)
#   uploads.tar.gz   UploadDesk documents (the examdesk-uploads volume)
#   env.production   the secrets file
#
# Copy backups off the server too (rclone, rsync, provider snapshots).

# shellcheck source=lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

KEEP_DAYS="${EXAMDESK_BACKUP_KEEP_DAYS:-14}"

if [ "${1:-}" = "--install-cron" ]; then
  [ "$(id -u)" -eq 0 ] || die "Run with sudo to install the cron job"
  cat > /etc/cron.d/examdesk-backup <<CRON
# ExamDesk nightly backup - written by deploy/backup.sh --install-cron
SHELL=/bin/bash
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
45 3 * * * root EXAMDESK_BACKUP_DIR=$BACKUP_DIR $DEPLOY_DIR/backup.sh >> /var/log/examdesk-backup.log 2>&1
CRON
  chmod 644 /etc/cron.d/examdesk-backup
  ok "Nightly backup at 03:45 into $BACKUP_DIR, keeping $KEEP_DAYS days. Log: /var/log/examdesk-backup.log"
  exit 0
fi

require docker
[ -f "$ENV_FILE" ] || die "No $ENV_FILE - is ExamDesk installed here?"

stamp="$(date -u +%Y%m%dT%H%M%SZ)"
dest="$BACKUP_DIR/$stamp"
mkdir -p "$dest"; chmod 700 "$BACKUP_DIR" "$dest"

db="$(env_get POSTGRES_DB)"; db="${db:-examdesk}"
user="$(env_get POSTGRES_USER)"; user="${user:-examdesk}"

info "Dumping database '$db'"
dc exec -T postgres pg_dump -U "$user" -d "$db" -Fc > "$dest/db.dump"
[ -s "$dest/db.dump" ] || die "pg_dump produced an empty file"
ok "db.dump $(du -h "$dest/db.dump" | cut -f1)"

if dc ps -q web 2>/dev/null | grep -q .; then
  dc exec -T web tar -C /data/uploads -czf - files > "$dest/uploads.tar.gz" 2>/dev/null \
    && ok "uploads.tar.gz $(du -h "$dest/uploads.tar.gz" | cut -f1)" \
    || warn "could not archive the uploaded documents (no UploadDesk files yet?)"
fi

cp "$ENV_FILE" "$dest/env.production"; chmod 600 "$dest/env.production"
ok "secrets file"

find "$BACKUP_DIR" -mindepth 1 -maxdepth 1 -type d -mtime +"$KEEP_DAYS" -exec rm -rf {} + 2>/dev/null || true
ok "Backup complete: $dest"
