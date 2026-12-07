"""Acceptance bench of the numbered lease, the storage lock (`lock.sh`).

The lease is a series of entries `instance.lock/<n>`: symbolic links created once and never rewritten, whose target is
`v1;<held|free>;<expiry>;<mark>;<name>`. Every decision rests on a creation that the file server accepts or refuses
(`ln -sn`); the age of an entry is the date the server gave it. The holder removes old entries: never one of the
last 1000, never entry 1, only one whose successor is older than 300 s, in increasing order.

The bench runs on the local disk. What a network volume does is injected through fake commands, placed first on the
PATH, one per command that touches the volume (`ln`, `mv`, `ls`, `mktemp`, `touch`, `rm`, `readlink`, `stat`), and
`date` and `sort`. Each fault is switched on by a file in the fakes folder, for one instance (LOCK_INSTANCE) at a time:
- `view.<who>`: its listing of `instance.lock` is the one written there (a folder seen through the client's cache);
- `pause.<who>`, `go.<who>`: its first decisive creation waits for `go` (a frozen machine, a slow volume);
- `lsfail.<who>`: its listing of `instance.lock` fails; `lslater.<who>`: every listing after its first one fails;
- `barrier`: the first decisive creation of every instance waits until that many have arrived;
- `replay.<who>`: its next decisive creation is made, then answered "File exists" (a request sent again by NFS);
- `late.<who>`: what it creates is dated that many seconds later by the server (a creation that came long after its
  reads);
- `garble.<who>`: what it creates holds another target;
- `lnfail.<who>`: its decisive creations and its clock probe are refused as on a read-only volume;
- `block.<who>`, `unblock`: every call to the volume blocks (a `hard` mount whose server does not answer);
- `blockls.<who>`: its listings of the lock folder block until `unblock`, and only those;
- `fail.<who>`: every call to the volume fails;
- `rmfail.<entry>`: removing that entry fails; `rmgone.<entry>`: it is removed, and the removal answers that it was
  not there (another process removed it first);
- `clockfail.<who>`: the date of its clock probe cannot be read (`stat`), so the volume's clock cannot be read;
- `clock.<who>`: the machine's clock (`date +%s`) is that many seconds ahead; `time.<who>`: the keeper's forward-only
  clock (`clock`, alive.sh) is that file, which only the test moves (LOCK_CLOCK);
- `localized.<who>`: a refused decisive `ln` gives its reason in German, unless `LC_ALL=C`;
- `sortfail.<who>`: `sort` fails.
A decisive creation is an `ln` or `mv` whose target is a numbered entry.
The lease must read the volume through these commands only (`ls` to list, `readlink` and `stat` to read an entry): a
shell builtin would escape the faults, and the bench would prove nothing.

Each guard of lock.sh fails at least one of these tests when it is removed.
Real NFS is proven on an FS Bucket shared by two machines, not here."""
import fcntl
import os
import re
import secrets
import shutil
import signal
import struct
import subprocess
import sys
import termios
import threading
import time
from pathlib import Path

import pytest

from conftest import bounded

SCRIPT = Path(__file__).resolve().parents[1] / "lock.sh"
ENTRY = re.compile(r"[1-9][0-9]{0,11}")
# the bound of the promise: a loss seen and the writer killed within 2 s
WITHIN = 2.0
VOLUME = ("ln", "mv", "ls", "mktemp", "touch", "rm", "readlink", "stat")
# commands that do not touch the volume, faked for a fault of their own
OTHERS = ("date", "sort")
FAKE = r"""#!/bin/sh
# Stands in for the command it is called by, with the faults the test has switched on (test_lock_lease.py).
f='@FAKES@'
name=${0##*/}
case $name in
@REAL@
esac
who=${LOCK_INSTANCE:-}
last=''
for argument do last=$argument; done
base=${last%/}
base=${base##*/}
if [ "$name" = date ]; then
  if [ -e "$f/clock.$who" ] && [ "$last" = +%s ]; then echo $(( $("$real" +%s) + $(cat "$f/clock.$who") )); exit 0; fi
  exec "$real" "$@"
fi
if [ "$name" = sort ]; then
  if [ -e "$f/sortfail.$who" ]; then echo "sort: write failed" >&2; exit 2; fi
  exec "$real" "$@"
fi
if [ -e "$f/fail.$who" ]; then echo "$name: $last: Input/output error" >&2; exit 1; fi
if [ "$name" = mktemp ] && [ -e "$f/lnfail.$who" ]; then echo "mktemp: $last: Read-only file system" >&2; exit 1; fi
if [ "$name" = stat ] && [ -e "$f/clockfail.$who" ]; then
  case $base in clock.*) echo "stat: $last: Input/output error" >&2; exit 1 ;; esac
fi
if [ -e "$f/block.$who" ]; then
  : > "$f/blocked.$who"
  i=0
  while [ ! -e "$f/unblock" ] && [ $i -lt 250 ]; do sleep 0.1; i=$((i + 1)); done
fi
if [ "$name" = ls ] && [ "$base" = instance.lock ]; then
  if [ -e "$f/blockls.$who" ]; then
    : > "$f/blocked.$who"
    i=0
    while [ ! -e "$f/unblock" ] && [ $i -lt 250 ]; do sleep 0.1; i=$((i + 1)); done
  fi
  if [ -e "$f/lsfail.$who" ]; then echo "ls: $last: Input/output error" >&2; exit 2; fi
  if [ -e "$f/lslater.$who" ]; then
    if [ -e "$f/listed.$who" ]; then echo "ls: $last: Input/output error" >&2; exit 2; fi
    : > "$f/listed.$who"
  fi
  if [ -e "$f/view.$who" ]; then cat "$f/view.$who"; exit 0; fi
fi
if [ "$name" = rm ]; then
  failed=0
  options=''
  for argument do
    case $argument in
      -*) options="$options $argument" ;;
      *) if [ -e "$f/rmfail.${argument##*/}" ]; then echo "rm: $argument: Input/output error" >&2; failed=1
         elif [ -e "$f/rmgone.${argument##*/}" ]; then "$real" -f "$argument"; echo "rm: $argument: No such file or directory" >&2; failed=1
         else "$real" $options "$argument" || failed=1; fi ;;
    esac
  done
  exit $failed
fi
decisive=0
case $name in
  ln|mv)
    case $base in
      ''|*[!0-9]*) ;;
      *) decisive=1 ;;
    esac ;;
esac
if [ $decisive = 1 ] && [ -e "$f/barrier" ] && [ ! -e "$f/crossed.$who" ]; then
  : > "$f/crossed.$who"
  i=0
  while :; do
    arrived=0
    for crossed in "$f"/crossed.*; do arrived=$((arrived + 1)); done
    if [ $arrived -ge "$(cat "$f/barrier")" ]; then break; fi
    i=$((i + 1))
    if [ $i -gt 500 ]; then : > "$f/barrier-missed"; break; fi
    sleep 0.02
  done
fi
if [ $decisive = 1 ] && [ "$name" = ln ] && [ -e "$f/lnfail.$who" ]; then echo "ln: $last: Read-only file system" >&2; exit 1; fi
if [ $decisive = 1 ] && [ -e "$f/pause.$who" ] && [ ! -e "$f/reached.$who" ]; then
  : > "$f/reached.$who"
  i=0
  while [ ! -e "$f/go.$who" ] && [ $i -lt 200 ]; do sleep 0.1; i=$((i + 1)); done
fi
if [ $decisive = 1 ] && [ "$name" = ln ] && [ -e "$f/localized.$who" ] && [ "${LC_ALL:-}" != C ]; then
  # the words of a refusal in the user's language: only `LC_ALL=C` keeps them in English
  if "$real" "$@" 2>/dev/null; then code=0; else code=$?; echo "ln: $last: Die Datei existiert bereits" >&2; fi
else
  "$real" "$@"
  code=$?
fi
if [ $decisive = 1 ] && [ "$name" = ln ] && [ $code = 0 ]; then
  if [ -e "$f/garble.$who" ]; then '@RM@' -f "$last" && "$real" -s 'v1;garbled' "$last"; fi
  if [ -e "$f/late.$who" ]; then
    '@PYTHON@' -c 'import os, sys, time; t = time.time() + int(sys.argv[2]); os.utime(sys.argv[1], (t, t), follow_symlinks=False)' \
      "$last" "$(cat "$f/late.$who")"
  fi
  if [ -e "$f/at.$who" ]; then
    '@PYTHON@' -c 'import os, sys; t = int(sys.argv[2]); os.utime(sys.argv[1], (t, t), follow_symlinks=False)' \
      "$last" "$(cat "$f/at.$who")"
  fi
  if [ -e "$f/replay.$who" ]; then '@RM@' -f "$f/replay.$who"; echo "ln: $last: File exists" >&2; exit 1; fi
fi
exit $code
"""


