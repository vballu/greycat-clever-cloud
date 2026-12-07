"""The lock and the start script: the protected processes file, killed watchers and a jumping clock.
With the fake GreyCat of the other lock suites. A deleted protected processes file does not make the lock be released
too early. Watchers killed during maintenance do not let another instance in. A killed launcher whose exit status
nobody collects does not keep the lock. A start stopped just after the acquisition releases the lease. A clock
set forward does not stop a healthy instance, and a clock set back does not hide a takeover.
No test depends on the machine's speed: the waits are generous bounds, and the expiries are short."""
import os
import re
import signal
import subprocess
import time

import pytest

from test_run_lock_maintenance import app, deaf, launches, lock, protected_numbers, start, started, stop, wait_for  # noqa: F401
from test_run_lock_volume_failures import alive, slow_stop
from test_run_lock_races import group_members
from test_run_lock_kill_matrix import age, frozen, greycat_pid, kill_all, trio, watchers
import test_run_bounded_stop as gated
from test_run import answers, free_port, wait_or_fail
from conftest import bounded, heartbeat_seen, holder, lease, protected, put_lease, released

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # the launcher folder


def running(pid):
    """True while the process is running: a finished process whose exit status nobody has collected ("Z") is no
    longer running."""
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(state) and not state.startswith("Z")


def protected_file(app):
    """The protected processes file, in the server folder, under the launch's name. The test deletes it there: even
    deleted, the lock must hold."""
    found = sorted(app.glob("gcdata.protected.*"))
    return [p for p in found if not p.name.endswith((".stop", ".new", ".said"))]


def kill_pids(pids):
    for pid in pids:
        for number in (signal.SIGCONT, signal.SIGKILL):
            try:
                os.kill(int(pid), number)
            except (ProcessLookupError, PermissionError):
                pass


# --- the protected processes file deleted, then the launcher killed outright -------------------------------------

# GreyCat takes 12 s to finish, and the test follows the lease for up to 30 s while a second instance waits:
# these durations are what the test is about
@pytest.mark.timeout(90)
def test_the_lock_is_kept_while_greycat_ends_when_the_protected_file_was_cleaned_and_the_launcher_killed(app):
    """The file in which the launcher records what writes to the storage can be deleted on a long-running instance (an
    age-based clean-up). The launcher is then killed outright (out-of-memory killer). The keeper must not conclude that
    nothing writes any more and release the lock with GreyCat alive: another instance would get in while GreyCat
    finishes writing. The lock stays held until GreyCat ends."""
    (app / "tmp").mkdir()
    slow_stop(app, 12)
    first = start(app, "a", GC_LOCK_EXPIRY_SECONDS="6", GC_LOCK_HEARTBEAT_SECONDS="1", TMPDIR=str(app / "tmp"))
    second, pid = None, None
    try:
        pid = greycat_pid(app)
        assert wait_for(lambda: group_members(first.pid, "lock.sh keep") and watchers(first) and protected_file(app), 20)
        for path in protected_file(app):
            path.unlink()                    # the /tmp clean-up
        # the keeper has done at least one full round without the file, launcher alive: two heartbeats after the
        # deletion
        assert heartbeat_seen(lock(app), times=2), "the keeper did not send a heartbeat"
        os.kill(first.pid, signal.SIGKILL)   # the launcher killed outright
        first.wait(timeout=10)
        seen = []
        deadline = time.time() + bounded(30)
        while time.time() < deadline:
            # read before GreyCat's liveness: a release seen here happened while GreyCat was still alive, even if
            # GreyCat ends and the keeper releases between the two reads
            held = not released(lock(app))
            if not running(pid):
                break
            seen.append(held)
            if not held and second is None:
                second = start(app, "b", GC_LOCK_EXPIRY_SECONDS="6", GC_LOCK_HEARTBEAT_SECONDS="1", TMPDIR=str(app / "tmp"))
            time.sleep(0.25)
        both = len(started(app, "serve")) == 2 and not any(line.startswith("serve end") for line in launches(app)[:launches(app).index(started(app, "serve")[1])])
        print("lock held while GreyCat ended:", seen.count(True), "reads out of", len(seen), "; launches:", launches(app))
        assert all(seen), "the lock was released while GreyCat was still writing"
        assert not both
    finally:
        kill_pids(group_members(first.pid, "") + ([pid] if pid else []))
        kill_all(first, pid, second)


# --- both watchers killed during maintenance ----------------------------------------------------------------------

