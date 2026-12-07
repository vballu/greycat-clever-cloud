#!/usr/bin/env bash
# GreyCat half of the scheduled backups, run by clevercloud/cron.sh on the GreyCat application.
# When the last complete archive is older than BACKUP_INTERVAL_HOURS (or there is none), it asks the running GreyCat
# for a full archive (runtime::Runtime::backup_full, with the root token of the store, on 127.0.0.1), then writes its
# SHA-256 checksum next to it, as <archive>.sha256. The checksum file marks the archive as complete: the backup
# application never sends an archive without it. GreyCat keeps GC_BACKUPS_MAX archives (3 by default) and removes
# the oldest; their checksum files go with them here.
set -euo pipefail
cd "$(dirname "$0")/.."
source clevercloud/common.sh

role greycat
single_instance
mounted "$PWD/store"
interval="${BACKUP_INTERVAL_HOURS:-}"
# Its range is declared once, in the plan: here, only a whole number of hours above 0.
[[ "$interval" =~ ^[1-9][0-9]*$ ]] || die "BACKUP_INTERVAL_HOURS is \"$interval\": a whole number of hours above 0"
server="$PWD/server"
[ -x "$server/bin/greycat" ] || die "$server/bin/greycat is missing: the build did not install GreyCat"
# The launcher puts its archives in GC_STORE_DIR/backups (store/, set by clevercloud/greycat.sh), and has no setting
# to move them: both halves of the backups look in the same place.
archives="$PWD/store/backups"
if [ ! -d "$archives" ]; then
  # Before store/initialised, backups turned on before the first start of GreyCat: nothing to archive yet, and nothing
  # wrong. The launcher makes backups/ at every start, before it serves and before the first start writes
  # store/initialised: once that file is there, a missing backups/ is a fault. A restore writes store/initialised
  # too, and backups/ comes back at the next start, which the restore steps ask for at once.
  [ ! -e "$PWD/store/initialised" ] \
    || die "$archives is missing, although GreyCat has started on this store (store/initialised): no archive can be made"
  echo "backup: $archives does not exist yet: GreyCat has not started on this store, no archive this round"
  exit 0
fi

# Checksum files whose archive GreyCat has removed.
for sum in "$archives"/*.gcbkp.sha256; do
  if [ -f "$sum" ] && [ ! -f "${sum%.sha256}" ]; then rm -f "$sum"; fi
done

# The most recent complete archive: younger than the interval, nothing to do, and the round says so. Dated ahead of
# the clock, it would read as young until that date, and no archive would be made: the round stops, and says what to do.
while IFS= read -r archive; do
  if [ -f "$archive.sha256" ]; then
    seconds="$(archive_seconds "$archive")"
    name="$(basename "$archive")"
    if ahead_of_the_clock "$seconds"; then
      die "backup: $name is dated $(utc_date "$seconds") UTC, more than $(( CLOCK_AHEAD_SECONDS / 60 )) minutes ahead of the clock: no archive would be made until that date. Correct the clock, then remove $name and $name.sha256 from store/backups/"
    fi
    if [ $(( $(date +%s) - seconds )) -lt $(( interval * 3600 )) ]; then
      echo "backup: the last complete archive, $name, of $(utc_date "$seconds") UTC, is younger than $interval hours: no archive this round"
      exit 0
    fi
    break
  fi
done < <(find "$archives" -maxdepth 1 -type f -name '*.gcbkp' -exec ls -1t {} +)

# The archives before the call: the new one is the archive that was not there. A comparison of dates would depend on
# the precision of the dates of the FS Bucket, and an archive written within the second of the call would be missed.
before="$(find "$archives" -maxdepth 1 -type f -name '*.gcbkp' | sort)"
echo "backup: full archive requested"
# No proxy for a call that carries the root token, even to 127.0.0.1. The call lasts one interval at most: a GreyCat
# that never answers would otherwise hold the lock of the scheduled job, and no later round would run.
deadline=$(( interval * 3600 ))
code=0
(cd "$server" && timeout "$deadline" env -u http_proxy -u HTTP_PROXY -u https_proxy -u HTTPS_PROXY -u all_proxy -u ALL_PROXY \
   bin/greycat call --url="http://127.0.0.1:$PLATFORM_PORT" runtime::Runtime::backup_full > /dev/null) || code=$?
if [ "$code" = 124 ]; then
  die "backup: runtime::Runtime::backup_full did not finish in $deadline s (BACKUP_INTERVAL_HOURS): read the log of GreyCat"
fi
[ "$code" = 0 ] || die "backup: runtime::Runtime::backup_full failed: read the lines above, and the log of GreyCat"
new=()
while IFS= read -r archive; do
  if [ -n "$archive" ]; then new+=("$archive"); fi
done < <(comm -13 <(printf '%s\n' "$before") <(find "$archives" -maxdepth 1 -type f -name '*.gcbkp' | sort))
[ ${#new[@]} -eq 1 ] || die "backup: backup_full ended, but $archives holds ${#new[@]} new .gcbkp archives instead of one"
sum="$(sha256sum "${new[0]}" | cut -d ' ' -f 1)"
printf '%s\n' "$sum" > "${new[0]}.sha256.part"
mv "${new[0]}.sha256.part" "${new[0]}.sha256"
echo "backup: $(basename "${new[0]}"), $(wc -c < "${new[0]}" | tr -d ' ') bytes, sha256 $sum"