def lines(text):
    return "".join(f"{line}\n" for line in text)


class Bench:
    """One storage (`instance.lock` in the test's folder), its fake volume, and the lock's actions on it."""

    def __init__(self, folder):
        self.folder = folder
        self.lock = folder / "instance.lock"
        self.fakes = folder / "fakes"
        self.marks = {}
        binaries = self.fakes / "bin"
        binaries.mkdir(parents=True)
        script = self.fakes / "volume.sh"
        real = "\n".join(f"  {name}) real='{shutil.which(name)}' ;;" for name in VOLUME + OTHERS)
        script.write_text(FAKE.replace("@FAKES@", str(self.fakes)).replace("@REAL@", real)
                          .replace("@RM@", shutil.which("rm")).replace("@PYTHON@", sys.executable))
        script.chmod(0o755)
        for name in VOLUME + OTHERS:
            (binaries / name).symlink_to(script)
        self.path = f"{binaries}{os.pathsep}{os.environ['PATH']}"

    def mark(self, who):
        """The mark of an instance's launch: 128 bits drawn at random, as run.sh draws them."""
        return self.marks.setdefault(who, secrets.token_hex(16))

    def env(self, who, mark):
        env = {key: value for key, value in os.environ.items()
               if not key.startswith("LOCK_") and key not in ("INSTANCE_ID", "KUBERNETES_SERVICE_HOST", "LC_ALL")}
        env.update(LOCK_INSTANCE=who, PATH=self.path)
        if (self.fakes / f"time.{who}").exists():
            env["LOCK_CLOCK"] = str(self.fakes / f"time.{who}")
        if mark is not None:
            env["LOCK_MARK"] = self.mark(who) if mark is True else mark
        return env

    def command(self, action, extra):
        return ["bash", str(SCRIPT), action, str(self.lock), *map(str, extra)]

    def run(self, action, *extra, who, mark=True, only=None):
        """One action of the lock. With `only`, the commands named there are faked, every other one is the real one:
        cheaper, for a test that needs one fault and many calls."""
        env = self.env(who, mark)
        if only is not None:
            folder = self.fakes / ("only-" + "-".join(only))
            if not folder.exists():
                folder.mkdir()
                for name in only:
                    (folder / name).symlink_to(self.fakes / "volume.sh")
            env["PATH"] = f"{folder}{os.pathsep}{os.environ['PATH']}"
        return subprocess.run(self.command(action, extra), env=env, capture_output=True, text=True, timeout=20)

    def start(self, action, *extra, who, mark=True):
        return subprocess.Popen(self.command(action, extra), env=self.env(who, mark), stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)

    def flag(self, name, content=""):
        """Written aside, then renamed: a reader never finds it half written (the keeper reads `time.<who>` as its
        clock, and an empty clock would stop it)."""
        (self.fakes / f"{name}.new").write_text(content)
        os.replace(self.fakes / f"{name}.new", self.fakes / name)

    def has(self, name):
        return (self.fakes / name).exists()

    def view(self, who, numbers):
        """`who` lists `instance.lock` as these entries, whatever it holds now."""
        self.flag(f"view.{who}", lines(numbers))

    def numbers(self):
        if not self.lock.is_dir():
            return []
        return sorted(int(entry.name) for entry in self.lock.iterdir() if ENTRY.fullmatch(entry.name))

    def plant(self, number, who, age, state="held", expiry=90):
        """Entry `number`, created `age` seconds ago by `who`'s launch."""
        self.lock.mkdir(exist_ok=True)
        entry = self.lock / str(number)
        os.symlink(f"v1;{state};{expiry};{self.mark(who)};{who}", entry)
        when = time.time() - age
        os.utime(entry, (when, when), follow_symlinks=False)

    def put(self, who, age, state="held", expiry=90):
        """`who` holds the lock (or released it, `state="free"`), its last heartbeat `age` seconds ago."""
        self.plant(max(self.numbers(), default=0) + 1, who, age, state, expiry)

    def age(self, seconds):
        """Makes the whole lock look `seconds` older, as if its holder had been frozen that long."""
        for number in self.numbers():
            entry = self.lock / str(number)
            when = os.lstat(entry).st_mtime - seconds
            os.utime(entry, (when, when), follow_symlinks=False)

    def holder(self):
        """(state, mark, name) of the last entry."""
        numbers = self.numbers()
        assert numbers, "no entry in the lock"
        version, state, _, mark, name = os.readlink(self.lock / str(numbers[-1])).split(";", 4)
        return state, mark, name

    def holds(self, who):
        return self.holder() == ("held", self.mark(who), who)

    def heartbeat(self):
        """Changes at every heartbeat."""
        return max(self.numbers(), default=0)


def start_time(pid):
    """The start time of process `pid`, as `started_at` (alive.sh) gives it to the keeper."""
    script = f'source "{SCRIPT.parent / "alive.sh"}"; started_at {pid}; printf %s "$started"'
    found = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=10).stdout
    assert found, f"the start time of process {pid} cannot be read"
    return found


def until(check, seconds=10):
    end = time.monotonic() + bounded(seconds)
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.02)
    return check()


def busy(pid):
    """True while `pid` has a running child other than `sleep`: a call to the volume under way."""
    listing = subprocess.run(["ps", "-axo", "ppid=,stat=,comm="], capture_output=True, text=True, timeout=10).stdout
    return any(int(ppid) == pid and not state.startswith("Z") and not command.endswith("sleep")
               for ppid, state, command in (line.split(None, 2) for line in listing.splitlines() if line.strip()))


def dies_within(process, seconds):
    try:
        process.wait(timeout=seconds)
        return True
    except subprocess.TimeoutExpired:
        return False


@pytest.fixture
def bench(tmp_path):
    return Bench(tmp_path)


@pytest.fixture
def keeper(bench):
    """Starts `who`'s keeper (`keep`, heartbeat every second) over a fake writer, as run.sh does; stops both at the end.
    The writer is recorded as run.sh records it: its process ID and its start time (`start`, or the real one)."""
    started = []

    def launch(who, expiry, start=None):
        writer = subprocess.Popen(["sleep", "60"])
        protected = bench.folder / f"protected.{who}"
        protected.write_text(f"{writer.pid} {start or start_time(writer.pid)}\n")
        process = bench.start("keep", 1, expiry, os.getpid(), protected, who=who)
        started.extend([process, writer])
        before = bench.heartbeat()
        assert until(lambda: bench.heartbeat() != before), "the keeper sent no heartbeat"
        return process, writer
    yield launch
    bench.flag("unblock")
    for process in started:
        for sig in (signal.SIGCONT, signal.SIGKILL):
            try:
                process.send_signal(sig)
            except ProcessLookupError:
                pass
        process.wait(timeout=10)


def freeze(process):
    """Freezes a keeper between two calls to the volume, never in the middle of one."""
    os.kill(process.pid, signal.SIGSTOP)
    assert until(lambda: not busy(process.pid)), "the frozen keeper is still inside a call to the volume"


# --- The known paths to two writers ---------------------------------------------------------------------------------

@pytest.mark.parametrize("round_", range(3))
def test_eight_simultaneous_takeovers_of_a_stale_lease_leave_one_holder(bench, round_):
    """A dead instance's lease is stale. Eight instances read it, then all create at the same instant (a
    barrier in front of the creation): one holds the lock, seven are refused."""
    bench.put("dead", age=200)
    bench.flag("barrier", "8")
    runs = [bench.start("acquire", 90, who=f"w{i}") for i in range(8)]
    codes = []
    try:
        for run in runs:
            run.communicate(timeout=25)
            codes.append(run.returncode)
    finally:
        for run in runs:
            if run.poll() is None:
                run.kill()
                run.wait()
    assert not bench.has("barrier-missed"), "the eight acquisitions never met at the barrier: nothing was raced"
    winners = [f"w{i}" for i, code in enumerate(codes) if code == 0]
    assert sorted(codes) == [0] + [3] * 7, f"codes {codes}: two holders, or none"
    assert bench.holds(winners[0]), f"the lock is not that of the one that succeeded: {bench.holder()}"


