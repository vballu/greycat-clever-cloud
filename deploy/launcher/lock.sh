#!/usr/bin/env bash
# Storage lock: only one GreyCat instance at a time on a given storage.
#
# Two GreyCat instances on the same FS Bucket, even for a few dozen seconds during a redeployment, leave the graph
# unreadable. The platform does not prevent this on its own, and the FS Bucket (NFS) offers
# no reliable file lock. This script therefore keeps a lease in a folder beside the database, `instance.lock/`.
#
#   lock.sh acquire <lock folder> <expiry in seconds>
#       Acquires the lock (code 0). Refused (code 3) while the instance in place has sent a heartbeat within the expiry,
#       whatever its name: two instances can share a name. The expiry that applies is the longer of two: the one
#       requested here, and the one written by the instance in place. Code 5 if the volume's clock cannot be read:
#       nothing then shows whether the lease in place is stale. Code 6 if the lock folder is a file or a link, not a
#       plain folder: the message names it, and someone must remove it.
#       Code 7 if the volume refuses to create the lock folder, its clock probe (below), or an entry for another reason
#       than an existing one (read-only, full, not allowed), or to list the lock folder or its parent. Code 8 if the
#       last entry is dated after the volume's time (its clock went back): the lease counts as recent until then. Codes
#       6 and 7 do not pass with time; code 8 passes once the volume's time reaches the date the message gives, which
#       may be far off. The start script stops at once on all three.
#   lock.sh keep <lock folder> <interval in seconds> <expiry in seconds>
#                [<launcher process ID> <protected processes file> [<renewal file>]]
#       Sends a heartbeat at every interval until stopped (USR1). Stops (code 4) when the lease has passed to another
#       instance, and kills (KILL) what the protected processes file names. With a launcher, it carries on after the
#       launcher's death while one of those processes is alive, then releases the lock and stops. The expiry is 6 s at
#       least, and 2 x (interval + 2 s) at least (code 2 otherwise): see the keeper, below. The renewal file holds the
#       date of the last heartbeat of this launch that succeeded, shared with the start script. Code 9 if the clock
#       (`clock`, alive.sh) cannot be read.
#   lock.sh verify <lock folder>, lock.sh heartbeat <lock folder>
#       One heartbeat: code 0 if the lock is still this launch's, 4 if it has passed to another instance (`verify` also
#       answers 4 once this launch has released it; `heartbeat` answers 10, nothing renewed), 1 if the volume does not
#       answer. A check that only reads cannot be trusted on a network volume: only a refusal of the server can.
#   lock.sh release <lock folder>
#       Releases the lock, if it is still this launch's. Never removes anything. Code 0 in every case.
#   The expiry and the interval have no default here: the start script is the one place that declares them
#   (GC_LOCK_EXPIRY_SECONDS and GC_LOCK_HEARTBEAT_SECONDS), and a missing one is refused (code 2).
#
# The lease is a series of entries `instance.lock/<n>`, `n` a decimal number with no leading zero. Each entry is a
# symbolic link created once, never rewritten: its target holds `v1;<held|free>;<expiry>;<mark>;<name>`, and its date
# is the file server's, at its creation. The link never leads anywhere and is never followed.
# Every decision rests on what the server decides, never on what this machine's NFS client keeps in its cache (on an
# FS Bucket, a name seen missing stays missing for about 28 s):
# - `ln -sn` of the next number: the server creates the link, or refuses it because the name exists. Two machines
#   creating the same name at the same moment: the server accepts one;
# - `readlink` of an entry just listed, or just refused: the content of an entry never changes, as its name serves
#   once, so a cached read of it is exact. A name that was neither listed nor refused just before is never read;
# - `ls` of the folder: it reads the server, and sees a creation or a removal within 25 ms. It only chooses the number
#   to try: a stale listing leads to a refusal, never to a lock taken wrongly;
# - the date of an entry (`stat` without following the link), set by the server at its creation and never changed.
# The lease is acquired by creating the entry after the last one. A heartbeat creates the next entry with this launch's
# mark (LOCK_MARK): an entry refused because another process of the same launch created it first is passed over; an
# entry of another mark means the lock is lost. A release creates a `free` entry.
#
# The instance is named by LOCK_INSTANCE, otherwise by INSTANCE_ID (set by the platform), otherwise by the host name.
# LOCK_MARK, drawn by the start script at each launch, is required: 32 lowercase hexadecimal digits (128 random bits).
# An entry with this launch's mark is this launch's: two launches with the same mark would take each other's entries
# for their own.
#
# What holds the guarantee together, each rule with its reason:
# - an acquisition lists the folder again after its creation: if a higher number exists, its own number had been
#   removed by the clean-up and is created again (an acquisition paused between its listing and its creation for longer
#   than the clean-up's 300 s), and it refuses (code 3);
# - an acquisition reads its own entry back: a folder in the place of the number makes `ln -sn` create the link inside
#   it and succeed, and a volume could store another target;
# - a heartbeat whose entry is dated the expiry or more after the entry before it is a loss (code 4): another
#   instance could take the lock only once that entry was stale, and an instance frozen that long may have created a
#   number that the clean-up had removed;
# - the clean-up, by the process that has just sent a heartbeat: an entry goes only if it is not among the last 1000,
#   is not entry 1, and the entry after it is more than 300 s older than the newest, on the server's dates; in
#   increasing order, stopping at the first failure. A machine paused for longer than that between its listing and its
#   creation, or a volume's clock that jumps, can therefore never empty the window that a listing relies on. Entry 1
#   stays: an empty listing leads to the creation of entry 1, which the server then refuses;
# - an entry `free` of this launch ends a heartbeat: a late heartbeat of the same launch never takes back the lock it
#   has released;
# - the time is the volume's, never the machine's: the date of a file created just now in the lock folder (the clock
#   probe), compared with the date of an entry. A time in the future counts as recent;
# - the keeper sends each heartbeat in the background: on a `hard` mount whose server does not answer, the call blocks,
#   and the keeper must still stop GreyCat (TERM) once half the expiry has passed without a heartbeat;
# - on a lost lock, the keeper kills (KILL) the processes of the protected processes file, each only if its start time
#   is still the one written beside it: a process ID reused by another process while the keeper was frozen is spared.
# Limits:
# - a machine frozen as a whole for longer than the expiry (suspended, volume frozen): another instance takes the lock,
#   and the old GreyCat writes until the machine resumes, then until the loss is seen (a second);
# - a lock folder emptied by hand while an instance holds it: the holder creates entry 1 again and keeps the lock.
set -euo pipefail
# the "is this process alive" and "when did it start" functions, shared with run.sh. A launcher that stops just after
# starting the keeper signals it while `dirname` writes its answer: `dirname: stdout: Broken pipe` would then end up in
# the log of a refusal it has nothing to do with.
source "$(dirname "$0" 2>/dev/null)/alive.sh"

