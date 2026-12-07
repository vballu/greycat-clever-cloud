#!/usr/bin/env bash
# Backup half of the scheduled backups, run by clevercloud/cron.sh on the backup application. One round:
#   1. the most recent complete archive of store/backups/ (it has its .sha256 file), when no snapshot holds it yet,
#      goes into the restic repository, encrypted, through clevercloud/read-archive.sh, which checks its checksum
#      while restic reads it, compressed as BACKUP_COMPRESSION says (auto, max or off, which restic_ready gives every
#      restic command as RESTIC_COMPRESSION). Older archives are never sent. Snapshot: the date of the archive (its
#      modification time, UTC), host SCENARIO_NAME, tags greycat-backup, archive:<name>, sha256:<checksum>, file
#      greycat.gcbkp. As the most recent snapshot, it is the one that the retention keeps for its day, and it is
#      never sent again. An archive not more recent than the last snapshot is not sent, and one dated more than
#      CLOCK_AHEAD_SECONDS ahead of the clock stops the round. The send is stopped after BACKUP_SEND_TIMEOUT_HOURS;
#   2. retention: restic forget --prune, BACKUP_KEEP_DAILY, BACKUP_KEEP_WEEKLY, BACKUP_KEEP_MONTHLY, the data that
#      the prune repacks compressed the same way;
#   3. every BACKUP_CHECK_INTERVAL_HOURS: restic check of CHECK_SUBSET of the data;
#   4. age: when the last snapshot is older than BACKUP_MAX_AGE_HOURS, or there is none, the round writes
#      "ALERT backup too old", and when it is dated more than CLOCK_AHEAD_SECONDS ahead of the clock, "ALERT backup
#      in the future"; either exits with code 3.
# The fixed bounds and thresholds are named at the top of clevercloud/common.sh.
# The round stops at the first error, with a code other than 0: its lines are in the logs of the application.
set -euo pipefail
cd "$(dirname "$0")/.."
source clevercloud/common.sh

role backup
single_instance
mounted "$PWD/store"
restic_ready
# whole NAME LOWEST: NAME is set, and a whole number of LOWEST (0 or 1) or more. The ranges are declared once, in the
# plan: the script checks only what it needs to run.
whole() {
  local value="${!1:-}"
  [[ "$value" =~ ^(0|[1-9][0-9]*)$ ]] && [ "$value" -ge "$2" ] || die "$1 is \"$value\": a whole number of $2 or more"
}
whole BACKUP_KEEP_DAILY 0
whole BACKUP_KEEP_WEEKLY 0
whole BACKUP_KEEP_MONTHLY 0
whole BACKUP_CHECK_INTERVAL_HOURS 1
whole BACKUP_MAX_AGE_HOURS 1
# The plan alone refuses a retention that keeps nothing (backup.keep_*), which restic forget would refuse too.
send_seconds="$(send_timeout_seconds)"
host="$SCENARIO_NAME"
tag="greycat-backup"
archives="$PWD/store/backups"
state="$PWD/work/state"
mkdir -p "$state"

# sent_snapshots NAME: the number of snapshots of this installation that hold the archive NAME. One --tag with a
# comma: restic requires every tag of that list. Two --tag options would be alternatives (restic 0.20.0), and once
# one snapshot existed, every archive would read as already sent.
sent_snapshots() {
  restic_within "$LISTING_SECONDS" snapshots --json --no-lock --host "$host" --tag "$tag,archive:$1" \
    | python3 -c 'import json, sys; print(len(json.load(sys.stdin) or []))'
}

# latest_snapshot SECONDS_VARIABLE ID_VARIABLE: the date of the most recent snapshot of this installation, in seconds,
# and its short ID, or none and none. The round reads them as latest and latest_id, set through printf -v.
latest="" latest_id=""
latest_snapshot() {
  local line
  line="$(restic_within "$LISTING_SECONDS" snapshots --json --no-lock --host "$host" --tag "$tag" --latest 1 | python3 -c '
import datetime, json, sys
snapshots = json.load(sys.stdin) or []
if snapshots:
    last = max(snapshots, key=lambda s: datetime.datetime.fromisoformat(s["time"]))
    print(int(datetime.datetime.fromisoformat(last["time"]).timestamp()), last.get("short_id", last["id"][:8]))
else:
    print("none none")')"
  printf -v "$1" '%s' "${line% *}"
  printf -v "$2" '%s' "${line#* }"
}