# the maintenance lasts 40 s (DEFRAG_DURATION_SECONDS), and the test waits for its end, or for another instance to get
# in, for up to 60 s: these durations are what the test is about
@pytest.mark.timeout(120)
def test_keeper_and_watcher_killed_during_a_maintenance_do_not_let_another_instance_in(app):
    """Death table, the row "two killed: the third stops whatever writes". It holds for GreyCat (run.sh's final loop).
    During maintenance (compaction, restore: hours on a large storage), the launcher waits for the command to end
    (`wait` in `guarded`) and watches neither the keeper nor the watcher: with both killed, nobody sends heartbeats or
    stops the maintenance any more. The lease expires, and another instance takes the storage and starts GreyCat
    alongside the compaction."""
    # GC_STOP_TIMEOUT_SECONDS is set above the compaction's duration. Without it, the rescue heartbeat's bound, three
    # expiries or 18 s here, kills the deaf compaction before it ends, just as it kills a GreyCat that does not finish:
    # the second instance then gets in after a killed compaction, which the test cannot tell apart from a compaction
    # under way.
    first = start(app, "a", GC_MAINTENANCE="defrag", DEAF="1", DEFRAG_DURATION_SECONDS="40", GC_LOCK_EXPIRY_SECONDS="6", GC_LOCK_HEARTBEAT_SECONDS="1",
                  GC_STOP_TIMEOUT_SECONDS="90")
    second = None
    try:
        assert wait_for(lambda: started(app, "defrag"))
        assert wait_for(lambda: group_members(first.pid, "lock.sh keep") and watchers(first), 20)
        assert heartbeat_seen(lock(app)), "the keeper did not send a heartbeat"
        targets = [int(p) for p in group_members(first.pid, "lock.sh keep")] + watchers(first)
        for target in targets:
            os.kill(target, signal.SIGKILL)
        second = start(app, "b", GC_LOCK_EXPIRY_SECONDS="6", GC_LOCK_HEARTBEAT_SECONDS="1")
        entered = wait_for(lambda: started(app, "serve") or any(line.startswith("defrag end") for line in launches(app)), 60)
        lines = launches(app)
        print("launches:", lines, "; launcher of a alive:", first.poll() is None)
        serve = [i for i, line in enumerate(lines) if line.startswith("serve begin")]
        end = [i for i, line in enumerate(lines) if line.startswith("defrag end")]
        assert entered
        assert not serve or (end and end[0] < serve[0]), "another instance's GreyCat started during this one's compaction"
    finally:
        kill_pids(group_members(first.pid, ""))
        kill_all(first, None, second)


# the deaf compaction lasts 20 s, and the test waits for its end, or for another instance to get in, for up to 60 s
@pytest.mark.timeout(90)
def test_a_maintenance_run_killed_outright_does_not_let_another_instance_in_while_its_greycat_writes(app):
    """The compaction runs in a subshell of its own (`in_folder`), whose child is GreyCat. Killed outright, that
    subshell would leave GreyCat writing with nobody waiting for it: a launcher that saw the run end and released the
    lock would let another instance start alongside the compaction. GreyCat is recorded as writing too, and the
    launcher stops it, within the stop bound, before anything else goes on. The compaction here is deaf to TERM and
    lasts 20 s."""
    first = start(app, "a", GC_MAINTENANCE="defrag", DEAF="1", DEFRAG_DURATION_SECONDS="20", GC_LOCK_EXPIRY_SECONDS="6",
                  GC_LOCK_HEARTBEAT_SECONDS="1", GC_STOP_TIMEOUT_SECONDS="90")
    second = None
    try:
        assert wait_for(lambda: any(line.startswith("defrag deaf") for line in launches(app)), 20)
        runs = []

        def the_run():
            writing = {word for path in protected_file(app) for word in path.read_text().split()}
            runs[:] = [int(pid) for pid in group_members(first.pid, "scripts/run.sh") if pid in writing]
            return runs

        assert wait_for(the_run, 20), "the maintenance run is not recorded as writing"
        os.kill(runs[0], signal.SIGKILL)
        second = start(app, "b", GC_LOCK_EXPIRY_SECONDS="6", GC_LOCK_HEARTBEAT_SECONDS="1")
        assert wait_for(lambda: started(app, "serve") or any(line.startswith("defrag end") for line in launches(app)), 60)
        lines = launches(app)
        serve = [i for i, line in enumerate(lines) if line.startswith("serve begin")]
        end = [i for i, line in enumerate(lines) if line.startswith("defrag end")]
        assert not serve or (end and end[0] < serve[0]), f"another instance's GreyCat started during the compaction: {lines}"
    finally:
        kill_pids(group_members(first.pid, ""))
        kill_all(first, None, second)


# --- the GreyCat of a maintenance run killed outright ------------------------------------------------------------

# The fake GreyCat of these tests records its process ID, and whether it was already in the protected processes file
# when it started. `restore` lasts RESTORE_DURATION_SECONDS and writes "restore end" once it has finished.
RECORDED = """
if [ "$1" = "defrag" ] || [ "$1" = "restore" ]; then
  echo $$ > "$here/$1.pid"
  if cat "$here"/gcdata.protected.* 2>/dev/null | grep -q "^$$ "; then echo yes > "$here/recorded"; else echo no > "$here/recorded"; fi
fi
if [ "$1" = "restore" ]; then
  sleep "${RESTORE_DURATION_SECONDS:-30}"
  echo "restore end $(date +%s)" >> "$here/launches.txt"
  exit 0
fi
"""


def recorded_greycat(app):
    """The lock suites' fake GreyCat, with RECORDED inserted after its first line of launches.txt."""
    fake = app / "bin" / "greycat"
    first_line = 'echo "$1 begin $(date +%s)" >> "$here/launches.txt"\n'
    assert first_line in fake.read_text()
    fake.write_text(fake.read_text().replace(first_line, first_line + RECORDED, 1))


