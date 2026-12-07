#!/usr/bin/env bash
# Shared by the scripts of this folder, sourced from deploy/linux of the deployed repository.
# Every function stops the script at the first error, with a message that says what to do. No secret is printed.

# Fixed values of the scripts, each written here once. The bound of the send of an archive is a setting of the module
# instead (backup.send_timeout_hours, read by send_timeout_seconds below).
# shellcheck disable=SC2034  # each is read by a script that sources this file
{
  PLATFORM_PORT=8080         # the port on which the platform reaches an application: GreyCat, and the health servers
  CLOCK_AHEAD_SECONDS=300    # how far ahead of the clock an archive or a snapshot may be dated
  OPEN_SECONDS=120           # bound of restic cat config and restic init, at the start of the backup application
  LISTING_SECONDS=300        # bound of one listing of the snapshots
  RETENTION_SECONDS=3600     # bound of restic forget --prune
  CHECK_SECONDS=3600         # bound of restic check
  CHECK_SUBSET="5%"          # share of the repository data that restic check reads
}

# die MESSAGE: stops with code 1.
die() {
  echo "ERROR: $*" >&2
  exit 1
}

# role NAME: this application has the role NAME (SCENARIO_ROLE, set by the module).
role() {
  [ "${SCENARIO_ROLE:-}" = "$1" ] || die "SCENARIO_ROLE is \"${SCENARIO_ROLE:-}\", this script runs on the $1 application only"
}

# single_instance: the platform runs one instance of this application. A second one would open the store twice.
single_instance() {
  case "${INSTANCE_NUMBER:-0}" in
    0) ;;
    *) die "INSTANCE_NUMBER is ${INSTANCE_NUMBER}: this application runs on one instance only (min and max instance count 1)" ;;
  esac
}

# mounted DIR: the FS Bucket is mounted on DIR. Without it, GreyCat would write its store on the disk of the instance,
# which a deployment wipes out.
mounted() {
  command -v mountpoint > /dev/null || die "mountpoint is missing: the FS Bucket mount cannot be checked"
  mountpoint -q "$1" || die "$1 is not a mount point: the FS Bucket is not mounted (CC_FS_BUCKET, and the bucket linked to the application)"
}

# check_source NAME REPOSITORY COMMIT: a git address and a full commit hash, set by the module.
check_source() {
  case "$2" in
    https://*|file://*) ;;
    *) die "$1_REPOSITORY is not a git address: https://, or file:// for a local test" ;;
  esac
  case "$2" in
    *[[:space:][:cntrl:]]*) die "$1_REPOSITORY contains a space or a control character" ;;
  esac
  [[ "$3" =~ ^[0-9a-f]{40}$ ]] || die "$1_COMMIT is not a full commit hash"
}

# in_git DIR AUTHENTICATION ARGS...: git in DIR, without the system and user configuration, credential helper, prompt
# or redirects. Read credentials (<account>:<token>) go as an extra header in a configuration file of mode 600, written
# by the shell itself for this one command and removed after it: never on a command line, where any process of the
# instance could read them (ps, /proc/<pid>/cmdline). One git command lasts 600 s at most: a remote that hangs stops
# the build.
in_git() {
  local dir="$1" authentication="$2" config=/dev/null code=0
  shift 2
  if [ -n "$authentication" ]; then
    config="$(umask 077 && mktemp "${TMPDIR:-/tmp}/git-credentials.XXXXXXXX")" || die "no temporary file for the read credentials"
    printf '[http]\n\textraHeader = "Authorization: Basic %s"\n' \
      "$(printf '%s' "$authentication" | base64 | tr -d '\n')" > "$config" || code=$?
  fi
  if [ "$code" = 0 ]; then
    timeout 600 env -u GIT_DIR -u GIT_WORK_TREE GIT_TERMINAL_PROMPT=0 GIT_CONFIG_NOSYSTEM=1 \
      GIT_CONFIG_GLOBAL="$config" git -C "$dir" -c credential.helper= -c http.followRedirects=false "$@" || code=$?
  fi
  [ "$config" = /dev/null ] || rm -f "$config"
  return "$code"
}