# 1. Send the most recent complete archive. Older ones are not sent: the retention keeps the most recent snapshot of
# each day, and would remove an older one of the same day, which the next round would then send again, without end.
archive=""
if [ -d "$archives" ]; then
  while IFS= read -r candidate; do
    if [ -f "$candidate.sha256" ]; then archive="$candidate"; break; fi
  done < <(find "$archives" -maxdepth 1 -type f -name '*.gcbkp' -exec ls -1t {} +)
fi
if [ -n "$archive" ]; then
  name="$(basename "$archive")"
  [[ "$name" =~ ^[A-Za-z0-9._-]+$ ]] || die "archive name \"$name\": letters, digits, dots, hyphens and underscores only"
  sum="$(head -n 1 "$archive.sha256")"
  [[ "$sum" =~ ^[0-9a-f]{64}$ ]] || die "$archive.sha256 does not hold a SHA-256 checksum"
  # Assigned first: a failure of restic stops the round here, instead of reading as "not sent yet".
  found="$(sent_snapshots "$name")"
  if [ "$found" = 0 ]; then
    seconds="$(archive_seconds "$archive")"
    when="$(utc_date "$seconds")"
    # An archive dated ahead of the clock would give a snapshot from the future: the age alert would stay silent until
    # that date, and the archives after it, older than that snapshot, would never be sent.
    if ahead_of_the_clock "$seconds"; then
      die "$name is dated $when UTC, more than $(( CLOCK_AHEAD_SECONDS / 60 )) minutes ahead of the clock of this application: the clock that wrote it ran fast. Correct the clock of the GreyCat application, then remove $name and $name.sha256 from store/backups/; or wait until that date"
    fi
    latest_snapshot latest latest_id
    if [ "$latest" != none ] && [ "$latest" -ge "$seconds" ]; then
      # Not more recent than the last snapshot: the retention would remove it, and the next round would send it again.
      # This happens when the most recent archive is gone from store/backups, or the clock went back.
      echo "backup: $name, of $when UTC, not sent: it is not more recent than the last snapshot of this installation"
    else
      echo "backup: sending $name, of $when UTC"
      restic_within "$send_seconds" backup --no-scan --quiet --time "$when" --host "$host" --tag "$tag" --tag "archive:$name" \
        --tag "sha256:$sum" --stdin-filename greycat.gcbkp --stdin-from-command -- "$PWD/clevercloud/read-archive.sh" \
        "$archive"
      echo "backup: $name sent"
    fi
  fi
fi

# 2. Retention.
restic_within "$RETENTION_SECONDS" forget --quiet --host "$host" --tag "$tag" --group-by host --keep-daily "$BACKUP_KEEP_DAILY" \
  --keep-weekly "$BACKUP_KEEP_WEEKLY" --keep-monthly "$BACKUP_KEEP_MONTHLY" --prune

# 3. Check, when the last successful one is older than the interval.
if [ -z "$(find "$state" -maxdepth 1 -name last-check -mmin "-$(( BACKUP_CHECK_INTERVAL_HOURS * 60 ))")" ]; then
  echo "backup: checking $CHECK_SUBSET of the repository data"
  restic_within "$CHECK_SECONDS" check --quiet --read-data-subset="$CHECK_SUBSET"
  touch "$state/last-check"
fi

# 4. Age of the last snapshot.
latest_snapshot latest latest_id
if [ "$latest" = none ]; then
  echo "ALERT backup too old: no snapshot yet, limit ${BACKUP_MAX_AGE_HOURS} hours" >&2
  exit 3
fi
if ahead_of_the_clock "$latest"; then
  # A snapshot dated ahead of the clock (the clock has gone back since): until its date, no archive is sent.
  echo "ALERT backup in the future: the last snapshot, $latest_id, is dated $(utc_date "$latest") UTC, ahead of the clock, and no archive older than it is sent. Correct the clock, then remove it: clevercloud/restic.sh forget --prune $latest_id" >&2
  exit 3
fi
age=$(( ($(date +%s) - latest) / 3600 ))
if [ "$age" -lt 0 ]; then age=0; fi
if [ "$age" -ge "$BACKUP_MAX_AGE_HOURS" ]; then
  echo "ALERT backup too old: last snapshot ${age} hours ago, limit ${BACKUP_MAX_AGE_HOURS} hours" >&2
  exit 3
fi
echo "backup: round done, last snapshot ${age} hours ago"