def written_pid(app, what, first):
    """The process ID the fake GreyCat recorded for `what` (defrag, restore), once it is there. If it never starts, the
    failure says what the launcher wrote, when it has already exited."""
    path = app / f"{what}.pid"
    if not wait_for(lambda: path.exists() and path.read_text().strip(), 20):
        said = first.stderr.read() if first.poll() is not None else "(the launcher is still running)"
        raise AssertionError(f"the fake greycat {what} did not start: {said}")
    return int(path.read_text())


def maintenance_run(app, first):
    """The maintenance run (`in_folder`, a subshell of the launcher), as recorded among the processes that write."""
    runs = []

    def found():
        writing = {word for path in protected_file(app) for word in path.read_text().split()}
        runs[:] = [int(pid) for pid in group_members(first.pid, "scripts/run.sh") if pid in writing]
        return runs
    assert wait_for(found, 20), "the maintenance run is not recorded as writing"
    assert len(runs) == 1, runs
    return runs[0]


def went_round(parent):
    """The loop of `parent` (the launcher in `guarded`, or a watcher) has gone round once more, from now: it reads the
    protected processes file at the top of each round, then waits a second in a `sleep 1` of its own. A new `sleep 1`
    child, after the one seen first, means a read since then. Returns false at the deadline."""
    def sleeps():
        table = subprocess.run(["ps", "-ax", "-o", "pid=,ppid=,command="], capture_output=True, text=True).stdout
        return {fields[0] for fields in (line.split(None, 2) for line in table.splitlines())
                if len(fields) == 3 and fields[1] == str(parent) and fields[2].strip() == "sleep 1"}
    seen = set()
    if not wait_for(lambda: seen.update(sleeps()) or seen, 10):
        return False
    return wait_for(lambda: bool(sleeps() - seen), 10)


@pytest.mark.parametrize("shell", ["bash on the PATH", "/bin/bash"])
def test_a_maintenance_greycat_finds_its_own_id_recorded_when_it_starts(app, tmp_path, shell):
    """The child of `in_folder` records its ID, then becomes GreyCat: the fake
    GreyCat finds its ID in the protected processes file at its first line. This test does not tell that order from
    a record just after the start (which also comes before the fake GreyCat's first line): the guard
    reads the order in run.sh (tests/test_guard.py). It also runs the maintenance under /bin/bash, which is bash 3.2
    on macOS: the child's ID does not come from a variable that bash 3.2 lacks."""
    recorded_greycat(app)
    path = os.environ["PATH"]
    if shell == "/bin/bash":
        folder = tmp_path / "system-bash"
        folder.mkdir()
        (folder / "bash").symlink_to("/bin/bash")
        path = f"{folder}:{path}"
    first = start(app, "a", PATH=path, GC_MAINTENANCE="defrag", DEFRAG_DURATION_SECONDS="1", GC_LOCK_EXPIRY_SECONDS="6",
                  GC_LOCK_HEARTBEAT_SECONDS="1")
    try:
        written_pid(app, "defrag", first)
        assert wait_for(lambda: (app / "recorded").exists() and (app / "recorded").read_text().strip(), 10)
        assert (app / "recorded").read_text().strip() == "yes", "GreyCat started before its ID was recorded"
        # the short compaction ends, and the launcher goes on to serve: the maintenance worked under this bash
        assert wait_for(lambda: started(app, "serve"), 20), f"no GreyCat served after the compaction under {shell}"
    finally:
        kill_pids(group_members(first.pid, ""))
        kill_all(first)


# the deaf compaction would last 60 s; the stop bound is 3 s, and the test waits up to 20 s for the kill
@pytest.mark.timeout(60)
@pytest.mark.parametrize("protected", ["kept", "removed by another instance"])
def test_a_deaf_greycat_left_by_a_killed_maintenance_run_is_killed_at_the_stop_bound(app, protected):
    """The maintenance run is killed outright, and its GreyCat ignores TERM:
    the launcher (`left_behind`) kills it at the stop bound (GC_STOP_TIMEOUT_SECONDS), and never starts GreyCat to
    serve. An instance that has taken the lock removes this launch's protected processes file: the launcher remembers
    the IDs it has read there, and still stops the GreyCat.
    Not tested: that `forget` never writes the removed file back (the launcher removes it on exit a moment later, so no
    reading can tell), and the watcher left alone with the file removed."""
    recorded_greycat(app)
    first = start(app, "a", GC_MAINTENANCE="defrag", DEAF="1", DEFRAG_DURATION_SECONDS="60", GC_LOCK_EXPIRY_SECONDS="6",
                  GC_LOCK_HEARTBEAT_SECONDS="1", GC_STOP_TIMEOUT_SECONDS="6")
    pid = None
    try:
        pid = written_pid(app, "defrag", first)
        assert wait_for(lambda: deaf(app), 20), "the compaction did not set its TERM trap"
        run = maintenance_run(app, first)
        assert wait_for(lambda: str(pid) in protected_numbers(app), 20), "GreyCat is not recorded as writing"
        if protected == "removed by another instance":
            assert went_round(first.pid), "the launcher's loop did not go round: it may not have read GreyCat's ID"
            for path in protected_file(app):
                path.unlink()
        os.kill(run, signal.SIGKILL)
        assert wait_for(lambda: not running(pid), 20), "the deaf GreyCat left by the killed run is still writing"
        first.wait(timeout=30)
        # the `sleep` of the killed fake GreyCat still holds the output pipes: it goes before they are read
        kill_pids(group_members(first.pid, ""))
        err = first.stderr.read()
    finally:
        kill_pids(group_members(first.pid, "") + ([pid] if pid else []))
        kill_all(first)
    print("code:", first.returncode, "; said:", err.strip()[-400:])
    assert f"process {pid} kept writing after its maintenance run had ended" in err, err
    # the time really passed: a second more on a busy test machine
    assert re.search(rf"process {pid} had not finished writing [67] s after the stop order", err), err
    assert not any(line.startswith("defrag end") for line in launches(app))
    assert started(app, "serve") == []
    assert first.returncode != 0
    assert released(lock(app))