# The name goes into the target of a link, after the last `;`: line breaks are replaced, and it is cut to 200 bytes.
me="${LOCK_INSTANCE:-${INSTANCE_ID:-$(hostname)}}"
me="${me//[$'\n\r']/_}"
me="${me:0:200}"
action="${1:-}"
folder="${2:-}"
if [ -z "$action" ] || [ -z "$folder" ]; then
  echo "usage: lock.sh acquire <lock folder> <expiry> | keep <lock folder> <interval> <expiry> [<launcher> <protected> [<renewal file>]] | heartbeat|verify|release <lock folder>" >&2
  exit 2
fi
# the constants of the clean-up: entries kept behind the newest, the age of the entry after a removed one, and the most
# entries removed by one heartbeat
KEPT=1000
OLD=300
CLEAN=100
# the longest walk of a heartbeat over the entries of its own launch
WALK=200
setting() {
  if ! whole "$2" "$3" "$4"; then
    echo "lock: $1 must be a whole number of seconds between $3 and $4, got '$2': refused" >&2
    exit 2
  fi
}
mark="${LOCK_MARK:-}"
if [ "${#mark}" != 32 ] || [ -n "${mark//[0-9a-f]/}" ]; then
  echo "lock: LOCK_MARK must be 32 lowercase hexadecimal digits, drawn at random for each launch (the start script draws it): refused" >&2
  exit 2
fi
# The messages must never stop the script: if nobody reads its output any more, the write fails.
say() { echo "$@" >&2 2>/dev/null || true; }
# `ls` writes the names as they are: a quoting style set in the environment (GNU ls quotes even into a pipe) would
# hide every entry, and the lock would choose its numbers on an empty folder.
export QUOTING_STYLE=literal