def test_a_takeover_paused_before_its_creation_loses_to_the_one_that_went_first(bench):
    """The same, in a forced order. W1 reads the stale lease and stops before its creation; W2 takes the lock; W1
    resumes and is refused. W2 keeps the lock."""
    bench.put("dead", age=200)
    bench.flag("pause.w1")
    first = bench.start("acquire", 90, who="w1")
    try:
        assert until(lambda: bench.has("reached.w1")), "w1 never reached its creation"
        second = bench.run("acquire", 90, who="w2")
        assert second.returncode == 0, second.stderr
    finally:
        bench.flag("go.w1")
    try:
        first.communicate(timeout=20)
    finally:
        if first.poll() is None:
            first.kill()
            first.wait()
    assert first.returncode == 3, f"w1, paused, took the lock that w2 holds (code {first.returncode})"
    assert bench.holds("w2") and bench.run("verify", who="w2").returncode == 0


def test_a_keeper_frozen_past_the_expiry_kills_its_writer_within_two_seconds_of_resuming(bench, keeper):
    """H's keeper is frozen longer than the expiry; N takes the stale lease. When the keeper resumes, its next
    heartbeat is refused and it kills its writer within 2 s."""
    assert bench.run("acquire", 90, who="h").returncode == 0
    process, writer = keeper("h", 90)
    freeze(process)
    bench.age(200)
    assert bench.run("acquire", 90, who="n").returncode == 0
    os.kill(process.pid, signal.SIGCONT)
    assert dies_within(writer, WITHIN), f"h's writer still lives {WITHIN} s after its keeper resumed beside n"
    assert process.wait(timeout=5) == 4
    assert bench.holds("n")


def test_a_release_paused_before_its_creation_takes_nothing_from_the_next_holder(bench):
    """A releases, and stops before its creation; its lease expires and B takes it; A resumes. B's lease stays
    the last one, B still holds the lock, and a third instance is refused."""
    assert bench.run("acquire", 90, who="a").returncode == 0
    bench.flag("pause.a")
    release = bench.start("release", who="a")
    try:
        assert until(lambda: bench.has("reached.a")), "the release never reached its creation"
        bench.age(200)
        assert bench.run("acquire", 90, who="b").returncode == 0
    finally:
        bench.flag("go.a")
    release.communicate(timeout=20)
    assert release.returncode == 0
    assert bench.holds("b"), f"the paused release of a changed b's lease: {bench.holder()}"
    assert bench.run("verify", who="b").returncode == 0
    assert bench.run("acquire", 90, who="c").returncode == 3, "a third instance opened the storage beside b"


def test_a_holder_with_a_stale_view_of_the_folder_sees_the_takeover_at_its_next_heartbeat(bench):
    """H's view of the folder stops at its own entry (a listing made before a pause). N takes the lock after the
    expiry. H's next check sees the loss (code 4): a check creates, and the server refuses."""
    assert bench.run("acquire", 90, who="h").returncode == 0
    bench.view("h", bench.numbers())
    bench.age(200)
    assert bench.run("acquire", 90, who="n").returncode == 0
    assert bench.run("verify", who="h").returncode == 4, "h still believes it holds the lock that n has taken"


def test_a_newcomer_with_a_stale_view_of_the_folder_is_refused(bench):
    """What a shared FS Bucket shows, on the local disk. H has sent 20 heartbeats that B does not see: B's view
    stops at an entry that looks stale. B is refused, and H keeps the lock."""
    bench.put("h", age=200)
    for age in range(20, 0, -1):
        bench.put("h", age=age)
    bench.view("b", [1])
    taken = bench.run("acquire", 90, who="b")
    assert taken.returncode == 3, f"b took the live lock of h on a stale view (code {taken.returncode})"
    assert bench.holds("h")


def test_a_machine_clock_far_ahead_never_makes_a_live_lease_look_stale(bench):
    """Ages are read on the volume's dates only: a machine whose clock is 1000 s ahead is refused a fresh lease."""
    bench.put("h", age=1)
    bench.flag("clock.b", "1000")
    assert bench.run("acquire", 90, who="b").returncode == 3
    assert bench.holds("h")


@pytest.mark.parametrize("action", ["acquire", "verify"])
def test_a_creation_made_but_answered_exists_is_recognised_by_its_mark(bench, action):
    """A request sent again by NFS: the creation is made, then answered "File exists". The entry carries this launch's
    mark: it is its own, and the lock is held."""
    if action == "verify":
        assert bench.run("acquire", 90, who="h").returncode == 0
    bench.flag("replay.h")
    done = bench.run(action, *([90] if action == "acquire" else []), who="h")
    assert not bench.has("replay.h"), f"`{action}` created nothing: the replayed request was never exercised"
    assert done.returncode == 0, f"`{action}` refused its own entry (code {done.returncode}): {done.stderr}"
    assert bench.holds("h")


def test_a_lock_folder_that_is_not_a_plain_folder_stops_the_acquisition_with_its_name(bench):
    """A file, or a link to a folder, in the place of the lock folder: code 6, the message names it, and nothing is
    created through the link."""
    elsewhere = bench.folder / "elsewhere"
    elsewhere.mkdir()
    for kind in ("file", "link"):
        if kind == "file":
            bench.lock.write_text("a\n")
        else:
            bench.lock.symlink_to(elsewhere)
        refused = bench.run("acquire", 90, who="b")
        assert refused.returncode == 6 and f"{bench.lock} is a file or a link, not a plain folder" in refused.stderr, \
            f"a {kind} in the place of the lock folder: code {refused.returncode}, {refused.stderr!r}"
        assert list(elsewhere.iterdir()) == [], f"entries were created through the {kind}"
        bench.lock.unlink()


# --- Section 8: the clean-up ---------------------------------------------------------------------------------------

def test_the_clean_up_removes_only_entries_far_behind_whose_successor_is_old(bench):
    """After a heartbeat, the holder removes entry k if k is not among the last 1000 entries and k+1 is older than
    300 s, on the volume's dates. Entry 1 stays. A machine clock far ahead changes nothing."""
    bench.plant(1, "h", 2000)
    for number in range(2, 1101):
        bench.plant(number, "h", 400 if number <= 50 else (100 if number < 1100 else 1))
    bench.flag("clock.h", "100000")
    assert bench.run("verify", who="h").returncode == 0
    assert bench.numbers() == [1] + list(range(50, 1102))


def test_a_jump_of_the_volume_clock_leaves_the_last_thousand_entries(bench):
    """The volume's clock jumps 400 s forward: every entry looks older than 300 s. The holder, whose expiry is
    longer than the jump, keeps the lock; its clean-up still leaves the last 1000 entries, and entry 1. At most 100
    entries go per heartbeat: the 200 here take two."""
    for number in range(1, 1201):
        bench.plant(number, "h", 400, expiry=3600)
    assert bench.run("verify", who="h").returncode == 0
    assert bench.numbers() == [1] + list(range(102, 1202))
    assert bench.run("verify", who="h").returncode == 0
    assert bench.numbers() == [1] + list(range(202, 1203))


def test_the_clean_up_goes_in_increasing_order_and_stops_at_the_first_failure(bench):
    """Removing entry 30 fails: entries 2 to 29 are gone, nothing above 30 is removed, and the log says so."""
    for number in range(1, 1101):
        bench.plant(number, "h", 400 if number < 1100 else 1)
    bench.flag("rmfail.30")
    checked = bench.run("verify", who="h")
    assert checked.returncode == 0 and "entry 30 of" in checked.stderr and "could not be removed" in checked.stderr
    assert bench.numbers() == [1] + list(range(30, 1102))


def test_an_entry_another_process_has_just_removed_is_passed_over_in_silence(bench):
    """The keeper and the watcher clean alike: entry 30 is gone by the time this one removes it. The clean-up goes
    on past it, says nothing, and stops at 100 removals."""
    for number in range(1, 1101):
        bench.plant(number, "h", 400 if number < 1100 else 1)
    bench.flag("rmgone.30")
    checked = bench.run("verify", who="h")
    assert checked.returncode == 0 and "could not be removed" not in checked.stderr, checked.stderr
    assert bench.numbers() == [1] + list(range(102, 1102))


def test_the_catch_up_after_a_long_pause_is_spread_over_several_heartbeats(bench):
    """1300 entries, all old but the last: one heartbeat removes 100, not the 300 allowed, so that it never outlasts
    the keeper's patience on a slow volume."""
    for number in range(1, 1301):
        bench.plant(number, "h", 400 if number < 1300 else 1)
    assert bench.run("verify", who="h").returncode == 0
    assert bench.numbers() == [1] + list(range(102, 1302))