def held_while(app, pid, seconds):
    """The lease, read every 0.25 s while the process `pid` runs, with the time of each reading. The lease is read
    BEFORE the process's liveness: read after, a GreyCat that ends between the two readings would be seen alive with a
    lease that its keeper has rightly released meanwhile, and the test would fail under load."""
    seen = []
    deadline = time.time() + bounded(seconds)
    while time.time() < deadline:
        found, at = lease(lock(app)), int(time.time())
        if not running(pid):
            break
        seen.append((found, at))
        time.sleep(0.25)
    return seen


def held_fresh(found, at, expiry):
    """A lease that is there, held (a release never removes the lease: it adds a fresh entry), and younger than
    `expiry` at the time it was read."""
    return found is not None and not found.released and at - found.time < expiry


# the deaf compaction would last 60 s; the stop bound is 6 s, and the test follows the lease for up to 30 s
@pytest.mark.timeout(90)
def test_the_watcher_stops_the_greycat_of_a_maintenance_run_killed_with_the_launcher_and_the_keeper(app):
    """Launcher, keeper and maintenance run are killed outright together. The watcher alone remains: it does not
    release the lock at once while the compaction's GreyCat, recorded in the protected processes file, may go on
    writing. It stops it first (TERM, heartbeats, KILL at the stop bound), then releases the lock: the lease stays fresh
    while GreyCat is alive."""
    recorded_greycat(app)
    first = start(app, "a", GC_MAINTENANCE="defrag", DEAF="1", DEFRAG_DURATION_SECONDS="60", GC_LOCK_EXPIRY_SECONDS="6",
                  GC_LOCK_HEARTBEAT_SECONDS="1", GC_STOP_TIMEOUT_SECONDS="6")
    pid = None
    try:
        pid = written_pid(app, "defrag", first)
        assert wait_for(lambda: deaf(app), 20), "the compaction did not set its TERM trap"
        run = maintenance_run(app, first)
        assert wait_for(lambda: group_members(first.pid, "lock.sh keep") and watchers(first), 20)
        assert wait_for(lambda: str(pid) in protected_numbers(app), 20), "GreyCat is not recorded as writing"
        assert all(went_round(w) for w in watchers(first)), "the watcher's loop did not go round: it may not have read GreyCat's ID"
        targets = [int(p) for p in group_members(first.pid, "lock.sh keep")] + [first.pid, run]
        for target in targets:
            os.kill(target, signal.SIGKILL)
        first.wait(timeout=10)
        seen = held_while(app, pid, 30)
        print("lease while GreyCat was alive:", seen)
        assert not running(pid), "the deaf GreyCat left by the killed run is still writing"
        assert seen and all(held_fresh(found, at, 6) for found, at in seen), \
            "the lock was released, or went stale, while GreyCat was writing"
        assert wait_for(lambda: released(lock(app)),15), "the watcher did not release the lock once GreyCat had ended"
        assert not any(line.startswith("defrag end") for line in launches(app))
    finally:
        kill_pids(group_members(first.pid, "") + ([pid] if pid else []))
        kill_all(first)


# the restore lasts 12 s, and the test follows the lease for up to 30 s
@pytest.mark.timeout(90)
def test_the_keeper_holds_the_lock_while_a_restore_left_by_a_killed_launcher_and_run_finishes(app, tmp_path):
    """The launcher is killed outright during a restore, then its maintenance
    run. The run has moved to the new folder, and recorded GreyCat's ID through the absolute path of the protected
    processes file; the keeper reads it by its path relative to the server folder. The keeper sees `greycat restore`
    writing, keeps the lease fresh until it ends, then releases the lock."""
    recorded_greycat(app)
    archive = tmp_path / "backup.gcbkp"
    archive.write_text("test archive")
    first = start(app, "a", GC_MAINTENANCE="restore", GC_RESTORE_URL=archive.as_uri(), RESTORE_DURATION_SECONDS="12",
                  GC_LOCK_EXPIRY_SECONDS="6", GC_LOCK_HEARTBEAT_SECONDS="1")
    pid = None
    try:
        pid = written_pid(app, "restore", first)
        run = maintenance_run(app, first)
        assert wait_for(lambda: str(pid) in protected_numbers(app), 20), "GreyCat is not recorded as writing"
        assert heartbeat_seen(lock(app), times=2), "the keeper did not send a heartbeat"
        os.kill(first.pid, signal.SIGKILL)
        first.wait(timeout=10)
        os.kill(run, signal.SIGKILL)
        seen = held_while(app, pid, 30)
        print("lease while greycat restore was alive:", seen)
        assert not running(pid), "greycat restore did not end"
        assert seen and all(held_fresh(found, at, 6) for found, at in seen), \
            "the lock was released, or went stale, while greycat restore was writing"
        assert any(line.startswith("restore end") for line in launches(app)), "greycat restore was stopped before its end"
        assert wait_for(lambda: released(lock(app)),20), "the keeper did not release the lock once greycat restore had ended"
    finally:
        kill_pids(group_members(first.pid, "") + ([pid] if pid else []))
        kill_all(first)