# A file's last modification time, in seconds, without following a link: GNU (Linux), then BSD (macOS). Only a whole
# number is an answer. On Linux, `stat -f` reads the file system's status: when `stat -c` has failed, it exits with an
# error but has still printed several lines about the file system, which must never be taken for a time.
modified() {
  local at
  at="$(stat -c %Y "$1" 2>/dev/null)" || at="$(stat -f %m "$1" 2>/dev/null)" || at=""
  case "$at" in
    ''|*[!0-9]*) return 1 ;;
  esac
  echo "$at"
}
# The volume's time: the date the file server gives a file created just now in the lock folder, under a name nobody
# else can have. Nothing if it cannot be read: the machine's clock never stands in for it.
# Code 2 and the volume's words if the probe cannot be created: the volume refuses to write in the lock folder.
volume_now() {
  local probe at=""
  if ! probe="$(LC_ALL=C mktemp "$folder/clock.XXXXXXXX" 2>&1)"; then
    echo "$probe"
    return 2
  fi
  at="$(modified "$probe" || true)"
  rm -f "$probe" 2>/dev/null || true
  [ -n "$at" ] && echo "$at"
}
# `listed`: the numbers of the entries, in increasing order, from a listing of the lock folder (`ls` reads the
# server). `top`: the highest, 0 without any. Fails if the folder cannot be listed, or if the listing cannot be sorted:
# that is never "no entry", which would lead a holder to entry 1 and to a loss that did not happen.
listed=""
top=0
list() {
  local names name numbers=""
  names="$(ls -A "$folder" 2>/dev/null)" || return 1
  while IFS= read -r name; do
    if [[ "$name" =~ ^[1-9][0-9]{0,11}$ ]]; then numbers="$numbers$name"$'\n'; fi
  done <<< "$names"
  listed=""
  if [ -n "$numbers" ]; then listed="$(printf '%s' "$numbers" | sort -n)" || return 1; fi
  top=0
  for name in $listed; do top="$name"; done
}
# `read_entry N`: the content of entry N, into `e_state`, `e_life`, `e_mark` and `e_name`. Fails if it cannot be read
# or is not an entry of this format. Only an entry just listed or just refused is read.
e_state="" e_life="" e_mark="" e_name=""
read_entry() {
  local target rest
  target="$(readlink "$folder/$1" 2>/dev/null)" || return 1
  case "$target" in
    v1\;held\;*|v1\;free\;*) ;;
    *) return 1 ;;
  esac
  rest="${target#v1;}"
  e_state="${rest%%;*}"; rest="${rest#*;}"
  e_life="${rest%%;*}"; rest="${rest#*;}"
  e_mark="${rest%%;*}"
  e_name="${rest#*;}"
  whole "$e_life" 1 86400 && [ "${#e_mark}" = 32 ] && [ -z "${e_mark//[0-9a-f]/}" ] && [ "$e_name" != "$rest" ]
}
# `entry STATE EXPIRY`: the target of an entry of this launch
entry() { printf 'v1;%s;%s;%s;%s' "$1" "$2" "$mark" "$me"; }
# `create N TARGET`: entry N, created by the server or refused. `-n`: a link to a folder in the place of N is not
# followed (a real folder still is: the entry is read back).
create() { ln -sn "$2" "$folder/$1" 2>/dev/null; }

# The clean-up after a heartbeat that created entry `$1`, dated `$2`, from the listing it started from. An entry goes
# only if it is not entry 1, not among the last KEPT, and if the next entry of the listing is more than OLD seconds
# older than the newest. The next entry of the listing, not the next number: a number removed, then created again (by a
# taker paused past the clean-up, or a frozen holder), has a gap after it, and would otherwise stop every clean-up for
# good. At most CLEAN entries go per heartbeat: after a long pause, the catch-up spreads over several heartbeats rather
# than outlasting the keeper's patience. In increasing order: the first entry that stays ends the clean-up. An entry
# that another process of this launch has just removed (the keeper and the watcher clean alike) is passed over.
clean_up() {
  local newest="$1" at="$2" k prev="" since removed=0
  for k in $listed; do
    if [ -n "$prev" ] && [ "$prev" != 1 ]; then
      [ "$prev" -le $(( newest - KEPT )) ] || return 0
      since="$(modified "$folder/$k")" || return 0
      [ $(( at - since )) -gt "$OLD" ] || return 0
      if ! rm "$folder/$prev" 2>/dev/null && [ -L "$folder/$prev" ]; then
        say "lock: entry $prev of $folder could not be removed: the clean-up stops there, and starts again at the next heartbeat"
        return 0
      fi
      removed=$(( removed + 1 ))
      [ "$removed" -lt "$CLEAN" ] || return 0
    fi
    prev="$k"
  done
}