def test_a_walk_from_a_view_younger_than_the_clean_up_recreates_nothing(bench):
    """Another process of the same launch (the watcher) lists the folder 30 s late: its view still shows entries that
    the keeper has removed since. Its heartbeat walks over its own entries to the end and recreates no removed
    number."""
    for number in range(1, 1101):
        bench.plant(number, "h", 400 if number < 1070 else 1100 - number)
    assert bench.run("verify", who="h").returncode == 0
    assert bench.numbers() == [1] + list(range(102, 1102))
    bench.view("h", [1] + list(range(102, 1071)))
    assert bench.run("verify", who="h").returncode == 0
    assert bench.numbers() == [1] + list(range(103, 1103)), "a removed number was created again"


# --- A number removed by the clean-up, and created again --------------------------------------------------------------

def test_a_frozen_holder_whose_next_number_was_removed_sees_the_loss(bench, keeper):
    """H's keeper lists the folder, then is frozen longer than the expiry plus 300 s, before its creation.
    Meanwhile C has taken the lock and gone far ahead, and the clean-up has removed H's next number: H's stale listing
    stops at its own entry, and its creations never meet C's entries. The server dates H's re-created entry 400 s after
    H's last one: the gap reaches the expiry, the lock is lost, the writer is killed."""
    assert bench.run("acquire", 90, who="h").returncode == 0
    process, writer = keeper("h", 90)
    freeze(process)
    last = bench.numbers()[-1]
    bench.view("h", [last])
    for number in range(last + 2000, last + 3003):
        bench.plant(number, "c", 350 if number < last + 2020 else 1)
    bench.flag("late.h", "400")
    os.kill(process.pid, signal.SIGCONT)
    assert dies_within(writer, WITHIN), "h re-created a removed number and believes it holds the lock beside c"
    assert process.wait(timeout=5) == 4
    assert bench.holds("c")
    # H's re-created entry has a gap after it: C's next clean-up goes past it, dating it by the next entry listed
    for number in range(2, last + 2):
        os.utime(bench.lock / str(number), (time.time() - 400,) * 2, follow_symlinks=False)
    assert bench.run("verify", who="c").returncode == 0
    assert bench.numbers() == [1] + list(range(last + 2004, last + 3004)), "the clean-up stopped at the re-created number"


def test_a_takeover_whose_read_entry_was_removed_meanwhile_is_refused(bench):
    """B reads entry 5, stale, and stops before creating 6. C takes the lock, goes more than 1000 entries
    further, and the clean-up removes 5, 6 and 7. B resumes: its creation of 6 succeeds, but its listing after the
    creation shows the lease further on. B is refused. Its entry 6 has a gap after it: C's next clean-up still goes
    past it."""
    bench.plant(1, "dead", 2000)
    bench.plant(5, "dead", 200)
    bench.flag("pause.b")
    taking = bench.start("acquire", 90, who="b")
    try:
        assert until(lambda: bench.has("reached.b")), "b never reached its creation"
        (bench.lock / "5").unlink()
        for number in range(8, 1011):
            bench.plant(number, "c", 350 if number < 20 else 1)
    finally:
        bench.flag("go.b")
    try:
        taking.communicate(timeout=20)
    finally:
        if taking.poll() is None:
            taking.kill()
            taking.wait()
    assert taking.returncode == 3, "b recreated a removed number and opened the storage beside c"
    assert bench.numbers()[:3] == [1, 6, 8]
    assert bench.run("verify", who="c").returncode == 0
    assert bench.numbers() == [1] + list(range(12, 1012)), "the clean-up stopped at the re-created number"


def test_a_takeover_paused_past_the_clean_up_over_entry_one_is_refused(bench):
    """The same over entry 1, which is never removed. B lists entry 1, stale, and stops before creating 2 (a frozen
    machine, a `hard` mount cut from its server) for longer than the clean-up's 300 s. C takes the lock, goes more than
    1000 entries further, and the clean-up removes 2. B resumes: its creation of 2 succeeds, entry 1 is still there,
    but its listing after the creation shows the lease further on. B is refused."""
    bench.plant(1, "dead", 2000)
    bench.flag("pause.b")
    taking = bench.start("acquire", 90, who="b")
    try:
        assert until(lambda: bench.has("reached.b")), "b never reached its creation"
        for number in range(3, 1011):
            bench.plant(number, "c", 350 if number < 20 else 1)
    finally:
        bench.flag("go.b")
    taking.communicate(timeout=20)
    assert taking.returncode == 3, "b re-created a removed number and opened the storage beside c"


@pytest.mark.parametrize("fault", ["empty", "failed"])
def test_an_empty_or_failed_listing_of_a_live_lease_creates_nothing(bench, fault):
    """B's listing comes back empty, or fails, while H holds the lock. B is refused and creates nothing: entry 1
    is never removed, so the server refuses its creation. A failed listing is refused before any creation (code 7: the
    volume refuses to read), and says so: it is not "another instance acquired this storage"."""
    bench.put("h", age=2000)
    bench.put("h", age=1)
    before = (bench.numbers(), bench.holder())
    if fault == "empty":
        bench.view("b", [])
    else:
        bench.flag("lsfail.b")
    taken = bench.run("acquire", 90, who="b")
    assert taken.returncode == (3 if fault == "empty" else 7), f"b took a live lock on a {fault} listing (code {taken.returncode})"
    assert (bench.numbers(), bench.holder()) == before
    if fault == "failed":
        assert "cannot be listed" in taken.stderr, taken.stderr


def test_a_keeper_whose_listings_fail_stops_its_writer_after_half_the_expiry(bench, keeper):
    """A heartbeat never starts from a listing that failed (from entry 1, say, walking up its own entries): the keeper
    counts it as a heartbeat missed, and stops its writer once half the expiry has passed (3 s here)."""
    assert bench.run("acquire", 6, who="h").returncode == 0
    process, writer = keeper("h", 6)
    bench.flag("lsfail.h")
    assert dies_within(writer, 3 + WITHIN), "the keeper went on sending heartbeats from listings that failed"


def test_a_heartbeat_after_its_own_release_takes_nothing_back(bench):
    """The launch releases the lock; a late heartbeat and a check of the same launch follow. The lock stays
    free, and another instance takes it at once. The check answers that the lock is no longer held (4), the heartbeat
    that it created nothing, so renewed nothing (10)."""
    assert bench.run("acquire", 90, who="a").returncode == 0
    assert bench.run("release", who="a").returncode == 0
    assert bench.run("heartbeat", who="a").returncode == 10
    checked = bench.run("verify", who="a")
    assert checked.returncode == 4 and "this launch has released the lock" in checked.stderr, checked.stderr
    assert bench.holder() == ("free", bench.mark("a"), "a"), f"the released lock is held again: {bench.holder()}"
    assert bench.run("acquire", 90, who="b").returncode == 0


def test_a_walk_that_meets_its_own_release_takes_nothing_back(bench):
    """The same, from a listing that does not show the release yet: the check's creation is refused by the `free`
    entry of its own launch. It stops there (4 for a check, 10 for a heartbeat) and creates nothing."""
    assert bench.run("acquire", 90, who="a").returncode == 0
    assert bench.run("release", who="a").returncode == 0
    bench.view("a", [1])
    assert bench.run("verify", who="a").returncode == 4
    assert bench.run("heartbeat", who="a").returncode == 10
    assert bench.numbers() == [1, 2] and bench.holder()[0] == "free"


@pytest.mark.parametrize("mark", [None, "1234.56789", "0123456789abcdef0123456789abcde;", "0123456789ABCDEF0123456789ABCDEF"])
def test_a_call_without_a_mark_of_128_random_bits_is_refused(bench, mark):
    """A launch takes an entry with its own mark for its own: this holds only with a mark unique to each launch, 32
    lowercase hexadecimal digits (128 bits), with no `;`. Anything else is refused (code 2), and nothing is created."""
    refused = bench.run("acquire", 90, who="a", mark=mark)
    assert refused.returncode == 2, (f"acquire with LOCK_MARK={mark!r}: code {refused.returncode}. Two launches with"
                                     " the same mark would take each other's entries for their own")
    assert not bench.lock.exists()