# The download window (run.sh, `stop_pending`): a stop signal between the start of curl and the record of its process
# ID. No test reaches that window for certain: it lasts the few instructions between the fork and `download=$!`, and
# nothing outside the script can pause it there. The stop during the download itself is tested in test_run.py
# (test_a_stop_during_the_download_of_the_archive_ends_it_at_once).


# --- the launcher killed outright, with nobody collecting its exit status ----------------------------------------

@pytest.mark.parametrize("read", ["exit collected by the parent", "exit not collected by the parent"])
def test_the_lock_is_released_when_the_killed_launcher_is_left_unreaped_by_its_parent(app, read):
    """Death table, the row "launcher killed outright: the other two carry on, and the keeper releases the lock once
    GreyCat has finished". The keeper detects the launcher's death through `kill -0`, which answers "alive" for a killed
    process whose parent has not collected its exit status (state Z). If the launcher's parent does not collect it (a
    simple supervisor, a forgotten `exec`), the keeper must not send heartbeats for ever after GreyCat ends, which would
    close the storage to every instance."""
    slow_stop(app, 0)
    first, pid, keepers, watcher_pids = trio(app)
    try:
        os.kill(first.pid, signal.SIGKILL)      # killed outright
        if "not collected" not in read:
            first.wait(timeout=10)              # otherwise this test, its parent, does not collect its exit: the launcher stays "Z"
        time.sleep(2)                           # a silence that must last: the keeper still sends heartbeats, GreyCat runs
        assert alive(pid) and age(app) <= 3
        os.kill(pid, signal.SIGTERM)            # GreyCat then stops (requested stop, crash)
        assert wait_for(lambda: not running(pid), 10)
        freed = wait_for(lambda: released(lock(app)),20)
        print("lock released:", freed, "; keeper still there:", [p for p in keepers if running(p)], "; lease age:",
              age(app))
        assert freed, "GreyCat has ended, the launcher is dead, and the keeper still sends heartbeats: storage closed to all"
    finally:
        kill_pids(keepers + watcher_pids)
        kill_all(first, pid)


# --- the script stopped just after acquiring the lock -------------------------------------------------------------

def test_a_start_that_fails_right_after_the_acquisition_does_not_leave_the_lease_behind(app):
    """A script stopped just after acquiring the lock, before starting the keeper, releases the lease it has just
    taken. Otherwise every restart would wait for the lease to expire (90 s by default)."""
    # The script writes nothing in the temporary folder, and the orderly stop is set up before the acquisition. The stop
    # is therefore requested here during the acquisition itself, slowed down by an `ln` that pauses before it creates
    # an entry: the acquisition finishes, then the script releases the lease.
    shim = app / "shim"
    shim.mkdir()
    (shim / "ln").write_text(f'#!/bin/sh\ncase "$*" in *"v1;held;"*) : > "{app}/creating"; sleep 3 ;; esac\nexec /bin/ln "$@"\n')
    (shim / "ln").chmod(0o755)
    first = start(app, "a", GC_LOCK_EXPIRY_SECONDS="6", GC_LOCK_HEARTBEAT_SECONDS="1", TMPDIR=str(app / "absent"),
                  PATH=f"{shim}:{os.environ['PATH']}")
    try:
        assert wait_for(lambda: (app / "creating").exists(), 20), "the acquisition never created its entry"
        os.kill(first.pid, signal.SIGTERM)
        out, err = first.communicate(timeout=30)
    finally:
        kill_all(first)
    print("code:", first.returncode, "; said:", err.strip()[-200:], "; lease left:", lease(lock(app)))
    assert started(app, "serve") == []
    assert released(lock(app)), "the script exited without starting anything, and the lease is not released"
    assert protected_file(app) == []


def test_a_start_does_not_need_the_temporary_folder(app):
    """Nothing of the lock lives in the temporary folder. A missing TMPDIR does not prevent a start, and the protected
    processes file sits next to the lock folder."""
    slow_stop(app, 0)
    first = start(app, "a", GC_LOCK_EXPIRY_SECONDS="6", GC_LOCK_HEARTBEAT_SECONDS="1", TMPDIR=str(app / "absent"))
    pid = None
    try:
        pid = greycat_pid(app)
        assert wait_for(lambda: protected_file(app), 20)
        assert wait_for(lambda: str(pid) in protected_file(app)[0].read_text().split(), 20)
        os.kill(first.pid, signal.SIGTERM)
        first.wait(timeout=30)
        assert released(lock(app)) and protected_file(app) == []
    finally:
        kill_all(first, pid)