# One heartbeat, with the expiry `$1` (empty: the expiry of this launch's last entry). Code 0: the lock is still this
# launch's; 4: it has passed to another instance (the reason on the error output); 1: the volume does not answer;
# 10: this launch has released it.
beat() {
  local life="${1:-}" k before since at tries=0
  list || { say "lock: $folder cannot be listed"; return 1; }
  k="$top"
  before=""
  if [ "$k" -gt 0 ]; then
    read_entry "$k" || { say "lock: entry $k of $folder cannot be read"; return 1; }
    if [ "$e_mark" != "$mark" ]; then
      say "lock lost: the storage has passed to instance $e_name, this instance must stop"
      return 4
    fi
    [ "$e_state" = held ] || return 10
    life="${life:-$e_life}"
    before="$(modified "$folder/$k")" || return 1
  fi
  [ -n "$life" ] || { say "lock: $folder holds no entry of this launch to take the expiry from"; return 1; }
  # the next number, created by the server or refused; a refusal is followed by a read of that entry, never before
  while ! create $(( k + 1 )) "$(entry held "$life")"; do
    k=$(( k + 1 ))
    read_entry "$k" || { say "lock: entry $k of $folder cannot be read"; return 1; }
    if [ "$e_mark" != "$mark" ]; then
      say "lock lost: the storage has passed to instance $e_name, this instance must stop"
      return 4
    fi
    [ "$e_state" = held ] || return 10
    before="$(modified "$folder/$k")" || return 1
    tries=$(( tries + 1 ))
    if [ "$tries" -ge "$WALK" ]; then say "lock: $WALK entries passed over in $folder"; return 1; fi
  done
  k=$(( k + 1 ))
  [ "$(readlink "$folder/$k" 2>/dev/null || true)" = "$(entry held "$life")" ] \
    || { say "lock: entry $k of $folder does not hold what was written"; return 1; }
  at="$(modified "$folder/$k")" || return 1
  if [ -n "$before" ] && [ $(( at - before )) -ge "$life" ]; then
    say "lock lost: no heartbeat for more than $life s (frozen process?), this instance must stop"
    return 4
  fi
  clean_up "$k" "$at"
  return 0
}

# Releases the lock if it is still this launch's: a `free` entry, created after the last one. Never removes anything.
release_lease() {
  local k
  list || { say "lock: $folder cannot be listed: not released, the lease expires on its own"; return 0; }
  k="$top"
  if [ "$k" = 0 ]; then return 0; fi
  read_entry "$k" || { say "lock: entry $k of $folder cannot be read: not released"; return 0; }
  [ "$e_mark" = "$mark" ] && [ "$e_state" = held ] || return 0
  while ! create $(( k + 1 )) "$(entry free "$e_life")"; do
    k=$(( k + 1 ))
    read_entry "$k" || { say "lock: entry $k of $folder cannot be read: not released"; return 0; }
    [ "$e_mark" = "$mark" ] && [ "$e_state" = held ] || return 0
  done
}