@pytest.mark.parametrize("fault", ["folder", "garbled"])
def test_a_creation_that_does_not_leave_the_exact_entry_is_refused(bench, fault):
    """A folder stands at the next number (`ln -sn` then creates the link inside it, and succeeds), or the
    volume stores another target. The entry read back is not the one written: refused."""
    bench.plant(1, "dead", 200)
    if fault == "folder":
        # b has not seen the folder yet: it decides on entry 1, then creates 2
        (bench.lock / "2").mkdir()
        bench.view("b", [1])
    else:
        bench.flag("garble.b")
    taken = bench.run("acquire", 90, who="b")
    assert taken.returncode == 3, f"b took the lock without its entry ({fault}): code {taken.returncode}"


def test_a_keeper_blocked_in_a_call_to_the_volume_stops_its_writer_after_half_the_expiry(bench, keeper):
    """On a `hard` mount whose server stops answering, a call to the volume blocks. The keeper must still
    stop its writer once half the expiry has passed without a heartbeat (3 s here)."""
    assert bench.run("acquire", 6, who="h").returncode == 0
    process, writer = keeper("h", 6)
    bench.flag("block.h")
    assert until(lambda: bench.has("blocked.h")), "the keeper made no call to the volume"
    assert dies_within(writer, 3 + WITHIN), "the keeper waits inside a blocked call to the volume, its writer still alive"


def test_a_check_that_cannot_reach_the_volume_answers_unknown(bench):
    """`verify` becomes a heartbeat with three answers: held (0), lost (4), unknown (1). Every call to the volume
    fails: unknown."""
    assert bench.run("acquire", 90, who="h").returncode == 0
    bench.flag("fail.h")
    checked = bench.run("verify", who="h")
    assert checked.returncode == 1, f"code {checked.returncode}: a check that cannot reach the volume is not \"held\""


# --- The other guards of the lease ----------------------------------------------------------------------------------

def test_the_longer_expiry_of_the_two_counts(bench):
    """The holder wrote an expiry of 600 s. A newcomer configured with 90 s finds its lease 200 s old: refused, as long
    as 600 s have not passed."""
    bench.put("h", age=200, expiry=600)
    refused = bench.run("acquire", 90, who="b")
    assert refused.returncode == 3 and "already opened by instance h" in refused.stderr, refused.stderr
    bench.age(401)
    assert bench.run("acquire", 90, who="b").returncode == 0


def test_an_unreadable_volume_clock_refuses_with_its_own_code(bench):
    """A held lease whose age cannot be measured, the volume's clock unreadable: code 5, and nothing is taken. The
    machine's clock never stands in for it."""
    bench.put("h", age=200)
    bench.flag("clockfail.b")
    taken = bench.run("acquire", 90, who="b")
    assert taken.returncode == 5, (taken.returncode, taken.stderr)
    assert bench.holds("h")


@pytest.mark.parametrize("target", ["v2;held;90;{mark};old", "v1;taken;90;{mark};old"])
def test_an_entry_of_an_unknown_format_is_never_taken(bench, target):
    """An entry this version does not read (another version, an unknown state, a damaged volume) is never judged
    stale, nor free: refused, and nothing is created."""
    bench.lock.mkdir()
    entry = bench.lock / "1"
    os.symlink(target.format(mark=bench.mark("old")), entry)
    when = time.time() - 2000
    os.utime(entry, (when, when), follow_symlinks=False)
    assert bench.run("acquire", 90, who="b").returncode == 3
    assert bench.numbers() == [1]


def test_a_heartbeat_whose_entry_does_not_hold_what_was_written_is_unknown(bench):
    """The same for a heartbeat: the volume keeps another target than the one written. The check answers "I do not
    know" (code 1), never "held"."""
    assert bench.run("acquire", 90, who="h").returncode == 0
    bench.flag("garble.h")
    assert bench.run("verify", who="h").returncode == 1


def test_a_heartbeat_passes_over_at_most_200_entries_of_its_own_launch(bench):
    """A heartbeat that starts far behind (a listing that stops at entry 1) passes over the entries of its own launch,
    200 at most, then answers "I do not know" (code 1), creating nothing. Only `ls` is faked (the stale listing): the
    200 creations, reads and dates of the walk go to the real commands, which a fake for each would make slow
    enough under load to reach the deadline of the call."""
    for number in range(1, 301):
        bench.plant(number, "h", 1)
    bench.view("h", [1])
    walked = bench.run("verify", who="h", only=("ls",))
    assert walked.returncode == 1 and "200 entries passed over" in walked.stderr, walked.stderr
    assert bench.numbers()[-1] == 300


def test_a_lost_lock_spares_a_writer_whose_start_time_is_not_the_one_recorded(bench, keeper):
    """The limit of the frozen keeper. While it was frozen, its writer ended and another process took its ID: the
    start time recorded beside the ID is no longer the process's. When the keeper sees the loss, it kills nothing, and
    says why. (The writer here is alive, its recorded start time made wrong: what a reused ID looks like.)"""
    assert bench.run("acquire", 90, who="h").returncode == 0
    process, writer = keeper("h", 90, start="another-start")
    freeze(process)
    bench.age(200)
    assert bench.run("acquire", 90, who="n").returncode == 0
    os.kill(process.pid, signal.SIGCONT)
    assert process.wait(timeout=10) == 4
    assert writer.poll() is None, "the keeper killed a process whose start time is not the one recorded"
    assert "not signalled" in process.stderr.read()



# --- Further guards of the lease ----------------------------------------------------------------------------------------

def test_a_listing_that_cannot_be_sorted_is_never_taken_for_no_entry(bench):
    """`sort` fails: the listing must fail, not come back empty. Empty, a keeper would create entry 1 again, meet the
    entry of the instance that held the lock before it, and kill its own writer for a loss that did not happen."""
    bench.plant(1, "before", 2000)
    bench.plant(2, "h", 1)
    bench.flag("sortfail.h")
    process = bench.start("keep", 1, 90, who="h")
    try:
        time.sleep(3)                      # three heartbeats that must not end the keeper: a silence that must last
        assert process.poll() is None, process.stderr.read()
    finally:
        process.kill()
        _, errors = process.communicate(timeout=10)
    assert "lock lost" not in errors and "cannot be listed" in errors, errors


def test_a_keeper_without_heartbeat_for_the_expiry_kills_a_writer_that_ignores_term(bench):
    """The listings fail (code 1, never 4): the keeper sends TERM after half the expiry, then KILL once the expiry
    less 3 s has passed since its last heartbeat that succeeded, as another instance may take the lease from then on.
    Here the expiry is 6 s, the writer ignores TERM: it must be dead within 4.5 s of the failure, which a KILL at the
    expiry itself (6 s after a heartbeat sent at most 1.1 s before the failure) cannot meet."""
    assert bench.run("acquire", 6, who="h").returncode == 0
    writer = subprocess.Popen(["bash", "-c", "trap '' TERM; while :; do sleep 0.1; done"])
    protected = bench.folder / "protected.h"
    protected.write_text(f"{writer.pid} {start_time(writer.pid)}\n")
    process = bench.start("keep", 1, 6, os.getpid(), protected, who="h")
    try:
        before = bench.heartbeat()
        assert until(lambda: bench.heartbeat() != before), "the keeper sent no heartbeat"
        bench.flag("lsfail.h")
        assert dies_within(writer, 4.5), "the expiry less 3 s passed without a heartbeat, and the writer still writes"
        assert process.wait(timeout=10) == 4, "the keeper did not end once nothing wrote any more"
    finally:
        for running in (writer, process):
            running.kill()
            running.wait(timeout=10)
    assert "the lease may pass to another instance" in process.stderr.read()


def test_the_keeper_dates_a_heartbeat_at_its_start_not_at_its_answer(bench):
    """A heartbeat that the volume holds 4 s, then lets through, says the lease was renewed when the heartbeat started:
    the server may have dated the entry at any moment in between, and a taker reads that date. The volume then fails
    for good. Expiry 14 s (patience 7 s, which the hold stays under): KILL at 11 s from the start of that heartbeat,
    6 to 8 s after its answer; dated at its answer, it would come 10 to 12 s after. The writer ignores TERM, and must
    be dead within 9 s of the answer."""
    assert bench.run("acquire", 14, who="h").returncode == 0
    writer = subprocess.Popen(["bash", "-c", "trap '' TERM; while :; do sleep 0.1; done"])
    protected = bench.folder / "protected.h"
    protected.write_text(f"{writer.pid} {start_time(writer.pid)}\n")
    process = bench.start("keep", 1, 14, os.getpid(), protected, who="h")
    try:
        before = bench.heartbeat()
        assert until(lambda: bench.heartbeat() != before), "the keeper sent no heartbeat"
        bench.flag("pause.h")
        assert until(lambda: bench.has("reached.h")), "no heartbeat reached the volume"
        held = bench.heartbeat()
        time.sleep(4)                      # the volume holds the heartbeat: the subject of the test
        bench.flag("go.h")
        assert until(lambda: bench.heartbeat() != held), "the held heartbeat never went through"
        bench.flag("lsfail.h")
        assert dies_within(writer, 9), "the KILL was counted from the answer of the heartbeat, not from its start"
        assert process.wait(timeout=10) == 4, "the keeper did not end once nothing wrote any more"
    finally:
        for running in (writer, process):
            running.kill()
            running.wait(timeout=10)
    assert "the lease may pass to another instance" in process.stderr.read()


