#!/usr/bin/env bash
# "Is this process alive?", "when did it start?", "is this a whole number?", "what time is it on a clock that only
# moves forward?", "how to write a message that never blocks?" and "how to pause without leaving the pause behind?":
# the functions that answer them, for run.sh and lock.sh, to be included with `source`.
# `kill -0` answers "alive" for a finished process whose parent has not yet collected its exit status (state "Z"):
# the lock keeper would believe a launcher killed outright to be alive, and would send heartbeats for ever.
# `alive PID`: true if the process exists and is not in that state.
# The state is read from /proc/PID/stat when that file exists (Linux: no command, no option), otherwise with
# `ps -o stat= -p PID` (BSD, macOS, and the procps `ps`). If neither answers, `kill -0` decides.
alive() {
  local pid="$1" line state=""
  case "$pid" in
    ''|*[!0-9]*) return 1 ;;
  esac
  kill -0 "$pid" 2>/dev/null || return 1
  if [ -r "/proc/$pid/stat" ]; then
    # "pid (name) state …": the name can contain spaces and parentheses, the state follows the last ")"
    line="$(cat "/proc/$pid/stat" 2>/dev/null || true)"
    state="${line##*) }"
    state="${state%% *}"
  else
    state="$(ps -o stat= -p "$pid" 2>/dev/null || true)"
    state="${state# }"
  fi
  case "$state" in
    Z*) return 1 ;;
  esac
  return 0
}
# `started_at PID` sets `started` to the start time of the process, or to nothing: field 22 of /proc/PID/stat (Linux),
# `ps -o lstart=` otherwise, its words joined by `_` so that it is one word. A process ID reused by another process
# comes with another start time.
started_at() {
  local line="" fields=()
  started=""
  if [ -r "/proc/$1/stat" ]; then
    # `read` is a builtin: no process is started, in any version of bash, so the read works even when no process can
    # be started. The repository pins no version of bash: the Clever Cloud Linux image carries bash 5.3.20, macOS bash
    # 3.2. The file has no final line break: `read` then returns 1 with the line read.
    { read -r line < "/proc/$1/stat"; } 2>/dev/null || true
    read -r -a fields <<< "${line##*) }" || true
    started="${fields[19]:-}"
  else
    read -r -a fields <<< "$(ps -o lstart= -p "$1" 2>/dev/null || true)" || true
    started="${fields[*]:-}"
    started="${started// /_}"
  fi
}
# A decimal integer, with no leading zero (0 itself is a number), between two bounds: nothing else enters a calculation.
whole() {
  case "$1" in
    ''|0?*|*[!0-9]*) return 1 ;;
  esac
  [ "${#1}" -le 12 ] && [ "$1" -ge "$2" ] && [ "$1" -le "$3" ]
}
# `clock` sets `clock_now` to whole seconds on a clock that only moves forward: every duration of run.sh and lock.sh is
# measured on it, so that a correction of the machine's time is never taken for that many seconds gone by. The clock is
# LOCK_CLOCK, chosen once, when this file is first loaded, and handed by the start script to the lock keeper, so that
# both count on the same one: /proc/uptime where it exists (Linux), otherwise nothing, which means the machine's time
# (macOS, a workstation), whose corrections, forward or back, then stop GreyCat early (availability only).
# A read that fails, or that does not give a whole number, returns 1 and leaves `clock_now` empty. It never falls back
# on the other clock: the two do not count from the same origin (about 10^5 s against 1.8 x 10^9 s), and mixing them
# would kill a healthy GreyCat, or silence the lock keeper. The caller then stops on the safe side. The file is read
# with the `read` builtin, as in `started_at`: no process to start.
if [ -z "${LOCK_CLOCK+x}" ]; then
  if [ -e /proc/uptime ]; then LOCK_CLOCK=/proc/uptime; else LOCK_CLOCK=""; fi
fi
# the clock's name, for the messages
# shellcheck disable=SC2034  # read by the scripts that source this file (lock.sh, run.sh)
clock_name="${LOCK_CLOCK:-date +%s}"
clock() {
  local up=""
  clock_now=""
  if [ -n "$LOCK_CLOCK" ]; then
    { read -r up _ < "$LOCK_CLOCK"; } 2>/dev/null || [ -n "$up" ] || return 1
    up="${up%%.*}"
  else
    up="$(date +%s 2>/dev/null)" || return 1
  fi
  case "$up" in
    ''|*[!0-9]*) return 1 ;;
  esac
  # shellcheck disable=SC2034  # the result of `clock`, read by the scripts that source this file
  clock_now="$up"
}
# `note MESSAGE`: a message written by a process of its own, for a caller that must never block on its output (the
# stop path of run.sh, the lock keeper): on an output nobody reads any more (a full pipe), the write blocks that
# process, never the caller, whose KILL must still go out. One such process at a time (`noting`, known by its ID and
# its start time, so that an ID reused by another process is never taken for it): a message waits a tenth of a second
# at most for the one before it, then is dropped. Lines that must all reach the log go in one message.
noting=""
noting_since=""
note() {
  local waited=0
  while [ -n "$noting" ] && alive "$noting" && started_at "$noting" && [ "$started" = "$noting_since" ]; do
    [ "$waited" -lt 2 ] || return 0
    sleep 0.05
    waited=$(( waited + 1 ))
  done
  echo "$@" >&2 2>/dev/null &
  noting=$!
  started_at "$noting"
  noting_since="$started"
}
# `last_job`: `$!` in `last_job_pid`, read without `set -u`: bash 3.2 stops on `$!` under `set -u` until a background
# job has run, a default (`${!:-}`) included.
last_job_pid=""
last_job() {
  case "$-" in
    *u*) set +u; last_job_pid="$!"; set -u ;;
    *) last_job_pid="$!" ;;
  esac
}
# `pause SECONDS`: a pause during which a trapped signal is handled at once: the `sleep` runs in the background, and
# `wait` returns on the signal. Every trap that can come during a pause ends the script, and calls `unpause` first:
# the `sleep` would otherwise outlive the script in its process group, for up to SECONDS. A trap can run between the
# start of the `sleep` and the line that records its ID (`pause_pid`): `unpause` then takes `$!`, which names the
# `sleep` once it has started, and before that still names the background job started before the pause
# (`pause_after`): nothing is stopped then. KILL, not TERM: the watcher and the keeper ignore TERM, and so does their
# `sleep`. The `sleep` is disowned first: bash would otherwise write "Killed" in the log at its next command, and a
# `wait` for it there could block the stop.
pausing=0
pause_after=""
pause_pid=""
pause() {
  last_job
  pause_after="$last_job_pid"
  pause_pid=""
  pausing=1
  sleep "$1" &
  pause_pid=$!
  wait "$pause_pid" || true
  pausing=0
  pause_pid=""
}
unpause() {
  local pid="$pause_pid"
  if [ "$pausing" = 1 ] && [ -z "$pid" ]; then
    last_job
    if [ "$last_job_pid" != "$pause_after" ]; then pid="$last_job_pid"; fi
  fi
  if [ "$pausing" = 1 ] && [ -n "$pid" ]; then
    disown "$pid" 2>/dev/null || true
    kill -KILL "$pid" 2>/dev/null || true
  fi
  pausing=0
}
