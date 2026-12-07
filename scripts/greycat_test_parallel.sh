#!/usr/bin/env bash
# Runs the GCL tests of a program in parallel: one module (one *_test.gcl file) per run of `greycat test MODULE`,
# PROCESSES runs at a time, each in its own server folder. Run by the greycat steps of scripts/verify.sh.
#
#   cd FOLDER && path/to/scripts/greycat_test_parallel.sh PROCESSES
#
# Run from the folder of the program (its project.gcl and src/). GreyCat must be installed there
# (scripts/link_launcher.sh, then scripts/install_greycat.sh in it), and the generated tests written (the build hook of
# the program, such as hooks/generate_tests.sh of the triple store).
#
# `greycat test` runs every test of the project in one process, on one core. `greycat test MODULE` runs the tests of
# one module only (GreyCat 8.4.666). The modules are dealt to PROCESSES workers: each takes the next module not yet
# taken, in the order of their files, and runs it in its own server folder, with a new storage for each module:
# the program, its libraries and its sources linked, `gcdata` and `files` its own. Two runs never share a storage.
#
# Each test runs once, and the script proves it:
# - the word @test appears in no file of src/ but the *_test.gcl files, and every such file has one: `greycat test`
#   alone runs a @test anywhere in src/, a run by module would leave one elsewhere out without a word;
# - a module is taken by one worker only (an atomic mkdir), and run once;
# - each run must end with its summary ("tests success: N, failed: N, skipped: N"), and run as many tests as its file
#   has @test functions;
# - every module is run, unless a failure stopped the others.
# Fail fast: each module has a timeout (MODULE_TIMEOUT_SECONDS, 300 by default), and its start is logged as it starts.
# As soon as a module fails or runs past its timeout, its log is printed, the modules still running are stopped, and
# no worker takes another. INT, TERM or HUP stops every module still running, and the script leaves only once they
# are all dead (a module that ignores the stop is killed at most 2 s later). The output then gives the log of each
# module, in the order of the modules, and one summary line for all of them, in the form of `greycat test`. The exit
# code is 1 on any failure, any test skipped, or any check above.
set -euo pipefail
SERVER="$PWD"
# The timeout of one module, in seconds: on GreyCat 8.4.666 and a 16-core Linux x86_64 machine, the longest module
# takes 55 to 110 s.
MODULE_TIMEOUT_SECONDS="${MODULE_TIMEOUT_SECONDS-300}"

fail() {
  echo "greycat_test_parallel: $*" >&2
  exit 1
}

processes="${1:-}"
case "$processes" in
  ''|0*|*[!0-9]*) fail "usage: greycat_test_parallel.sh PROCESSES (a whole number, 1 to 64), from the folder of the program" ;;
esac
[ "$processes" -le 64 ] || fail "PROCESSES must be 64 at most"
case "$MODULE_TIMEOUT_SECONDS" in
  ''|0*|*[!0-9]*) fail "MODULE_TIMEOUT_SECONDS must be a whole number of seconds" ;;
esac
[ -f "$SERVER/project.gcl" ] || fail "$SERVER holds no project.gcl: run this from the folder of the program"
[ -x "$SERVER/bin/greycat" ] || fail "GreyCat is not installed in $SERVER (bin/greycat is missing): run scripts/link_launcher.sh, then scripts/install_greycat.sh in it, then run this again"
command -v timeout > /dev/null || fail "timeout not found (PATH: $PATH): install it (coreutils), then run this again"
command -v ps > /dev/null || fail "ps not found (PATH: $PATH): install it (procps), then run this again"
# the command line of this script: a module is a copy of it until its subshell becomes `timeout` (see module_form)
self="$(ps -ww -o args= -p $$)" || fail "ps cannot read the command line of this script"

# --- the modules -------------------------------------------------------------------------------------------------------
listing="$(cd "$SERVER" && find src -name '*.gcl')" || fail "the files of $SERVER/src cannot be listed"
files=() others=()
while IFS= read -r file; do
  case "$file" in
    '') ;;
    *_test.gcl) files+=("$file") ;;
    *) others+=("$file") ;;
  esac