# fetch_commit DIR NAME REPOSITORY COMMIT AUTHENTICATION: DIR holds REPOSITORY at COMMIT, and nothing else. The commit
# is fetched alone, every received object is checked (transfer.fsckObjects), and the commit obtained must be COMMIT.
fetch_commit() {
  local dir="$1" name="$2" repository="$3" commit="$4" authentication="$5" got
  check_source "$name" "$repository" "$commit"
  command -v git > /dev/null || die "git is missing"
  rm -rf "$dir"
  git init -q "$dir"
  if ! in_git "$dir" "$authentication" -c transfer.fsckObjects=true fetch -q --no-tags --depth 1 "$repository" "$commit"; then
    die "the commit $commit cannot be fetched from $repository (address, read credentials ${name}_AUTHENTICATION, or a commit missing from the repository)"
  fi
  got="$(in_git "$dir" "" rev-parse FETCH_HEAD)"
  [ "$got" = "$commit" ] || die "$repository gave the commit $got instead of $commit: nothing is built"
  in_git "$dir" "" -c advice.detachedHead=false checkout -q --detach FETCH_HEAD
}

# at_commit DIR NAME COMMIT: DIR is still at COMMIT (the build and the start are two moments).
at_commit() {
  [ -d "$1/.git" ] || die "$1/ is missing: the build did not fetch it"
  local head
  head="$(git -C "$1" rev-parse HEAD 2>/dev/null || true)"
  [ "$head" = "$3" ] || die "$1/ is at ${head:-nothing}, not at ${2}_COMMIT $3: redeploy the application"
}

# restic_ready: bin/restic, its repository (S3 over HTTPS only) and password, its compression (BACKUP_COMPRESSION, given
# to restic as RESTIC_COMPRESSION, the default of --compression for every command, those of the operator included),
# and the S3 keys of its destination (BACKUP_DESTINATION), given to restic under its own names:
#   cellar  the keys of the Cellar add-on linked to the application, CELLAR_ADDON_KEY_ID and CELLAR_ADDON_KEY_SECRET;
#   s3      the keys of an S3 bucket of the installation, BACKUP_S3_KEY_ID and BACKUP_S3_KEY_SECRET, and its region,
#           BACKUP_S3_REGION, when the S3 service asks for one.
restic_ready() {
  [ -x bin/restic ] || die "bin/restic is missing: the build did not install restic"
  : "${RESTIC_REPOSITORY:?RESTIC_REPOSITORY is not set}"
  [[ "$RESTIC_REPOSITORY" == s3:https://* ]] || die "RESTIC_REPOSITORY is not an s3:https:// address: the S3 keys never travel over plain HTTP"
  : "${RESTIC_PASSWORD:?RESTIC_PASSWORD is not set}"
  # Its values are declared once, in the plan (backup.compression): here, only a value that is set.
  [ -n "${BACKUP_COMPRESSION:-}" ] || die "BACKUP_COMPRESSION is not set: backup.compression of the module"
  export RESTIC_COMPRESSION="$BACKUP_COMPRESSION"
  case "${BACKUP_DESTINATION:-}" in
    cellar)
      : "${CELLAR_ADDON_KEY_ID:?CELLAR_ADDON_KEY_ID is not set: the Cellar add-on is not linked}"
      : "${CELLAR_ADDON_KEY_SECRET:?CELLAR_ADDON_KEY_SECRET is not set: the Cellar add-on is not linked}"
      export AWS_ACCESS_KEY_ID="$CELLAR_ADDON_KEY_ID" AWS_SECRET_ACCESS_KEY="$CELLAR_ADDON_KEY_SECRET"
      ;;
    s3)
      : "${BACKUP_S3_KEY_ID:?BACKUP_S3_KEY_ID is not set: backup_repository_key_id of the module}"
      : "${BACKUP_S3_KEY_SECRET:?BACKUP_S3_KEY_SECRET is not set: backup_repository_key_secret of the module}"
      export AWS_ACCESS_KEY_ID="$BACKUP_S3_KEY_ID" AWS_SECRET_ACCESS_KEY="$BACKUP_S3_KEY_SECRET"
      if [ -n "${BACKUP_S3_REGION:-}" ]; then export AWS_DEFAULT_REGION="$BACKUP_S3_REGION"; fi
      ;;
    *) die "BACKUP_DESTINATION is \"${BACKUP_DESTINATION:-}\": cellar or s3" ;;
  esac
  # restic reads --time in local time: everything here is UTC.
  export TZ=UTC
  # Its form is declared once, in the plan (name): here, only a value that is set.
  [ -n "${SCENARIO_NAME:-}" ] || die "SCENARIO_NAME is not set: the name of the installation, set by the module"
}