def test_an_acquisition_the_volume_refuses_to_write_stops_with_its_own_code(bench):
    """A read-only, full or forbidden lock folder is not "another instance acquired this storage": code 7, the
    volume's own words in the message, nothing created."""
    bench.flag("lnfail.b")
    taken = bench.run("acquire", 90, who="b")
    assert taken.returncode == 7 and "Read-only file system" in taken.stderr, taken.stderr
    assert "another instance" not in taken.stderr and bench.numbers() == []


def test_an_entry_dated_after_the_volume_s_time_refuses_with_its_own_code(bench):
    bench.put("living", age=-600)
    taken = bench.run("acquire", 90, who="b")
    assert taken.returncode == 8 and "after the volume's time" in taken.stderr, taken.stderr
    assert bench.holds("living")


def test_an_acquisition_whose_last_listing_fails_removes_its_own_entry(bench):
    """The listing after the creation fails: nothing shows who holds the lock. The acquisition refuses, and removes
    its own entry, so that the storage does not stay closed until that entry expires."""
    bench.put("dead", age=200)
    bench.flag("lslater.b")
    taken = bench.run("acquire", 90, who="b")
    assert taken.returncode == 3 and "the entry is removed" in taken.stderr, taken.stderr
    assert bench.numbers() == [1]
    assert bench.run("acquire", 90, who="c").returncode == 0


@pytest.mark.parametrize("gap, code", [(89, 0), (90, 4)])
def test_a_heartbeat_exactly_one_expiry_after_the_last_is_a_loss(bench, gap, code):
    """The gap between this launch's last entry and the new one, on the volume's dates: below the expiry, the lease
    held; at the expiry, another instance could have taken it in between."""
    last = int(time.time()) - 1000
    bench.plant(1, "h", 0)
    os.utime(bench.lock / "1", (last, last), follow_symlinks=False)
    bench.flag("at.h", str(last + gap))
    assert bench.run("verify", who="h").returncode == code


def test_a_link_to_a_folder_in_the_place_of_the_next_number_is_never_followed(bench, tmp_path):
    """`ln -sn`: a link to a folder in the place of the next number refuses the creation. Without `-n`, `ln` would
    create the entry inside the folder it leads to, and take that for a heartbeat. The listing does not show the link
    yet (a stale view), so that the heartbeat does try to create that number."""
    bench.plant(1, "h", 1)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (bench.lock / "2").symlink_to(elsewhere)
    bench.view("h", [1])
    assert bench.run("verify", who="h").returncode == 1
    assert list(elsewhere.iterdir()) == [], "the heartbeat followed the link and wrote into another folder"

def test_the_keeper_kills_at_the_expiry_less_3_s_on_its_own_clock(bench):
    """The margin of the keeper's KILL, on a clock the test moves (`time.h`): expiry 10 s. The clock stands at 1000:
    the keeper sends one heartbeat, dated 1000 at its start, and no other while the clock does not move. The listings
    then fail. At 1006 the writer still lives (a KILL there would be a margin of 4 s); at 1007 it is killed. A margin
    of 2, 1 or 0 s would wait for 1008, 1009 or 1010, which never come: a taker that rounds the age down, a look every
    1.1 s and the clocks need the 3 s."""
    bench.flag("time.h", "1000")
    assert bench.run("acquire", 10, who="h").returncode == 0
    writer = subprocess.Popen(["bash", "-c", "trap '' TERM; while :; do sleep 0.1; done"])
    protected = bench.folder / "protected.h"
    protected.write_text(f"{writer.pid} {start_time(writer.pid)}\n")
    process = bench.start("keep", 1, 10, os.getpid(), protected, who="h")
    try:
        before = bench.heartbeat()
        assert until(lambda: bench.heartbeat() != before), "the keeper sent no heartbeat"
        bench.flag("lsfail.h")
        bench.flag("time.h", "1006")
        assert not dies_within(writer, 2.5), "killed 6 s after the last heartbeat: a margin of 4 s"
        bench.flag("time.h", "1007")
        assert dies_within(writer, 2.5), "still alive 7 s after the last heartbeat, with an expiry of 10 s"
    finally:
        for running in (writer, process):
            running.kill()
            running.wait(timeout=10)


def test_a_refusal_in_the_user_s_language_is_still_read_as_a_number_taken(bench):
    """`ln` gives its reasons in the user's language. The lock reads them with `LC_ALL=C`: "File exists" then means
    that another instance created the number first (code 3), and anything else a volume that refuses writes (code 7).
    Read in German, a number taken would stop the start as a broken volume. Here `b` lists an empty folder, creates
    entry 1 that `a` holds, and its `ln` would answer in German without `LC_ALL=C`."""
    bench.plant(1, "a", 1)
    bench.view("b", [])
    bench.flag("localized.b")
    taken = bench.run("acquire", 90, who="b")
    assert taken.returncode == 3 and "refuses to write" not in taken.stderr, taken.stderr
    assert bench.holds("a")


@pytest.mark.parametrize("how, expiry, code", [("half the expiry", 6, 4), ("stop order", 90, 0)])
def test_a_keeper_that_stops_leaves_no_heartbeat_behind(bench, how, expiry, code):
    """A keeper without a protected processes file that goes half the expiry without a heartbeat exits (code 4); one
    that receives the stop order (USR1) exits (code 0). The heartbeat it had under way, blocked in a call to the
    volume, is killed with it: once the volume answers again, it would otherwise create an entry for an instance that
    has stopped, and close the storage until that entry expires."""
    assert bench.run("acquire", expiry, who="h").returncode == 0
    process = bench.start("keep", 1, expiry, who="h")
    try:
        before = bench.heartbeat()
        assert until(lambda: bench.heartbeat() != before), "the keeper sent no heartbeat"
        bench.flag("blockls.h")
        assert until(lambda: bench.has("blocked.h")), "no heartbeat reached the volume"
        last = bench.heartbeat()
        if how == "stop order":
            process.send_signal(signal.SIGUSR1)
        assert process.wait(timeout=10) == code, f"the keeper did not stop on {how}"
        bench.flag("unblock")
        assert not until(lambda: bench.heartbeat() != last, 3), "a heartbeat of the stopped keeper created an entry"
    finally:
        if process.poll() is None:
            process.kill()
        process.communicate(timeout=10)


def test_a_log_nobody_reads_never_holds_back_the_stop_order_nor_the_kill(bench, tmp_path):
    """The keeper sends TERM, then says why: its error output may be a pipe nobody reads any more, full, where a write
    blocks. No message may stand between a signal and the next one: the KILL at the expiry less 3 s must still go out.
    Here the pipe is full from the start, the listings fail, and the writer ignores TERM. Expiry 10 s: TERM at 5 s,
    KILL at 7 s, each within a look of about 1.1 s; the writer must have its TERM, then be dead within 10 s."""
    assert bench.run("acquire", 10, who="h").returncode == 0
    termed = tmp_path / "termed"
    writer = subprocess.Popen(["bash", "-c", f"trap ': > {termed}' TERM; while :; do sleep 0.1; done"])
    protected = bench.folder / "protected.h"
    protected.write_text(f"{writer.pid} {start_time(writer.pid)}\n")
    read_end, write_end = os.pipe()
    os.set_blocking(write_end, False)
    try:
        while True:
            os.write(write_end, b"x" * 4096)
    except BlockingIOError:
        pass
    os.set_blocking(write_end, True)
    bench.flag("lsfail.h")
    process = subprocess.Popen(bench.command("keep", (1, 10, os.getpid(), protected)), env=bench.env("h", True),
                               stdout=subprocess.DEVNULL, stderr=write_end)
    os.close(write_end)
    try:
        assert dies_within(writer, 10), "the KILL waited for a log that nobody reads"
        assert termed.exists(), "the writer was killed without its TERM first"
    finally:
        for running in (writer, process):
            running.kill()
            running.wait(timeout=10)
        os.close(read_end)