# --- what holds -------------------------------------------------------------------------------------------------

def test_a_missing_switch_reader_stops_before_the_lock(app):
    """switch.sh missing: the script stops before acquiring the lock."""
    (app / "scripts" / "switch.sh").unlink()
    first = start(app, "a")
    try:
        out, err = first.communicate(timeout=30)
    finally:
        kill_all(first)
    assert first.returncode != 0 and started(app, "serve") == [] and lease(lock(app)) is None


@pytest.mark.parametrize("order", ["keeper then watcher", "watcher then keeper", "keeper then launcher", "launcher then keeper"])
def test_two_deaths_a_few_seconds_apart_keep_the_lease_fresh_until_greycat_ends(app, order):
    """Successive deaths three seconds apart, with a GreyCat that takes 10 s to finish: the lease stays fresh
    until GreyCat has really ended, then it is released."""
    slow_stop(app, 10)
    first, pid, keepers, watcher_pids = trio(app)
    who = {"keeper": keepers, "watcher": watcher_pids, "launcher": [first.pid]}
    a, b = order.split(" then ")
    try:
        for target in who[a]:
            os.kill(target, signal.SIGKILL)
        if a == "launcher":
            first.wait(timeout=10)
        time.sleep(3)  # the two deaths are three seconds apart: the gap is what the test is about
        for target in (watchers(first) if b == "watcher" else who[b]):
            os.kill(target, signal.SIGKILL)
        if b == "launcher":
            first.wait(timeout=10)
        # the launcher may be among the dead: the wait is held under the test's time limit, without it
        assert wait_for(lambda: any(line.startswith("serve end") for line in launches(app)) or not running(pid) or age(app) > 5, 20)
        while running(pid):
            assert age(app) <= 5, "nobody sends heartbeats while GreyCat finishes writing"
            time.sleep(0.5)
        assert any(line.startswith("serve end") for line in launches(app))
        assert wait_for(lambda: released(lock(app)),20), "lock never released"
    finally:
        kill_pids(keepers + watcher_pids + watchers(first))
        kill_all(first, pid)


# --- the machine's clock jumping -------------------------------------------------------------------------------------

def shifted_clock(app):
    """A `date` command whose time in seconds is shifted by the number written in `clock_shift.txt` (0 to begin with):
    the machine's clock, corrected in one go by the operator or the time service. The volume's time, read from a file,
    does not change. Returns the PATH to give to the instance."""
    folder = app / "fakebin"
    folder.mkdir()
    shift_clock(app, 0)
    fake = folder / "date"
    fake.write_text('#!/bin/bash\nif [ "$1" = "+%s" ]; then echo $(( $(/bin/date +%s) + $(cat "' + str(app / "clock_shift.txt") + '") )); else exec /bin/date "$@"; fi\n')
    fake.chmod(0o755)
    return f"{folder}:{os.environ['PATH']}"


def shift_clock(app, seconds):
    """Changes the fake `date`'s shift in one go: a new file, then a rename. `write_text` empties the file before
    writing: the keeper, which reads the time every second, could read an empty file there and compute
    "$(( time + ))". It would stop on that arithmetic error ("lock lost"), and the clock correction test would fail
    with no fault in the code."""
    fresh = app / "clock_shift.txt.new"
    fresh.write_text(f"{seconds}\n")
    os.replace(fresh, app / "clock_shift.txt")


@pytest.mark.skipif(not os.path.exists("/proc/uptime"), reason="no forward-only clock for the keeper here (macOS): a "
                    "correction of the time forward may stop GreyCat early, availability only")
def test_a_clock_set_forward_does_not_stop_a_healthy_instance(app):
    """The keeper counts the time without a heartbeat on a clock that only moves forward (/proc/uptime). A machine's
    clock set forward in one go by more than the lease's expiry (time corrected after a start, a manual correction) must
    not be taken for a freeze: the keeper does not stop GreyCat, since it was sending heartbeats on time and the lease
    is its own."""
    slow_stop(app, 0)
    path = shifted_clock(app)
    # a patience of 10 s: a heartbeat slowed by a busy test machine is not the subject here
    first, pid, keepers, watcher_pids = trio(app, expiry="20", PATH=path)
    try:
        assert heartbeat_seen(lock(app)), "the keeper did not send a heartbeat"
        shift_clock(app, 100)     # the clock moves forward by 100 s, the expiry is 20 s
        stopped = wait_for(lambda: not running(pid), 10)
        said = ""
        if stopped:
            import select
            deadline = time.time() + bounded(5)
            while time.time() < deadline and select.select([first.stderr], [], [], 0.5)[0]:
                said += os.read(first.stderr.fileno(), 4096).decode("utf-8", "replace")
        print("GreyCat stopped:", stopped, "; said:", said.strip()[-200:])
        assert not stopped, "the clock jumped forward: GreyCat stopped, although the lock belongs to this instance and its heartbeats are on time"
    finally:
        kill_pids(keepers + watcher_pids)
        kill_all(first, pid)