done < <(printf '%s\n' "$listing" | LC_ALL=C sort)
[ "${#files[@]}" -gt 0 ] || fail "no *_test.gcl file under $SERVER/src"
# Outside the test files, the word @test is refused wherever it stands, comments included: GreyCat runs `@test fn f()`,
# `@test // note` or `@test @expose` as well as `@test` alone on its line. A comment that names it is reworded.
for file in project.gcl ${others[@]+"${others[@]}"}; do
  status=0
  found="$(grep -n '@test' "$SERVER/$file")" || status=$?
  case "$status" in
    0) fail "$file holds @test (line ${found%%:*}), but only the *_test.gcl files are run, one module at a time: move the test to a *_test.gcl file, or reword the comment" ;;
    1) ;;
    *) fail "$file cannot be read (grep returned $status): the check for @test outside the test files cannot be made" ;;
  esac
done
# Only src/ is searched for test modules: a test in another included folder would never run. project.gcl includes
# src alone.
includes="$(grep -E '@include' "$SERVER/project.gcl" || true)"
[ "$includes" = '@include("src");' ] || fail "project.gcl must include src alone (@include(\"src\");), it has: ${includes:-no @include}. The tests of another folder would never run: move its sources under src/"
# declared_tests FILE: the number of @test in a test file, outside the line comments (`//`, `///`), wherever it stands
# on its line
declared_tests() {
  sed 's#//.*##' "$1" | { grep -oE '(^|[^[:alnum:]_])@test([^[:alnum:]_]|$)' || true; } | wc -l | tr -d ' '
}
# the modules, in the order of `files` (bash 3, without associative arrays)
modules=()
file_of() {
  local i
  for i in "${!modules[@]}"; do
    if [ "${modules[$i]}" = "$1" ]; then echo "${files[$i]}"; return 0; fi
  done
}
for file in "${files[@]}"; do
  module="$(basename "$file" .gcl)"
  # GreyCat names a module by its file name alone: two files of the same name would be one module
  twin="$(file_of "$module")"
  [ -z "$twin" ] || fail "two test files make the same module $module: $twin and $file. Rename one"
  [ "$(declared_tests "$SERVER/$file")" != 0 ] || fail "$file has no @test function: a test module without a test runs nothing"
  modules+=("$module")
done
# The modules are taken in the order of their files: starting the slowest first brings no gain on a 16-core Linux
# machine.

# --- the workers -------------------------------------------------------------------------------------------------------
work="$(mktemp -d "${TMPDIR:-/tmp}/greycat-tests.XXXXXXXX")"
trap '/bin/rm -rf "$work"' EXIT
mkdir "$work/claims" "$work/logs" "$work/codes" "$work/running"

# module_form P: whether process P is still a module, and in which form, in `form`: `timeout` for its `timeout`;
# `subshell` for the subshell that is about to become it, a copy of this script with its command line, also while it
# is becoming `timeout` (`ps` then writes its name alone, in brackets on Linux, in parentheses on macOS, or nothing).
# Returns 1 otherwise: gone, a zombie, or another process. The entry of a worker killed (KILL) stays in running/ after
# its module has ended, and its number may have gone to another process since.
module_form() {
  local args
  form=""
  args="$(ps -ww -o args= -p "$1" 2> /dev/null)" || return 1
  case "$args" in
    *" bin/greycat test "*) form=timeout ;;
    "$self"|""|"[bash]"|"[timeout]"|"(bash)"|"(timeout)") form=subshell ;;
    *) return 1 ;;
  esac
}

# terminate P: TERM to the module P while it is one (`module_form`): again every 0.1 s while it is still the subshell,
# for 10 s at most (on the clock, then a warning on standard error), and once it is `timeout`, which passes the TERM on
# to GreyCat and kills it 2 s later.
# The resend closes a window, and nothing else does: a signal sent to a bash child just started may be lost, since the
# child still holds its parent's traps for a moment (run.sh says so too, in `in_folder`). Under load, a single TERM
# sent at once to a module just started can be lost: the module then runs on, with `timeout` waiting, TERM caught and
# none pending. Reading the command line first only delays the TERM by the time `ps` takes, so the resend does not
# depend on it. It is pinned by test_a_module_that_survives_its_first_stop_is_stopped_again.
terminate() {
  local end=$(( SECONDS + 10 ))
  while module_form "$1"; do
    kill -TERM "$1" 2> /dev/null || true
    [ "$form" = subshell ] || return 0
    if [ "$SECONDS" -ge "$end" ]; then
      echo "greycat_test_parallel: warning: process $1 has not become \`timeout\` 10 s after its stop: left to its own timeout" >&2
      return 0
    fi
    sleep 0.1
  done
}

