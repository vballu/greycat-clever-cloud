#!/usr/bin/env bash
# CC_RUN_COMMAND of the backup application: checks the FS Bucket mount and the restic repository, creates the
# repository the first time, then answers the health check of the platform. The work happens in clevercloud/cron.sh.
set -euo pipefail
cd "$(dirname "$0")/.."
source clevercloud/common.sh

role backup
single_instance
mounted "$PWD/store"
restic_ready
# The bound of every send, checked at the start: a wrong value stops the start, not each round.
send_timeout_seconds > /dev/null

# restic 0.17 and later exit with code 10 when the repository does not exist. Any other failure stops the start:
# wrong password (an existing repository needs its own: backup_repository_password), S3 keys refused, S3 service out
# of reach.
code=0
restic_within "$OPEN_SECONDS" cat config > /dev/null || code=$?
case "$code" in
  0) echo "restic repository ready" ;;
  # A failed init stops the start: a command before && would not stop it under set -e.
  10) restic_within "$OPEN_SECONDS" init > /dev/null || die "restic cannot create its repository: read the line above (bucket, S3 keys)"
      echo "restic repository created" ;;
  *) die "restic cannot open its repository (code $code): read the line above" ;;
esac

health_server "$PWD/work/health"
# shellcheck disable=SC2154  # health_pid is set by health_server (common.sh)
trap 'kill "$health_pid" 2>/dev/null || true; exit 0' TERM INT HUP
wait "$health_pid" || true
die "the health server stopped by itself"