@pytest.mark.skipif(not os.path.exists("/proc/uptime"), reason="no forward-only clock for the launcher here (macOS): a "
                    "correction of the time forward may end the start-up wait early, availability only")
def test_a_clock_set_forward_during_the_start_up_wait_does_not_stop_the_start(app):
    """The launcher waits for GreyCat to answer within GC_START_TIMEOUT_SECONDS (20 s here). A correction of the
    machine's time by 100 s during that wait must not be taken for 100 s of waiting: GreyCat is not stopped, and once it
    answers, the instance serves. Here GreyCat answers when the test opens its gate, after the correction. It ignores
    TERM: the stop bound of 6 s (with an expiry of 6 s, which the bound may not be under) lets the launcher kill it and
    end within the clean-up's wait."""
    gated.deaf(app)
    path = shifted_clock(app)
    port = free_port()
    first = start(app, "a", GC_PORT=str(port), GC_START_TIMEOUT_SECONDS="20", PATH=path, **gated.SETTINGS)
    try:
        gated.greycat_pid(app)
        shift_clock(app, 100)
        # a launcher on the machine's time would stop within about a second
        assert not wait_for(lambda: first.poll() is not None, 3), \
            f"the start stopped on a correction of the time: {first.stderr.read()}"
        (app / "gate").write_text("")
        assert wait_for(lambda: answers(port), 20), "the fake GreyCat did not take its port"
        assert wait_for(lambda: (app / "webroot" / "ready").exists() or first.poll() is not None, 20)
        assert first.poll() is None, first.stderr.read()
    finally:
        gated.cleanup(app, first)


def test_a_clock_set_back_does_not_hide_a_takeover_from_a_frozen_instance(app):
    """The clock goes back, then the instance is frozen for longer than the expiry.
    The keeper can no longer see the freeze through the clock, but its heartbeats meet the other instance's entry once
    the lease has passed: it stops GreyCat."""
    slow_stop(app, 0)
    path = shifted_clock(app)
    first, pid, keepers, watcher_pids = trio(app, PATH=path)
    second = None
    try:
        assert heartbeat_seen(lock(app)), "the keeper did not send a heartbeat"
        shift_clock(app, -1000)
        # the keeper has done at least one full round on the time set back: two heartbeats after the change
        assert heartbeat_seen(lock(app), times=2), "the keeper did not send heartbeats on the time set back"
        os.killpg(first.pid, signal.SIGSTOP)
        os.kill(pid, signal.SIGSTOP)
        second = start(app, "b", GC_LOCK_EXPIRY_SECONDS="6", GC_LOCK_HEARTBEAT_SECONDS="1")
        wait_or_fail(lambda: len(started(app, "serve")) == 2, second)
        os.kill(pid, signal.SIGCONT)
        os.killpg(first.pid, signal.SIGCONT)
        assert wait_for(lambda: not running(pid), 15), "two GreyCat instances are writing to the same storage"
    finally:
        kill_pids(keepers + watcher_pids)
        kill_all(first, pid, second)


def test_keeper_and_watcher_killed_while_greycat_starts_do_not_let_another_instance_in(app):
    """The same row of the table, at another moment: during the wait for GreyCat's start-up (GC_START_TIMEOUT_SECONDS,
    300 s by default, then account creation), the launcher watches neither the keeper nor the watcher. Its watch only
    begins afterwards. A GreyCat slow to open a large storage is already running and writing: with keeper and watcher
    killed at that moment, the lease expires before the launcher notices."""
    slow_stop(app, 0)
    first = start(app, "a", GC_LOCK_EXPIRY_SECONDS="6", GC_LOCK_HEARTBEAT_SECONDS="1", GC_START_TIMEOUT_SECONDS="45")
    second, pid = None, None
    try:
        pid = greycat_pid(app)
        assert wait_for(lambda: group_members(first.pid, "lock.sh keep") and watchers(first), 20)
        assert heartbeat_seen(lock(app)), "the keeper did not send a heartbeat"
        for target in [int(p) for p in group_members(first.pid, "lock.sh keep")] + watchers(first):
            os.kill(target, signal.SIGKILL)
        second = start(app, "b", GC_LOCK_EXPIRY_SECONDS="6", GC_LOCK_HEARTBEAT_SECONDS="1")
        # not asserted: the second instance may rightfully never start. Held under the test's time limit.
        wait_for(lambda: len(started(app, "serve")) == 2 or not running(pid), 20)
        both = len(started(app, "serve")) == 2 and running(pid)
        print("launches:", launches(app), "; GreyCat of a alive:", running(pid))
        assert not both, "another instance's GreyCat started alongside this one, which is still running"
    finally:
        kill_pids(group_members(first.pid, ""))
        kill_all(first, pid, second)


# --- the watcher of a maintenance run, the protected processes file kept up to date, a process's life -------------