# gone P [NAME]: waits until the process group of the module P (NAME) is empty. After 10 s, what is left of it is
# killed (KILL) and counted as a problem of the run (in lingering), and the wait goes on 2 s more, for init to reap it;
# what is still there then (a process stuck in the kernel) is left, the problem already counted.
# `timeout` makes its own group, numbered P, which holds GreyCat. Stopped by its own KILL (--kill-after sends it to the
# whole group, itself included), it ends without waiting for GreyCat, which may still be dying, then left as a zombie
# until init reaps it: the script would leave with the module still there, which a loaded machine
# shows. On Linux, the module is dead only once its group is empty: a zombie still counts in its group. macOS
# leaves zombies out of a signal to a group, so there the wait ends once the processes are dead, perhaps not yet
# reaped. The number of a group cannot go to another process while the group holds one: called while P is still a
# module (a worker waiting for its own module, or an entry of running/ read as a module), the wait and the KILL reach
# only the module's group.
gone() {
  local end=$(( SECONDS + 10 )) killed=""
  while kill -0 -- "-$1" 2> /dev/null; do
    if [ "$SECONDS" -ge "$end" ]; then
      [ -z "$killed" ] || return 0
      kill -KILL -- "-$1" 2> /dev/null || true
      echo "${2:-the module of process $1}: processes left in its group 10 s after its end, killed" >> "$work/lingering" 2> /dev/null || true
      killed=1 end=$(( SECONDS + 2 ))
    fi
    sleep 0.1
  done
}

