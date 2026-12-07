#!/bin/bash -l
# The scheduled job of clevercloud/cron.json at the root of the repository, every 10 minutes, under flock. Every
# application that deploys this repository reads that file: this script does the work of its role (SCENARIO_ROLE),
# and nothing on any other application.
#   greycat   with backups on (BACKUP_INTERVAL_HOURS): clevercloud/backup-archive.sh, nothing otherwise;
#   backup    clevercloud/backup-send.sh;
#   oxigraph  the Oxigraph application of examples/sparql/compare-oxigraph, with backups on
#             (OXIGRAPH_BACKUP_INTERVAL_HOURS above 0): its clevercloud/backup.sh, nothing otherwise.
# The shebang loads the environment of the application (bash -l): cron starts jobs with an empty environment.
# That environment holds every password of the application. Each half runs in an emptied environment that holds only
# the settings it reads: no account password of GreyCat stays in the process during a backup.
set -euo pipefail
cd "$(dirname "$0")/.."

# run_with_only SCRIPT NAME...: exec of SCRIPT with PATH, HOME and each given setting that is set, and nothing else.
# env -i starts from an empty environment: no other variable reaches SCRIPT, whatever its name, and no exported
# function. The kept values go through file descriptor 3, one "export NAME=<value quoted by printf %q>" line each,
# plain strings with no attribute, which a new bash reads, then runs SCRIPT: the command lines of env and of that bash
# hold the path of SCRIPT alone, never a value, which any process of the instance could read there
# (ps, /proc/<pid>/cmdline). That bash reads no startup file (--norc --noprofile): without SHLVL, a bash -c whose input
# is a socket would otherwise read ~/.bashrc of the account. It closes descriptor 3 before SCRIPT; the descriptor that
# bash opens for the process substitution (63, read end of the pipe) stays open in SCRIPT, emptied, its writer ended,
# nothing left to read.
run_with_only() {
  local run_script="$1" run_name run_kept=()
  shift
  [ -n "${PATH+x}" ] || { echo "ERROR: PATH is not set" >&2; exit 1; }
  for run_name in PATH HOME "$@"; do
    if [ -n "${!run_name+x}" ]; then run_kept+=("$run_name"); fi
  done
  # shellcheck disable=SC2016  # expanded by the new bash, not here
  exec env -i "$BASH" --norc --noprofile -c '. /dev/fd/3; exec 3<&-; exec "$0"' "$run_script" \
    3< <(for run_name in "${run_kept[@]}"; do printf 'export %s=%q\n' "$run_name" "${!run_name}"; done)
}

case "${SCENARIO_ROLE:-}" in
  greycat)
    if [ -z "${BACKUP_INTERVAL_HOURS:-}" ]; then exit 0; fi
    run_with_only ./clevercloud/backup-archive.sh SCENARIO_ROLE INSTANCE_NUMBER BACKUP_INTERVAL_HOURS
    ;;
  backup)
    run_with_only ./clevercloud/backup-send.sh SCENARIO_ROLE SCENARIO_NAME INSTANCE_NUMBER RESTIC_REPOSITORY \
      RESTIC_PASSWORD BACKUP_DESTINATION CELLAR_ADDON_KEY_ID CELLAR_ADDON_KEY_SECRET BACKUP_S3_KEY_ID \
      BACKUP_S3_KEY_SECRET BACKUP_S3_REGION BACKUP_COMPRESSION BACKUP_KEEP_DAILY BACKUP_KEEP_WEEKLY \
      BACKUP_KEEP_MONTHLY BACKUP_CHECK_INTERVAL_HOURS BACKUP_MAX_AGE_HOURS BACKUP_SEND_TIMEOUT_HOURS
    ;;
  oxigraph)
    case "${OXIGRAPH_BACKUP_INTERVAL_HOURS:-}" in "" | 0) exit 0 ;; esac
    # backup.sh empties its environment itself, down to the settings that its backup reads.
    exec ../../examples/sparql/compare-oxigraph/clevercloud/backup.sh
    ;;
  *)
    # Another application of this repository, such as those of extensions/sparql: nothing to do.
    exit 0
    ;;
esac
