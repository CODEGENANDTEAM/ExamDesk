#!/usr/bin/env bash
# Update ExamDesk to the latest code on the current branch.
#
#   ./deploy/update.sh            # backup, pull, rebuild, restart, health-check
#   ./deploy/update.sh --no-pull  # rebuild what is already checked out
#
# Do not update during a running exam: the web container restarts. Answers are
# saved server-side and browsers retry, but the live monitor reconnects.

# shellcheck source=lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

PULL=1
[ "${1:-}" = "--no-pull" ] && PULL=0

require docker git
[ -f "$ENV_FILE" ] || die "Not installed yet. Run deploy/install.sh <domain> first."
cd "$REPO_ROOT" || exit 1

previous="$(git rev-parse --short HEAD)"

info "Backing up before the update"
"$DEPLOY_DIR/backup.sh"

if [ "$PULL" -eq 1 ]; then
  info "Pulling the latest code"
  [ -z "$(git status --porcelain --untracked-files=no)" ] || die "Local changes in tracked files. Commit or stash them first: git status"
  git pull --ff-only
fi
current="$(git rev-parse --short HEAD)"
ok "$previous -> $current"

info "Rebuilding"
dc build --pull

info "Restarting (migrations run first)"
dc up -d --remove-orphans

if wait_healthy 300; then
  docker image prune -f >/dev/null 2>&1 || true
  ok "Updated to $current"
else
  echo
  warn "The new version is not healthy. To roll back to $previous:"
  echo "    git checkout $previous && ./deploy/update.sh --no-pull"
  echo "  and if a migration changed the database, restore the backup taken above:"
  echo "    ./deploy/restore.sh $(latest_backup)"
  exit 1
fi