# stop_running: stops the modules still running (`terminate`), the entries of running/ that are still modules. An entry
# may disappear while it is read (its worker removes it once its module is dead): it is skipped.
stop_running() {
  local file p
  for file in "$work/running"/*; do
    [ -e "$file" ] || continue
    p="$(cat "$file" 2> /dev/null)" || continue
    [ -n "$p" ] || continue
    terminate "$p"
  done
}

# worker K: takes the next module that no worker has taken, runs it in its own server folder, until none is left or a
# module failed
worker() {
  local k=$1 home="$work/$1/server" module code entry state started_module
  # pid, the process of the module running, is not local: bash may leave the function, and drop its local variables,
  # before it runs the EXIT trap below (bash 5.3.20 on Linux does). Each worker runs in its own subshell.
  pid=""
  # A signal sent to the whole process group (a terminal, verify.sh) reaches the worker too: it stops its module and
  # takes no other, but never leaves before its module is dead.
  trap ': > "$work/stop"; [ -z "$pid" ] || terminate "$pid"' INT TERM HUP
  # A worker that dies (set -e: a full disk, an error of the script) stops the run as a failed module does: no worker
  # takes another module, and the modules running are stopped. The stop file is written first, so that no worker
  # takes another module during the wait; then its own module is stopped through its process ID, and waited for until
  # it is dead, with the signals ignored (a second signal would end the wait, or fail in the signal trap above): its
  # entry in running/ may be missing or empty (the write that failed), and on a full disk the stop file may not be
  # written either. The wait for the group of the module is pinned by
  # test_the_group_of_the_module_of_a_dying_worker_is_waited_for. Not tested: that the stop file comes before the wait
  # narrows a window in which another worker would have to reach its next module, which no test can bring about at
  # will.
  trap '[ "$?" = 0 ] || { trap "" INT TERM HUP; : > "$work/stop" 2> /dev/null || true; [ -z "$pid" ] || { terminate "$pid"; while kill -0 "$pid" 2> /dev/null; do wait "$pid" 2> /dev/null || true; done; gone "$pid"; } || true; stop_running; }' EXIT
  mkdir -p "$home"
  # Every entry of the program folder (bin, lib, src, project.gcl, the data a test reads such as test/), except what
  # each worker writes for itself: its storage, its files and the compiled project.
  for entry in "$SERVER"/*; do
    case "$(basename "$entry")" in gcdata|files|project.gcp) continue ;; esac
    ln -s "$entry" "$home/$(basename "$entry")"
  done
  for module in "${modules[@]}"; do
    [ ! -e "$work/stop" ] || return 0
    mkdir "$work/claims/$module" 2> /dev/null || continue
    /bin/rm -rf "$home/gcdata" "$home/files"
    echo "greycat_test_parallel: start $module (worker $k)"
    code=0 state=ran started_module=$(date +%s)
    # --kill-after=2: a module stopped (its timeout, a failure elsewhere, a signal) is killed 2 s later at most; its
    # test storage is thrown away anyway
    (cd "$home" && exec timeout --kill-after=2 "$MODULE_TIMEOUT_SECONDS" bin/greycat test "$module") \
      > "$work/logs/$module" 2>&1 < /dev/null &
    pid=$!
    echo "$pid" > "$work/running/$k"
    # a failure written meanwhile: its stop_running may have looked before this module was listed (a failure
    # written after this check finds the module in running/)
    [ ! -e "$work/stop" ] || terminate "$pid"
    # bash would write a "Killed (cd …)" line for a module killed by a signal: its stop is reported below
    wait "$pid" 2> /dev/null || code=$?
    # a signal to the worker interrupts `wait` (see the trap above): the module is waited for until it is dead, its
    # group included (`gone`)
    while kill -0 "$pid" 2> /dev/null; do wait "$pid" 2> /dev/null || true; done
    gone "$pid" "$module"
    # the module is dead: its number may go to another process, and a signal between two modules must not stop it.
    # pid is cleared before the entry is removed, so that a worker dying in between never stops that number. Not
    # tested: the window is two commands long, out of reach of a test.
    pid=""
    /bin/rm -f "$work/running/$k"
    if [ "$code" = 124 ] || { [ "$code" = 137 ] && [ $(( $(date +%s) - started_module )) -ge "$MODULE_TIMEOUT_SECONDS" ]; }; then
      state=timeout
    elif [ -e "$work/stop" ] && case "$code" in 129|130|137|143) true ;; *) false ;; esac; then
      # stopped (HUP, INT, KILL or TERM) because another module failed first, or by a signal: not a failure of its own
      echo "$code $k stopped" > "$work/codes/$module"
      return 0
    fi
    echo "$code $k $state" > "$work/codes/$module"
    if [ "$code" != 0 ] || ! grep -qE 'tests success: [0-9]+, failed: 0, skipped: 0' "$work/logs/$module" \
       || [ "$(sed -n -E 's/.*tests success: ([0-9]+), failed: 0, skipped: 0.*/\1/p' "$work/logs/$module" | tail -n 1)" \
            != "$(declared_tests "$SERVER/$(file_of "$module")")" ]; then
      : > "$work/stop"
      echo "greycat_test_parallel: FAILED $module (worker $k, $(ended "$code" "$state")), its log:"
      sed 's/^/    /' "$work/logs/$module"
      stop_running
      return 0
    fi
  done
}

# ended CODE STATE: how a module ended, in words
ended() {
  if [ "$2" = timeout ]; then echo "timeout of $MODULE_TIMEOUT_SECONDS s exceeded"
  elif [ "$1" = 137 ]; then echo "killed (code 137)"
  else echo "exit code $1"; fi
}

# INT, TERM or HUP: no worker takes another module and the modules running are stopped; each worker then ends on its
# own, once its module is dead, and the script waits for them all before it leaves (and removes its folder)
on_signal() {
  # a second signal during the wait is ignored: leaving then would leave the modules running
  trap '' INT TERM HUP
  # on a full disk the stop file may not be written: the modules are stopped and waited for all the same
  : > "$work/stop" 2> /dev/null || true
  stop_running
  wait 2> /dev/null || true
  echo "greycat_test_parallel: stopped by a signal" >&2
  exit "$1"
}
pids=()
trap 'on_signal 130' INT
trap 'on_signal 143' TERM
trap 'on_signal 129' HUP