def test_a_read_only_volume_over_a_stale_lease_stops_with_its_own_code(bench):
    """A read-only volume whose last entry is `held` and stale (its holder killed outright): the acquisition creates
    its clock probe first, and the volume refuses it. Code 7 with the volume's words, as for a refused entry, never
    code 5 (a volume's clock that cannot be read, tried again for two minutes)."""
    bench.put("dead", age=200)
    bench.flag("lnfail.b")
    taken = bench.run("acquire", 90, who="b")
    assert taken.returncode == 7 and "Read-only file system" in taken.stderr, taken.stderr
    assert bench.holder()[2] == "dead" and bench.numbers() == [1]


def test_a_lock_folder_whose_parent_cannot_be_created_stops_with_its_own_code(bench):
    """The folder that holds the lock folder cannot be created (here a file stands in its place): code 7, the
    volume's words in the message, at once."""
    (bench.folder / "file").write_text("")
    taken = subprocess.run(["bash", str(SCRIPT), "acquire", str(bench.folder / "file" / "v0" / "instance.lock"), "90"],
                           env=bench.env("b", True), capture_output=True, text=True, timeout=20)
    assert taken.returncode == 7 and "cannot be created" in taken.stderr, taken.stderr


@pytest.mark.parametrize("fault", ["not a number", "missing"])
def test_a_clock_that_cannot_be_read_stops_the_keeper_and_never_switches_clocks(bench, fault):
    """The keeper's clock (`time.h` here, /proc/uptime on Linux) cannot be read, once. Falling back on the machine's
    time would mix two clocks that do not count from the same origin (about 10^5 s against 1.8 x 10^9 s): a healthy
    GreyCat killed at once, or a keeper silenced for the rest of the launch. The keeper stops instead (code 9), says
    why, and what writes gets TERM; the start script's watcher then sees the keeper gone."""
    bench.flag("time.h", "1000")
    assert bench.run("acquire", 90, who="h").returncode == 0
    writer = subprocess.Popen(["sleep", "60"])
    protected = bench.folder / "protected.h"
    protected.write_text(f"{writer.pid} {start_time(writer.pid)}\n")
    process = bench.start("keep", 1, 90, os.getpid(), protected, who="h")
    try:
        before = bench.heartbeat()
        assert until(lambda: bench.heartbeat() != before), "the keeper sent no heartbeat"
        if fault == "missing":
            (bench.fakes / "time.h").unlink()
        else:
            bench.flag("time.h", "soon")
        assert process.wait(timeout=10) == 9, "the keeper went on without its clock"
        assert dies_within(writer, 3), "the writer did not get TERM"
    finally:
        for running in (writer, process):
            running.kill()
            running.wait(timeout=10)
    assert "cannot be read: the lock keeper stops (code 9)" in process.stderr.read()


def test_the_keeper_records_its_heartbeats_for_the_start_script(bench):
    """The keeper writes the start of each heartbeat that succeeds into the renewal file it shares with the start
    script (`gcdata.renewed.<mark>`), on the same clock. The watcher of a restore, started after a download of twenty
    minutes, reads that date: finding the acquisition's instead, it would kill the restore at its first failed check,
    while the keeper renewed the lease every second."""
    bench.flag("time.h", "1000")
    renewed = bench.folder / "renewed.h"
    renewed.write_text("1000\n")
    protected = bench.folder / "protected.h"
    protected.write_text("")
    assert bench.run("acquire", 90, who="h").returncode == 0
    process = bench.start("keep", 1, 90, os.getpid(), protected, renewed, who="h")
    try:
        before = bench.heartbeat()
        assert until(lambda: bench.heartbeat() != before), "the keeper sent no heartbeat"
        bench.flag("time.h", "1010")
        assert until(lambda: renewed.read_text().strip() == "1010"), f"renewal file: {renewed.read_text()!r}"
        assert process.poll() is None
    finally:
        process.kill()
        process.wait(timeout=10)


def test_a_keeper_whose_heartbeats_block_counts_from_those_of_the_start_script(bench):
    """The keeper's heartbeat stays blocked in a call to the volume while those of the start script's watcher succeed
    and write their dates into the renewal file: the lease is renewed, and the keeper stops nothing. Once those dates
    stop, it sends TERM at half the expiry, counted from the last of them. Expiry 6 s, on a clock the test moves."""
    bench.flag("time.h", "1000")
    renewed = bench.folder / "renewed.h"
    renewed.write_text("1000\n")
    assert bench.run("acquire", 6, who="h").returncode == 0
    writer = subprocess.Popen(["sleep", "60"])
    protected = bench.folder / "protected.h"
    protected.write_text(f"{writer.pid} {start_time(writer.pid)}\n")
    process = bench.start("keep", 1, 6, os.getpid(), protected, renewed, who="h")
    try:
        before = bench.heartbeat()
        assert until(lambda: bench.heartbeat() != before), "the keeper sent no heartbeat"
        bench.flag("blockls.h")
        bench.flag("time.h", "1001")
        assert until(lambda: bench.has("blocked.h")), "no heartbeat reached the volume"
        for now in range(1002, 1011):
            renewed.write_text(f"{now}\n")
            bench.flag("time.h", str(now))
            time.sleep(0.3)
        assert writer.poll() is None and process.poll() is None, "stopped although the watcher's heartbeats succeed"
        bench.flag("time.h", "1013")
        assert dies_within(writer, 3), "no TERM at half the expiry after the watcher's last heartbeat"
    finally:
        bench.flag("unblock")
        for running in (writer, process):
            running.kill()
            running.wait(timeout=10)


@pytest.mark.parametrize("acquired, started", [(990, 1000), (0, 3)], ids=["10 s before", "at uptime 0"])
def test_a_keeper_started_late_counts_from_the_acquisition(bench, acquired, started):
    """The keeper counts from the acquisition, written by the start script in the renewal file before the keeper
    starts, not from its own start: a start script held in between (a slow volume, a frozen machine) must not delay
    the TERM and the KILL by as much. The clock stands still, the listings fail, the expiry is 10 s: TERM at 5 s from
    the acquisition. Acquired at 990, the keeper starting at 1000 sends it at once. Acquired at 0 (the first second of
    a fresh machine's uptime, a date like any other), the keeper starting at 3 sends nothing, then sends it once the
    clock reads 5: counted from its own start, it would wait for 8."""
    bench.flag("time.h", str(started))
    renewed = bench.folder / "renewed.h"
    renewed.write_text(f"{acquired}\n")
    assert bench.run("acquire", 10, who="h").returncode == 0
    writer = subprocess.Popen(["sleep", "60"])
    protected = bench.folder / "protected.h"
    protected.write_text(f"{writer.pid} {start_time(writer.pid)}\n")
    bench.flag("lsfail.h")
    process = bench.start("keep", 1, 10, os.getpid(), protected, renewed, who="h")
    try:
        if started - acquired < 5:
            assert not dies_within(writer, 2), "TERM before half the expiry from the acquisition"
            bench.flag("time.h", str(acquired + 5))
        assert dies_within(writer, 3), "the keeper counted from its own start, not from the acquisition"
    finally:
        for running in (writer, process):
            running.kill()
            running.wait(timeout=10)


@pytest.mark.skipif(not os.path.isdir("/proc/self/fd"), reason="the test serves the keeper's clock and sees, in /proc, when "
                    "the keeper has closed it again (Linux)")
