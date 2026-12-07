#!/bin/bash -l
# restic.sh ARGS...: bin/restic ARGS on the backup application, for an operator in a clever ssh session.
# The application holds the keys of its S3 destination as CELLAR_ADDON_KEY_ID and CELLAR_ADDON_KEY_SECRET (its Cellar
# add-on) or as BACKUP_S3_KEY_ID and BACKUP_S3_KEY_SECRET (an S3 bucket of the installation), and restic reads
# AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY: bin/restic alone finds no credentials. This script loads the environment
# of the application (bash -l), as the scheduled jobs do, gives restic the keys of BACKUP_DESTINATION under its own
# names (restic_ready), and prints no setting.
# One command is stopped after BACKUP_SEND_TIMEOUT_HOURS (backup.send_timeout_hours of the module), the bound of the
# send of an archive: restic retries some errors without end. timeout runs in the foreground, so that Ctrl-C in the
# session reaches restic: without it, timeout moves restic out of the process group of the terminal, and Ctrl-C does
# nothing until the bound. The tests alone set SCENARIO_TEST_RESTIC_SECONDS, to reach the bound in a second.
set -euo pipefail
cd "$(dirname "$0")/.."
source clevercloud/common.sh
role backup
[ $# -gt 0 ] || die "usage: clevercloud/restic.sh <restic command> [arguments], for example: snapshots --tag greycat-backup"
restic_ready
seconds="$(send_timeout_seconds)"
if [ -n "${SCENARIO_TEST_RESTIC_SECONDS:-}" ]; then seconds="$SCENARIO_TEST_RESTIC_SECONDS"; fi
[[ "$seconds" =~ ^[1-9][0-9]*$ ]] || die "SCENARIO_TEST_RESTIC_SECONDS is not a number of seconds"
code=0
timeout --foreground "$seconds" bin/restic "$@" || code=$?
if [ "$code" = 124 ]; then die "restic $1 did not finish in $seconds s: read the lines above (bucket, S3 keys)"; fi
exit "$code"