started=$(date +%s)
for k in $(seq 1 "$processes"); do
  worker "$k" &
  pids+=($!)
done
problems=()
for k in "${!pids[@]}"; do
  code=0
  wait "${pids[$k]}" || code=$?
  # a worker always returns 0: anything else is an error of the script itself. A worker killed (KILL) runs no trap:
  # the modules still running, its own included, are stopped here, once the loop reaches it, and its own module, which
  # no process waits for any more, is waited for here until it is dead, through its entry in running/, its group
  # included when the entry is still a module once read (an entry left by a module already ended may give a number
  # that another group has taken since).
  if [ "$code" != 0 ]; then
    problems+=("worker $(( k + 1 )) ended with exit code $code")
    : > "$work/stop" 2> /dev/null || true
    stop_running
    orphan="$(cat "$work/running/$(( k + 1 ))" 2> /dev/null)" || orphan=""
    if [ -n "$orphan" ] && module_form "$orphan"; then
      while module_form "$orphan"; do sleep 0.1; done
      gone "$orphan"
    fi
  fi
done

# --- the results -------------------------------------------------------------------------------------------------------
success=0 failed=0 skipped=0 ran=0 stopped=0
for i in "${!modules[@]}"; do
  module="${modules[$i]}" file="${files[$i]}"
  [ -e "$work/codes/$module" ] || continue
  read -r code k state < "$work/codes/$module"
  if [ "${state:-}" = stopped ]; then
    stopped=$(( stopped + 1 ))
    echo "== $module ($file), worker $k, stopped after another module failed"
    continue
  fi
  ran=$(( ran + 1 ))
  echo "== $module ($file), worker $k, $(ended "$code" "${state:-ran}")"
  cat "$work/logs/$module"
  [ "$code" = 0 ] || problems+=("$module: $(ended "$code" "${state:-ran}")")
  summaries="$(grep -cE 'tests success: [0-9]+, failed: [0-9]+, skipped: [0-9]+' "$work/logs/$module" || true)"
  if [ "$summaries" != 1 ]; then
    problems+=("$module: $summaries summary lines in its output, 1 expected")
    continue
  fi
  read -r s f n < <(sed -n -E 's/.*tests success: ([0-9]+), failed: ([0-9]+), skipped: ([0-9]+).*/\1 \2 \3/p' "$work/logs/$module")
  success=$(( success + s )) failed=$(( failed + f )) skipped=$(( skipped + n ))
  [ "$f" = 0 ] || problems+=("$module: $f tests failed")
  [ "$n" = 0 ] || problems+=("$module: $n tests skipped")
  declared="$(declared_tests "$SERVER/$file")"
  if [ $(( s + f + n )) != "$declared" ]; then
    problems+=("$module: $(( s + f + n )) tests run, $file declares $declared @test functions")
  fi
done
echo
echo "greycat_test_parallel: $ran modules of ${#modules[@]} run, each once, by $processes processes, in $(( $(date +%s) - started )) s"
left=$(( ${#modules[@]} - ran ))
if [ "$left" != 0 ]; then
  if [ -e "$work/stop" ]; then
    problems+=("$left modules not run to their end ($stopped stopped): a module failed, and the others were stopped or not started (fail fast)")
  else
    problems+=("$left modules not run, without any failure")
  fi
fi
if [ -s "$work/lingering" ]; then
  while IFS= read -r line; do problems+=("$line"); done < "$work/lingering"
fi
# The summary of all the modules, in the form of `greycat test`, with the true numbers of tests: the last such line,
# read by scripts/verify.sh. The problems are written apart, and any of them makes the exit code 1.
echo "tests success: $success, failed: $failed, skipped: $skipped"
if [ "${#problems[@]}" -gt 0 ]; then
  printf 'greycat_test_parallel: error: %s\n' "${problems[@]}" >&2
  echo "greycat_test_parallel: ${#problems[@]} problem(s), written above on the error output" >&2
fi
[ "${#problems[@]}" = 0 ]