# restic_within SECONDS ARGS...: bin/restic ARGS, stopped after SECONDS. restic retries some errors without end (a
# missing bucket, an S3 service out of reach): the deadline turns them into a named failure.
restic_within() {
  local seconds="$1" code=0
  shift
  timeout "$seconds" bin/restic "$@" || code=$?
  if [ "$code" = 124 ]; then die "restic $1 did not finish in $seconds s: read the lines above (bucket, S3 keys)"; fi
  return "$code"
}

# archive_seconds FILE: the modification time of FILE, in seconds, by stat -c %Y (GNU) or stat -f %m (BSD). When
# neither form works, the script stops, with the command that failed.
archive_seconds() {
  local seconds
  seconds="$(stat -c %Y -- "$1" 2>/dev/null || stat -f %m -- "$1" 2>/dev/null)" || seconds=""
  [[ "$seconds" =~ ^[0-9]+$ ]] || die "the date of $1 cannot be read: neither stat -c %Y (GNU) nor stat -f %m (BSD) gives it"
  printf '%s\n' "$seconds"
}

# utc_date SECONDS: that moment in UTC, in the form of restic backup --time, by date -d @seconds (GNU) or
# date -r seconds (BSD). When neither form works, the script stops.
utc_date() {
  local when
  when="$(date -u -d "@$1" '+%Y-%m-%d %H:%M:%S' 2>/dev/null || date -u -r "$1" '+%Y-%m-%d %H:%M:%S' 2>/dev/null)" || when=""
  [[ "$when" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}\ [0-9]{2}:[0-9]{2}:[0-9]{2}$ ]] \
    || die "the date of an archive cannot be written: neither date -d @seconds (GNU) nor date -r seconds (BSD) writes it"
  printf '%s\n' "$when"
}

# ahead_of_the_clock SECONDS: true when SECONDS is more than CLOCK_AHEAD_SECONDS after the clock of this instance. An
# archive so dated comes from a clock that ran fast when it was written.
ahead_of_the_clock() {
  [ "$1" -gt $(( $(date +%s) + CLOCK_AHEAD_SECONDS )) ]
}

# send_timeout_seconds: BACKUP_SEND_TIMEOUT_HOURS, set by the module from backup.send_timeout_hours, in seconds. It
# bounds the send of an archive and one command of clevercloud/restic.sh. An absent value, or one that is not a whole
# number above 0, stops the script: there is no default here. Its range is declared once, in the plan.
send_timeout_seconds() {
  local hours="${BACKUP_SEND_TIMEOUT_HOURS:-}"
  [[ "$hours" =~ ^[1-9][0-9]*$ ]] \
    || die "BACKUP_SEND_TIMEOUT_HOURS is \"$hours\": a whole number of hours above 0 (backup.send_timeout_hours of the module)"
  printf '%s\n' $(( hours * 3600 ))
}

# health_server DIR: answers the health check of the platform on PLATFORM_PORT with an empty folder of its own, in the
# background. Its process number is in health_pid. It listens on every address, where the platform reaches it; the
# tests alone set SCENARIO_TEST_HEALTH_PORT and SCENARIO_TEST_HEALTH_BIND (127.0.0.1), so that it never listens on
# their network.
health_server() {
  rm -rf "$1"
  mkdir -p "$1"
  python3 -m http.server "${SCENARIO_TEST_HEALTH_PORT:-$PLATFORM_PORT}" --bind "${SCENARIO_TEST_HEALTH_BIND:-0.0.0.0}" \
    --directory "$1" > /dev/null 2>&1 &
  # shellcheck disable=SC2034  # read by the scripts that source this file
  health_pid=$!
}