def test_a_watcher_killed_during_a_maintenance_is_started_again(app):
    """The watcher of a maintenance run, killed on its own, is restarted, like GreyCat's. The new one stops the
    maintenance when the lock is lost (the keeper is frozen: only the watcher can see it)."""
    first = start(app, "a", GC_MAINTENANCE="defrag", DEFRAG_DURATION_SECONDS="120", GC_LOCK_EXPIRY_SECONDS="600", GC_LOCK_HEARTBEAT_SECONDS="1")
    keepers = []
    try:
        assert wait_for(lambda: started(app, "defrag"))
        assert wait_for(lambda: group_members(first.pid, "lock.sh keep") and watchers(first), 20)
        watcher_pids = watchers(first)
        keepers = [int(p) for p in group_members(first.pid, "lock.sh keep")]
        for w in watcher_pids:
            os.kill(w, signal.SIGKILL)
        assert wait_for(lambda: watchers(first) and not set(watchers(first)) & set(watcher_pids), 20), "watcher not restarted"
        assert first.poll() is None and started(app, "serve") == []
        frozen(keepers)
        put_lease(lock(app), "b", expiry=600)
        wait_or_fail(lambda: first.poll() is not None, first)
        assert started(app, "serve") == [] and holder(lock(app)) == "b"
    finally:
        kill_pids(keepers)
        kill_pids(group_members(first.pid, ""))
        kill_all(first)


def test_the_lost_lock_is_seen_even_when_the_keeper_was_frozen_while_creating_an_entry(app, tmp_path):
    """The frozen keeper may already have started the `ln` of its heartbeat: the entry lands after the freeze, just
    before or after the other instance's. Here each `ln` takes 1.5 s: the keeper is almost always frozen in the middle
    of a creation. `frozen` waits for it to finish before the test writes the other instance's entry; either way, the
    watcher's next heartbeat meets an entry of another instance, or its own refused."""
    slow = tmp_path / "slow-ln"
    slow.mkdir()
    (slow / "ln").write_text('#!/bin/bash\nsleep 1.5\nexec /bin/ln "$@"\n')
    (slow / "ln").chmod(0o755)
    first = start(app, "a", GC_MAINTENANCE="defrag", DEFRAG_DURATION_SECONDS="120", GC_LOCK_EXPIRY_SECONDS="600", GC_LOCK_HEARTBEAT_SECONDS="1",
                  PATH=f"{slow}:{os.environ['PATH']}")
    keepers = []
    try:
        assert wait_for(lambda: started(app, "defrag"))
        assert wait_for(lambda: group_members(first.pid, "lock.sh keep") and watchers(first), 20)
        keepers = [int(p) for p in group_members(first.pid, "lock.sh keep")]
        frozen(keepers)
        put_lease(lock(app), "b", expiry=600)
        wait_or_fail(lambda: first.poll() is not None, first)
        assert started(app, "serve") == [] and holder(lock(app)) == "b"
    finally:
        kill_pids(keepers)
        kill_pids(group_members(first.pid, ""))
        kill_all(first)


def test_a_maintenance_that_ended_is_no_longer_protected(app):
    """Process IDs are removed from the protected processes file. A finished compaction's ID does not stay there:
    reused by another process, it would receive the stop order when the lock is lost. After the maintenance, the file
    holds only GreyCat's process ID."""
    slow_stop(app, 0)
    first = start(app, "a", GC_MAINTENANCE="defrag", DEFRAG_DURATION_SECONDS="2", GC_LOCK_EXPIRY_SECONDS="6", GC_LOCK_HEARTBEAT_SECONDS="1")
    pid = None
    try:
        pid = greycat_pid(app)
        assert wait_for(lambda: protected(app) == [pid], 20), protected_file(app)
    finally:
        kill_pids(group_members(first.pid, ""))
        kill_all(first, pid)


def test_alive_says_no_for_a_process_ended_and_not_reaped_by_its_parent(tmp_path):
    """The single "is this process alive" function (alive.sh), used by run.sh and lock.sh. A finished process whose
    parent has not collected its exit status still answers `kill -0`: the function says it is no longer alive."""
    alive_script = os.path.join(HERE, "alive.sh")

    def alive_says(pid):
        return subprocess.run(["bash", "-c", f'source "{alive_script}"; alive "$1"', "x", str(pid)]).returncode == 0
    child = subprocess.Popen(["sleep", "60"])
    try:
        assert alive_says(child.pid)
        child.kill()
        assert wait_for(lambda: not running(child.pid)), "the killed process is still running"
        os.kill(child.pid, 0)                # the process still answers: its exit status has not been collected
        assert not alive_says(child.pid)
        child.wait()
        assert not alive_says(child.pid)
    finally:
        child.kill()
        child.wait()
    assert alive_says(os.getpid())
    for wrong in ("", "abc", "12x", "-1", "99999999"):
        assert not alive_says(wrong)


def test_no_script_asks_whether_a_process_lives_by_itself():
    """Neither run.sh nor lock.sh calls `kill -0` itself. Only alive.sh does."""
    from pathlib import Path
    for name in ("run.sh", "lock.sh"):
        assert "kill -0" not in Path(HERE, name).read_text(), name
    assert "kill -0" in Path(HERE, "alive.sh").read_text()
