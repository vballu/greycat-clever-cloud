#!/bin/bash -l
# One backup run (backup.py), started every 10 minutes by the scheduled job of the repository,
# deploy/linux/clevercloud/cron.sh, on the application whose SCENARIO_ROLE is oxigraph, while
# OXIGRAPH_BACKUP_INTERVAL_HOURS is above 0. It sends nothing until the latest snapshot is
# OXIGRAPH_BACKUP_INTERVAL_HOURS old. Exit code 3 and an ALERT line when the latest snapshot is older than
# OXIGRAPH_BACKUP_MAX_AGE_HOURS.
# The shebang loads the environment of the application (bash -l): cron starts jobs with an empty environment.
# backup.py then runs with the variables it reads only: the gate password and the load settings stay out of it.
# Every other variable is removed from the environment, never copied to a command line.
set -euo pipefail
# From the module folder: the FS Bucket is mounted on its data/ folder (OXIGRAPH_MOUNT, common.sh).
cd "$(dirname "$0")/.."
source clevercloud/common.sh
tools="$OXIGRAPH_TOOLS"
export OXIGRAPH_BIN="$tools/bin/oxigraph-${OXIGRAPH_VERSION:?OXIGRAPH_VERSION is not set: the environment of the application did not load}"
mounted "$PWD/$OXIGRAPH_MOUNT"
export OXIGRAPH_STORE_DIR="$PWD/$OXIGRAPH_MOUNT/store"
export RESTIC_BIN="$tools/bin/restic"
export OXIGRAPH_BACKUP_LOCK="$tools/backup.lock"
export OXIGRAPH_BACKUP_CHECK_STAMP="$tools/backup.last-check"
python="$tools/venv/bin/python"
kept=" PATH HOME LANG TZ OXIGRAPH_BIN RESTIC_BIN OXIGRAPH_BACKUP_LOCK OXIGRAPH_BACKUP_CHECK_STAMP \
OXIGRAPH_BACKUP_INTERVAL_HOURS OXIGRAPH_BACKUP_MAX_AGE_HOURS OXIGRAPH_BACKUP_CHECK_INTERVAL_HOURS \
OXIGRAPH_BACKUP_SEND_TIMEOUT_HOURS OXIGRAPH_BACKUP_KEEP_DAILY OXIGRAPH_BACKUP_KEEP_WEEKLY OXIGRAPH_BACKUP_KEEP_MONTHLY \
OXIGRAPH_BACKUP_COMPRESSION OXIGRAPH_BACKUP_HOST OXIGRAPH_BACKUP_DESTINATION OXIGRAPH_BACKUP_BUCKET \
OXIGRAPH_BACKUP_PREFIX RESTIC_REPOSITORY OXIGRAPH_BACKUP_S3_KEY_ID OXIGRAPH_BACKUP_S3_KEY_SECRET \
OXIGRAPH_BACKUP_S3_REGION RESTIC_PASSWORD OXIGRAPH_STORE_DIR OXIGRAPH_WRITABLE CELLAR_ADDON_HOST CELLAR_ADDON_KEY_ID \
CELLAR_ADDON_KEY_SECRET "
while IFS= read -r name; do
  case "$kept" in
    *" $name "*) ;;
    *) unset "$name" ;;
  esac
done < <(compgen -e)
exec "$python" clevercloud/backup.py