case "$action" in
  acquire)
    life="${3:-}"
    setting "the lock expiry" "$life" 1 86400
    parent="$(dirname "$folder")"
    base="$(basename "$folder")"
    # A volume that refuses to create or to list the lock folder (read-only, full, not allowed) is not another
    # instance: code 7, at once, with the volume's own words. Trying again would only end in "another instance holds
    # this storage". The volume's words are read in English (`LC_ALL=C`), as for `ln` below.
    if ! made="$(LC_ALL=C mkdir -p "$parent" 2>&1)"; then
      say "the folder of $folder cannot be created ($made): the volume refuses to write there, start refused"
      exit 7
    fi
    if ! beside="$(ls -A "$parent" 2>/dev/null)"; then
      say "the folder of $folder cannot be listed: the volume refuses to read it, start refused"
      exit 7
    fi
    # The lock folder is a plain folder: entries created through a link would lie wherever it leads, out of the
    # storage. A listing reads the server; a folder listed is then known to the client, and `[ -d ]` reads its type.
    if printf '%s\n' "$beside" | grep -Fxq -- "$base"; then
      if [ -L "$folder" ] || [ ! -d "$folder" ]; then
        say "$folder is a file or a link, not a plain folder: remove it, then start again; start refused"
        exit 6
      fi
    elif ! made="$(LC_ALL=C mkdir "$folder" 2>&1)" && { [ -L "$folder" ] || [ ! -d "$folder" ]; }; then
      say "$folder cannot be created as a folder ($made): the volume refuses to write there, start refused"
      exit 7
    fi
    if ! list; then
      say "$folder cannot be listed: the volume refuses to read it, start refused"
      exit 7
    fi
    k="$top"
    if [ "$k" -gt 0 ]; then
      if ! read_entry "$k"; then
        say "entry $k of $folder cannot be read: nothing shows that the storage is free, start refused"
        exit 3
      fi
      if [ "$e_state" = held ]; then
        # The age on the volume's clock only; the longer expiry counts. An entry dated after the volume's time (its
        # clock went back) is recent: taking it could give the storage two writers, refusing only closes it until then.
        code=0
        now="$(volume_now)" || code=$?
        if [ "$code" = 2 ]; then
          say "a file cannot be created in $folder to read the volume's clock ($now): the volume refuses to write in the lock folder, start refused"
          exit 7
        fi
        if [ "$code" != 0 ]; then
          say "the volume's clock cannot be read: nothing shows that the lease in place is stale, start refused"
          exit 5
        fi
        if ! since="$(modified "$folder/$k")"; then
          say "the date of entry $k of $folder cannot be read: start refused"
          exit 3
        fi
        wait_for="$life"
        if [ "$e_life" -gt "$wait_for" ]; then wait_for="$e_life"; fi
        age=$(( now - since ))
        if [ "$age" -lt 0 ]; then
          say "entry $k of $folder is dated $since, after the volume's time $now (its clock went back?): its lease counts as recent until $(( since + wait_for )), start refused"
          exit 8
        fi
        if [ "$age" -lt "$wait_for" ]; then
          say "storage already opened by instance $e_name, seen $age s ago: start refused"
          exit 3
        fi
        taken="lease of a stopped instance ($e_name) taken over"
      else
        taken="lease released by instance $e_name taken over"
      fi
    fi
    mine="$(entry held "$life")"
    k=$(( k + 1 ))
    # Refused because the entry exists: another acquisition created this number first, unless the request was answered
    # "exists" after it was carried out (a request sent again by NFS), in which case the entry holds this launch's mark.
    # Refused for any other reason: the volume does not let anyone write here, and waiting changes nothing.
    if ! refusal="$(LC_ALL=C ln -sn "$mine" "$folder/$k" 2>&1)"; then
      case "$refusal" in
        *"File exists"*) ;;
        *) say "entry $k of $folder cannot be created ($refusal): the volume refuses to write in the lock folder, start refused"
           exit 7 ;;
      esac
      if [ "$(readlink "$folder/$k" 2>/dev/null || true)" != "$mine" ]; then
        say "another instance acquired this storage at the same moment: start refused"
        exit 3
      fi
    fi
    if [ "$(readlink "$folder/$k" 2>/dev/null || true)" != "$mine" ]; then
      say "entry $k of $folder does not hold what was written: start refused"
      exit 3
    fi
    # A listing that fails here says nothing of who holds the lock: this launch's own entry is removed, so that the
    # storage does not stay closed until it expires. A listing that shows the lease further on leaves it alone.
    if ! list; then
      rm -f "$folder/$k" 2>/dev/null || true
      say "$folder cannot be listed after creating entry $k: the entry is removed, start refused"
      exit 3
    fi
    if [ "$top" != "$k" ]; then
      say "acquiring the storage took too long: the lease has gone further than entry $k, start refused"
      exit 3
    fi
    if [ -n "${taken:-}" ]; then echo "$taken"; fi
    # clock probes left by an instance killed between creating and removing one: this acquisition holds the lock
    for name in "$folder"/clock.*; do
      [ -e "$name" ] || continue
      rm -f "$name" 2>/dev/null || true
    done
    ;;
  heartbeat|verify)
    code=0
    beat "" || code=$?
    # this launch's own release: a heartbeat answers 10 (nothing created, nothing renewed), a check 4 (not held)
    if [ "$code" = 10 ]; then
      if [ "$action" = verify ]; then say "lock: this launch has released the lock"; code=4; fi
    fi
    exit "$code"
    ;;
  release)
    release_lease
    ;;
  keep)
    every="${3:-}"
    setting "the heartbeat interval" "$every" 1 86400
    life="${4:-}"
    setting "the lock expiry" "$life" 6 86400
    # TERM at half the expiry without a heartbeat that succeeded: half the expiry must cover the interval and about a
    # second more for the heartbeat to come back, or a lone keeper would give up while its heartbeats succeed
    if [ "$life" -lt $(( 2 * (every + 2) )) ]; then
      echo "lock: the lock expiry ($life s) must be at least 2 x (the heartbeat interval + 2 s) = $(( 2 * (every + 2) )) s: refused" >&2
      exit 2
    fi
    launcher="${5:-}"
    protected="${6:-}"
    renewed="${7:-}"
    if [ -n "$launcher" ]; then setting "the launcher process ID" "$launcher" 1 999999999; fi
    # Stop signals go to the whole process group: TERM from the platform, HUP from a closed terminal, INT, QUIT,
    # PIPE. The keeper must die of none of them: GreyCat can take a long time to drain, and the lease must stay fresh
    # until the end. Only the start script stops it, with USR1, once GreyCat has stopped. A stop order that comes while
    # the keeper kills what writes (`stopping`) is kept for after (`stop_asked`): the KILL goes out whole, and the
    # order is not lost.
    trap '' TERM INT HUP QUIT PIPE
    stopping=0
    stop_asked=0
    pending=""
    # `drop_beat`: the heartbeat under way, if any, is given up. Left running, it could create an entry after the keeper
    # has stopped. Once the lock is released, the `free` entry ends such a heartbeat (`beat`); without a release (one
    # the volume refused, a keeper killed outright), that entry would close the storage until it expires.
    drop_beat() { if [ -n "$pending" ]; then kill -KILL "$pending" 2>/dev/null || true; pending=""; fi; }
    trap 'if [ "$stopping" = 0 ]; then drop_beat; exit 0; fi; stop_asked=1' USR1
    # In the keeper, a message never holds back what follows (`note`, alive.sh): written by a process of its own, it may
    # block on an output nobody reads (a full pipe) without blocking the keeper, whose next signal (the KILL at the
    # expiry less 3 s) must still go out. The heartbeat under way (`in_beat`) writes its own messages to a file beside
    # the protected processes file (`said`, in the server folder: the launcher removes it), which the keeper relays
    # once that heartbeat has ended (`relay`): written to the output, a message could block the heartbeat, and with it
    # the answer the keeper waits for. A keeper without that file (no launcher) lets its heartbeats write directly.
    say() {
      if [ "${in_beat:-0}" = 1 ]; then echo "$@" >&2 2>/dev/null || true; return 0; fi
      note "$@"
    }
    said=""
    if [ -n "$protected" ] && { : > "$protected.said"; } 2>/dev/null; then said="$protected.said"; fi
    # `relay [MESSAGE]`: the messages of the heartbeat that has ended, then the keeper's own, in one message: two in a
    # row could lose the second (`note`)
    relay() {
      local text=""
      if [ -n "$said" ] && [ -s "$said" ]; then
        text="$(cat "$said" 2>/dev/null)"
        : > "$said" 2>/dev/null || true
      fi
      if [ -n "${1:-}" ]; then text="${text:+$text$'\n'}$1"; fi
      if [ -n "$text" ]; then say "$text"; fi
    }
    # What writes to the storage, from the launcher's protected processes file: one line per process, its ID and its
    # start time (`started_at`). The keeper remembers what it has read there: a deleted file (in a /tmp that a clean-up
    # empties by age, for example) does not mean "nothing writes any more". A missing file means "I do not know":
    # whatever was read before stays protected, and if nothing has ever been read, the keeper keeps the lock. A process
    # ID once seen dead is forgotten for good. While the launcher is alive, an empty file says nothing (it is created
    # empty, and GreyCat is recorded in it later): only a process ID read, or a file read after the launcher's death,
    # counts as "I know".
    known=""
    gone=" "
    read_once=0
    refresh() {
      local pid start kept="" found="" entry
      if [ -n "$protected" ] && [ -f "$protected" ]; then
        while read -r pid start; do
          if whole "$pid" 1 999999999; then found="$found $pid=${start:-}"; fi
        done < "$protected" 2>/dev/null || true
        if [ -n "$found" ]; then
          known="$found"
          read_once=1
        elif [ -z "$launcher" ] || ! alive "$launcher"; then
          read_once=1
        fi
      fi
      for entry in $known; do
        pid="${entry%%=*}"
        case "$gone" in
          *" $pid "*) continue ;;
        esac
        if alive "$pid"; then kept="$kept $entry"; else gone="$gone$pid "; fi
      done
      known="$kept"
    }
    # true while one of the processes recorded by the launcher is still alive, or while it is unknown
    writing() {
      [ -n "$protected" ] || return 1
      refresh
      if [ -n "$known" ]; then return 0; fi
      if [ "$read_once" = 0 ]; then return 0; fi
      return 1
    }
    # `stop_writers SIGNAL`: KILL when the lock is lost, TERM when the keeper gives up while the lock is still its own.
    # A process is signalled only if its start time is still the one written beside its ID: the keeper does not look
    # while it is frozen or blocked in a call to the volume, which is when the lock is lost, and a writer that ended
    # meanwhile may have left its ID to another process. A start time that cannot be read sends no signal: the log says
    # so, and the start script's watcher, which checks the parent too, is the one to stop that writer.
    stop_writers() {
      local entry pid start
      [ -n "$protected" ] || return 0
      refresh
      for entry in $known; do
        pid="${entry%%=*}"
        start="${entry#*=}"
        started_at "$pid"
        # shellcheck disable=SC2154  # set by started_at (alive.sh)
        if [ -n "$start" ] && [ "$started" = "$start" ]; then
          kill "-$1" "$pid" 2>/dev/null || true
        else
          say "process $pid not signalled: its start time is not the one recorded (its ID may belong to another process now)"
        fi
      done
    }
    # `lost`: the lock no longer belongs to this instance. Whatever writes is stopped first, then the keeper exits.
    lost() {
      stopping=1
      stop_writers KILL
      relay "lock lost: this instance must stop"
      exit 4
    }
    # The keeper can go half the expiry without a heartbeat, then GreyCat must stop before another instance can treat
    # the lease as stale: TERM, and the time to finish writing. Once the expiry, less 3 s, has passed since the start
    # of the last heartbeat that succeeded, another instance may take the lease: whatever still writes gets KILL,
    # whatever answer the volume gives meanwhile. The 3 s: a taker reads the age in whole seconds and may round it
    # down (1 s), the keeper looks once per round of about 1.1 s (1 s), the clocks (1 s). The KILL must come after the
    # TERM, and before a taker can take: half the expiry at most, the expiry less 3 s at least, so the expiry is 6 s at
    # least (checked above).
    # The keeper counts these seconds on a clock that only moves forward (`clock`, alive.sh): dated at its start, a
    # heartbeat on the machine's time would look 100 s old after a correction of the time by 100 s, and the keeper would
    # kill a healthy GreyCat. A clock that cannot be read stops the keeper (code 9) rather than count on another one:
    # what writes gets TERM, and the start script's watcher, which sees the keeper gone, stops it as usual.
    tick() {
      # shellcheck disable=SC2154  # clock_now is set by clock (alive.sh)
      if clock; then now="$clock_now"; return 0; fi
      drop_beat
      stop_writers TERM
      # shellcheck disable=SC2154  # clock_name is set by alive.sh
      say "lock: the clock ($clock_name) cannot be read: the lock keeper stops (code 9), and so does this instance"
      exit 9
    }
    # The date of the last heartbeat of this launch that succeeded, kept by the start script in its own file
    # (`gcdata.renewed.<mark>`, run.sh), on the same clock: the keeper writes its own there (`record`) and counts from
    # the most recent date found there (`latest`), its own or the one of the start script's watcher or launcher. A
    # heartbeat of the keeper blocked in a call to the volume while those of the watcher succeed stops nothing, and a
    # watcher that checks after a long while without one (the download of a restore) finds the keeper's date. The first
    # date is the acquisition, written by the start script before the keeper starts; without the file, the keeper's
    # own start.
    latest() {
      local at=""
      [ -n "$renewed" ] || return 0
      { read -r at < "$renewed"; } 2>/dev/null || true
      # a whole number with no leading zero, 0 included (the first second of a fresh machine's uptime)
      case "$at" in
        ''|0?*|*[!0-9]*) return 0 ;;
      esac
      if [ "${#at}" -le 12 ] && [ "$at" -gt "$last_ok" ]; then last_ok="$at"; fi
    }
    record() {
      [ -n "$renewed" ] || return 0
      { printf '%s\n' "$last_ok" > "$renewed.keeper" && mv -f "$renewed.keeper" "$renewed"; } 2>/dev/null \
        || rm -f "$renewed.keeper" 2>/dev/null || true
    }
    # `age`: the seconds since the last heartbeat that succeeded. A date after the clock's time (the machine's time
    # set back) counts as no heartbeat at all: the whole expiry. Waiting for the clock to catch up would silence the
    # keeper for as long. The renewal file is read before the clock (`latest`, then `tick`), as `unrenewed` does: a
    # heartbeat of the watcher recorded between the two reads can then only be older than the clock's time, never
    # taken for a clock set back.
    aged() {
      age=$(( now - last_ok ))
      if [ "$age" -lt 0 ]; then age="$life"; fi
    }
    patience=$(( life / 2 ))
    last_ok=-1
    latest
    tick
    if [ "$last_ok" -lt 0 ]; then last_ok="$now"; fi
    last_start=0
    gave_up=0
    expired=0
    while true; do
      if [ -n "$protected" ]; then refresh; fi
      if [ -n "$launcher" ] && ! alive "$launcher" && ! writing; then
        # The launcher was killed outright and nothing writes to the storage any more: nobody will stop this keeper,
        # which would send heartbeats for ever and close the storage to everyone. It releases the lock and stops.
        say "the start script has gone and nothing is writing any more: lock released"
        drop_beat
        release_lease
        exit 0
      fi
      if [ "$gave_up" = 1 ] && ! writing; then drop_beat; exit 4; fi
      # Each heartbeat runs in the background, one at a time: a call to the volume that blocks blocks the heartbeat,
      # not the keeper. Its end is seen within 0.1 s.
      tick
      if [ -z "$pending" ] && [ $(( now - last_start )) -ge "$every" ]; then
        if [ -n "$said" ]; then
          ( in_beat=1; beat "$life" ) 2>> "$said" &
        else
          beat "$life" &
        fi
        pending=$!
        last_start="$now"
      fi
      ticks=0
      while [ "$ticks" -lt 10 ]; do
        if [ -n "$pending" ] && ! alive "$pending"; then
          code=0
          wait "$pending" 2>/dev/null || code=$?
          pending=""
          case "$code" in
            0) if [ "$last_start" -gt "$last_ok" ]; then last_ok="$last_start"; record; fi ;;
            4) lost ;;
            10) relay; exit 0 ;;
          esac
          relay
        fi
        # in the foreground: the stop order (USR1) waits for the end of the pause, 0.1 s at most. A pause in the
        # background, left behind by the `exit` of the order, would outlive the keeper in the start's process group.
        # A pause that fails (its `sleep` killed) must not end the keeper (`set -e`) without a word: the round goes on.
        sleep 0.1 || true
        ticks=$(( ticks + 1 ))
      done
      latest
      tick
      aged
      if [ "$gave_up" = 0 ] && [ "$age" -ge "$patience" ]; then
        if [ -z "$protected" ]; then drop_beat; say "no heartbeat for $patience s: this instance must stop"; exit 4; fi
        # the signal first: a log nobody reads any more must not hold it back
        : > "$protected.stop" 2>/dev/null || true
        stop_writers TERM
        gave_up=1
        say "no heartbeat for $patience s: this instance must stop"
        # a heartbeat blocked in a call to the volume is given up, so that the next one can start once it answers
        drop_beat
      fi
      if [ "$gave_up" = 1 ] && [ "$expired" = 0 ] && [ "$age" -ge $(( life - 3 )) ]; then
        stopping=1
        stop_writers KILL
        stopping=0
        expired=1
        say "no heartbeat for $age s: the lease may pass to another instance, whatever still writes is killed (KILL)"
        if [ "$stop_asked" = 1 ]; then drop_beat; exit 0; fi
      fi
    done
    ;;
  *)
    echo "unknown action: $action" >&2
    exit 2
    ;;
esac