def test_a_renewal_recorded_between_two_reads_of_the_keeper_never_looks_ahead_of_its_clock(bench):
    """The watcher records its heartbeats in the renewal file while the keeper reads that file and its clock. Were the
    keeper to read its clock first, a heartbeat recorded just after, in the next second, would look dated after the
    clock's time: counted as no heartbeat (a clock set back), it would stop a healthy GreyCat, TERM and KILL in the same
    round. The keeper reads the file first, as `unrenewed` does. Here the clock is a pipe that the test serves: before
    each read is answered, the test records a renewal dated one second later, then moves the clock on by one second.
    For 4 s, the writer must live on.
    Each value goes to a read of its own. A reader still in its `open` of the pipe, woken but not yet run again (the
    load), already counts as a reader: a next value served then would pile up in the pipe behind the first, for a read
    that takes only the first, while the renewal file ran ahead of the clock that the keeper reads next, a clock set
    back made by the test itself. So the test waits for the value to be read (nothing left in the pipe), then for the
    keeper to close the pipe again, before it serves the next one. Each wait has a deadline and fails clearly; the
    serving thread's failures and the number of values it served are checked at the end: a clock no longer served
    (the keeper blocked in its first read, the writer left alone) fails the test instead of passing it.
    The wait for the value to be read polls every 1 ms (a call on the pipe), the wait in /proc every 20 ms: the test
    must close its end as soon as the value is read, or the keeper's next `open` joins that end and its read finds the
    end of the pipe instead of a value, a clock that cannot be read, and the
    keeper stops."""
    clock = bench.fakes / "time.h"
    os.mkfifo(clock)
    renewed = bench.folder / "renewed.h"
    renewed.write_text("1000\n")
    done = threading.Event()
    served = []
    failures = []

    def awaiting(condition, what, every):
        """Waits, polling every `every` seconds, until the condition holds or the test ends; fails clearly at the
        deadline."""
        end = time.monotonic() + bounded(10)
        while not condition() and not done.is_set():
            if time.monotonic() > end:
                raise AssertionError(f"the keeper did not {what} within {bounded(10)} s")
            time.sleep(every)

    def holds_the_clock(pid, path=os.path.realpath(clock)):
        """Whether the keeper still has the clock's pipe open (its read done, its close not yet)."""
        try:
            descriptors = os.listdir(f"/proc/{pid}/fd")
        except FileNotFoundError:
            return False
        except OSError as error:
            raise AssertionError(f"the descriptors of the keeper cannot be read in /proc: {error}") from error
        for descriptor in descriptors:
            try:
                if os.readlink(f"/proc/{pid}/fd/{descriptor}") == path:
                    return True
            except FileNotFoundError:
                pass
            except OSError as error:
                raise AssertionError(f"a descriptor of the keeper cannot be read in /proc: {error}") from error
        return False

    def unread(pipe):
        """The bytes written to the pipe and not read yet."""
        return struct.unpack("i", fcntl.ioctl(pipe.fileno(), termios.FIONREAD, b"\0\0\0\0"))[0]

    def serve(pid):
        now = 1000
        try:
            while not done.is_set():
                awaiting(lambda: not holds_the_clock(pid), "close its clock", 0.02)
                try:
                    with open(clock, "w") as reading:      # waits for the keeper to read its clock
                        (bench.folder / "renewed.new").write_text(f"{now + 1}\n")
                        os.replace(bench.folder / "renewed.new", renewed)
                        reading.write(f"{now}\n")
                        reading.flush()
                        awaiting(lambda: unread(reading) == 0, "read its clock", 0.001)
                        if not done.is_set():
                            served.append(now)
                except BrokenPipeError:                    # the reader has gone: the end of the test
                    pass
                now += 1
        except BaseException as error:                     # reported by the test, once it ends
            if not done.is_set():
                failures.append(error)

    assert bench.run("acquire", 90, who="h").returncode == 0
    writer = subprocess.Popen(["sleep", "60"])
    protected = bench.folder / "protected.h"
    protected.write_text(f"{writer.pid} {start_time(writer.pid)}\n")
    process = bench.start("keep", 1, 90, os.getpid(), protected, renewed, who="h")
    server = threading.Thread(target=serve, args=(process.pid,), daemon=True)
    server.start()
    try:
        assert not dies_within(writer, 4), "a renewal recorded between the keeper's two reads stopped the writer"
        assert process.poll() is None, process.stderr.read()
    finally:
        done.set()
        for running in (writer, process):
            running.kill()
            running.wait(timeout=10)
        # a serve waiting for a reader is let go; the release reader stays open until the serve has ended
        release = os.open(clock, os.O_RDONLY | os.O_NONBLOCK)
        server.join(timeout=10)
        os.close(release)
    assert not server.is_alive(), "the thread serving the clock did not end"
    assert not failures, f"the thread serving the clock failed: {failures[0]!r}"
    assert len(served) >= 3, f"the keeper read its clock only {len(served)} times in 4 s: the clock was not served"


def test_a_clock_set_back_counts_as_no_heartbeat(bench):
    """Where the machine's time stands in for the forward-only clock (macOS), it can go back. The last heartbeat then
    looks dated in the future: waiting for the clock to catch up would silence the keeper for as long, writers alive
    past the expiry. Such a date counts as no heartbeat at all. Here the clock goes back from 1000 to 900 while the
    listings fail: the writer, which dies of TERM, gets it at once."""
    bench.flag("time.h", "1000")
    renewed = bench.folder / "renewed.h"
    renewed.write_text("1000\n")
    assert bench.run("acquire", 10, who="h").returncode == 0
    writer = subprocess.Popen(["sleep", "60"])
    protected = bench.folder / "protected.h"
    protected.write_text(f"{writer.pid} {start_time(writer.pid)}\n")
    process = bench.start("keep", 1, 10, os.getpid(), protected, renewed, who="h")
    try:
        before = bench.heartbeat()
        assert until(lambda: bench.heartbeat() != before), "the keeper sent no heartbeat"
        bench.flag("lsfail.h")
        bench.flag("time.h", "900")
        assert dies_within(writer, 3), "a heartbeat dated after the clock's time held the TERM back"
    finally:
        for running in (writer, process):
            running.kill()
            running.wait(timeout=10)


def test_a_heartbeat_never_blocks_on_a_full_pipe_before_answering_that_the_lock_is_lost(bench):
    """Nobody reads the keeper's output: the pipe is full. The heartbeat that finds the lease passed to another
    instance says so before it answers 4. Written straight to that output, its message would block it, the keeper would
    wait for its answer for half the expiry, and the writer would go on beside the other instance. Its messages go to
    a file beside the protected processes file, relayed afterwards: the answer comes, and the writer gets KILL."""
    assert bench.run("acquire", 90, who="h").returncode == 0
    writer = subprocess.Popen(["sleep", "60"])
    protected = bench.folder / "protected.h"
    protected.write_text(f"{writer.pid} {start_time(writer.pid)}\n")
    read_end, write_end = os.pipe()
    os.set_blocking(write_end, False)
    try:
        while True:
            os.write(write_end, b"x" * 4096)
    except BlockingIOError:
        pass
    os.set_blocking(write_end, True)
    process = subprocess.Popen(bench.command("keep", (1, 90, os.getpid(), protected)), env=bench.env("h", True),
                               stdout=subprocess.DEVNULL, stderr=write_end, start_new_session=True)
    os.close(write_end)
    try:
        bench.put("o", 0)
        assert dies_within(writer, 10), "a heartbeat blocked on the full pipe: the writer lives on beside instance o"
    finally:
        writer.kill()
        writer.wait(timeout=10)
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait(timeout=10)
        os.close(read_end)


def test_a_full_pipe_never_piles_up_the_keeper_s_messages(bench):
    """Every heartbeat fails and says so, and nobody reads the keeper's output: the pipe is full. Each message is
    written by a process of its own, which blocks; one at a time, the others dropped. Unbounded, a keeper that goes on
    (the processes it protects unknown, a launcher alive) would leave one more blocked process at every heartbeat.
    After 8 heartbeats, the keeper's process group holds a few processes, never one per heartbeat."""
    assert bench.run("acquire", 90, who="h").returncode == 0
    protected = bench.folder / "protected.h"
    protected.write_text("")
    read_end, write_end = os.pipe()
    os.set_blocking(write_end, False)
    try:
        while True:
            os.write(write_end, b"x" * 4096)
    except BlockingIOError:
        pass
    os.set_blocking(write_end, True)
    bench.flag("lsfail.h")
    process = subprocess.Popen(bench.command("keep", (1, 90, os.getpid(), protected)), env=bench.env("h", True),
                               stdout=subprocess.DEVNULL, stderr=write_end, start_new_session=True)
    os.close(write_end)
    try:
        time.sleep(8)                      # eight heartbeats that fail, each with its message: the subject of the test
        listing = subprocess.run(["ps", "-axo", "pgid=,pid="], capture_output=True, text=True, timeout=10).stdout
        group = [line for line in listing.splitlines() if line.split() and int(line.split()[0]) == process.pid]
        assert process.poll() is None, "the keeper stopped"
        # with the messages unbounded, the group would hold one process per failed heartbeat
        assert len(group) <= 6, f"{len(group)} processes in the keeper's group after 8 failed heartbeats"
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait(timeout=10)
        os.close(read_end)

