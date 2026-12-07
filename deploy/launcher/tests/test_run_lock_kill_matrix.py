"""The lock and the start script when one of their processes dies, with a fake GreyCat.
The death table: launcher, keeper and watcher killed one at a time, two at a time, then all three. A watcher killed
on its own is restarted. A GreyCat that never finishes is killed at the GC_STOP_TIMEOUT_SECONDS bound. A switch read by
the shell refuses a value it does not know.
No test depends on the machine's speed: the waits are generous bounds, and the expiries are short."""
import os
import signal
import subprocess
import time
from pathlib import Path

import pytest

from conftest import bounded, heartbeat_seen, lease, lease_age, mark_of, protected, released, shown, taken_by_another
from test_run_lock_maintenance import app, launches, lock, start, started, stop, wait_for  # noqa: F401
from test_run_lock_volume_failures import alive, slow_stop
from test_run_lock_races import group_members, serve_spans
from test_run import wait_or_fail

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # the launcher folder
SCRIPT = os.path.join(HERE, "lock.sh")


def watchers(first):
    """The start script's subprocesses that watch GreyCat: same command as the script, different process ID.
    A maintenance run (`in_folder`) is a subprocess with the same command too, and it is not a watcher: it is
    left out, as the launcher records it among the processes that write (gcdata.protected.*)."""
    script = first.args[-1]
    writing = set(protected(Path(script).parents[1]))
    return [int(pid) for pid in group_members(first.pid, "scripts/run.sh") if int(pid) != first.pid and int(pid) not in writing]


def greycat_pid(app):
    assert wait_for(lambda: len(started(app, "serve")) >= 1 and (app / "pids.txt").exists())
    return int((app / "pids.txt").read_text().split()[0])


def kill_all(first, pid=None, second=None):
    for process in (first, second):
        if process is not None:
            try:
                os.killpg(process.pid, signal.SIGCONT)
            except (ProcessLookupError, PermissionError):
                pass
    if pid is not None:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    if second is not None:
        stop(second)
    stop(first)


# --- the watcher killed on its own --------------------------------------------------------------------------------

def children(pids):
    """The processes still running whose parent is one of `pids`, excluding `pids` themselves (the keeper has
    subshells, frozen along with it). A finished child that its frozen parent cannot reap ("Z") is no longer running."""
    table = subprocess.run(["ps", "-ax", "-o", "pid=,ppid=,stat="], capture_output=True, text=True).stdout
    wanted = {str(pid) for pid in pids}
    return [int(pid) for pid, parent, state in (line.split()[:3] for line in table.splitlines())
            if parent in wanted and pid not in wanted and not state.startswith("Z")]


def frozen(pids):
    """Freezes these processes (SIGSTOP), then waits for the children they have already started to finish. A keeper
    frozen while it sends a heartbeat has already started its `ln`: the entry lands after the freeze, after the one a
    test writes just afterwards. Without this wait, a test that freezes the keeper could fail under load."""
    for pid in pids:
        os.kill(pid, signal.SIGSTOP)
    assert wait_for(lambda: not children(pids), 20), f"children of the frozen process are still running: {children(pids)}"


def test_a_watcher_killed_alone_does_not_leave_greycat_writing_after_the_lock_is_lost(app):
    """The watcher is killed on its own, while the keeper is alive and sending heartbeats. When the lock passes to
    another instance (an instance frozen for longer than the expiry, a volume cut off), the keeper sees it. GreyCat must
    be stopped: the start script must not merely wait for it to end."""
    slow_stop(app, 0)
    first = start(app, "a", GC_LOCK_EXPIRY_SECONDS="6", GC_LOCK_HEARTBEAT_SECONDS="1")
    pid = None
    try:
        pid = greycat_pid(app)
        assert wait_for(lambda: watchers(first), 20), "watcher not found"
        assert heartbeat_seen(lock(app)), "the keeper did not send a heartbeat"
        watcher_pids = watchers(first)
        for w in watcher_pids:
            os.kill(w, signal.SIGKILL)
        time.sleep(1)  # a silence that must last: the watcher's death does not stop the instance
        assert alive(pid) and first.poll() is None, "the watcher's death stopped the instance (that would be a fine answer)"
        # another instance has taken the storage
        stopped = taken_by_another(lock(app), "b", lambda: not alive(pid), 15, expiry=6)
        keepers = group_members(first.pid, "lock.sh keep")
        print("GreyCat of a stopped:", stopped, "; keeper still there:", bool(keepers), "; lease:", shown(lock(app)))
        assert stopped, "the lock belongs to another instance, the keeper has exited, and this instance's GreyCat is still writing"
    finally:
        kill_all(first, pid)


def test_a_watcher_killed_alone_then_a_frozen_instance_never_runs_beside_another_greycat(app):
    """The same case, end to end: watcher killed, then the instance frozen for longer than the lease's expiry.
    A second instance rightfully takes the storage. On resuming, the first must stop its GreyCat."""
    slow_stop(app, 0)
    first = start(app, "a", GC_LOCK_EXPIRY_SECONDS="6", GC_LOCK_HEARTBEAT_SECONDS="1")
    second, pid = None, None
    try:
        pid = greycat_pid(app)
        assert wait_for(lambda: watchers(first), 20), "watcher not found"
        assert heartbeat_seen(lock(app)), "the keeper did not send a heartbeat"
        for w in watchers(first):
            os.kill(w, signal.SIGKILL)
        os.killpg(first.pid, signal.SIGSTOP)
        os.kill(pid, signal.SIGSTOP)
        second = start(app, "b", GC_LOCK_EXPIRY_SECONDS="6", GC_LOCK_HEARTBEAT_SECONDS="1")
        wait_or_fail(lambda: len(started(app, "serve")) == 2, second)
        os.kill(pid, signal.SIGCONT)
        os.killpg(first.pid, signal.SIGCONT)
        stopped = wait_for(lambda: not alive(pid), 15)
        print("GreyCat of the first instance stopped on resuming:", stopped, "; launches:", launches(app))
        assert stopped, "two GreyCat instances are writing to the same storage"
    finally:
        kill_all(first, pid, second)


# --- a takeover under the same name -----------------------------------------------------------------------------

def test_a_frozen_instance_notices_a_takeover_by_an_instance_with_the_same_name(app):
    """The launch mark, in every entry of the lease, tells apart two instances with the same name: a name given
    deliberately to the whole application, or two launches by hand on one host. Here the whole first instance is frozen
    for longer than the expiry, and another launch takes the storage under the same name, with its own mark. On
    resuming, the first reads its own name and another mark: it stops GreyCat."""
    slow_stop(app, 0)
    first = start(app, "same-name", GC_LOCK_EXPIRY_SECONDS="6", GC_LOCK_HEARTBEAT_SECONDS="1")
    pid = None
    try:
        pid = greycat_pid(app)
        assert heartbeat_seen(lock(app)), "the keeper did not send a heartbeat"
        os.killpg(first.pid, signal.SIGSTOP)
        os.kill(pid, signal.SIGSTOP)
        time.sleep(7)                       # longer than the expiry: the lease is stale
        taken = subprocess.run(["bash", SCRIPT, "acquire", str(lock(app)), "6"], capture_output=True, text=True,
                               env={"PATH": os.environ["PATH"], "LOCK_INSTANCE": "same-name", "LOCK_MARK": mark_of("other")})
        assert taken.returncode == 0, taken.stderr
        assert lease(lock(app))[:4] == ("same-name", lease(lock(app)).time, 6, mark_of("other"))
        os.kill(pid, signal.SIGCONT)
        os.killpg(first.pid, signal.SIGCONT)
        stopped = wait_for(lambda: not alive(pid), 12)
        print("GreyCat of the first instance stopped on resuming:", stopped, "; lease:", shown(lock(app)))
        assert stopped, "the storage was taken by another launch with the same name: the first does not see it"
    finally:
        kill_all(first, pid)


# --- a GreyCat that never finishes ------------------------------------------------------------------------------

# the bound on the rescue heartbeat (GC_STOP_TIMEOUT_SECONDS) comes before the KILL: the test lasts about 22 s
@pytest.mark.timeout(60)
def test_a_greycat_that_never_ends_does_not_close_the_storage_for_ever_once_its_keeper_is_dead(app):
    """Keeper killed outright: the watcher stops GreyCat (TERM) and sends heartbeats in its place "until GreyCat has
    really ended". Without a bound, a frozen GreyCat that never finishes would keep the lease fresh for ever, and
    the storage would stay closed to every other instance, with nothing in the log to show it and no forced stop after a
    timeout."""
    slow_stop(app, 300)
    first = start(app, "a", GC_LOCK_EXPIRY_SECONDS="6", GC_LOCK_HEARTBEAT_SECONDS="1")
    second, pid = None, None
    try:
        pid = greycat_pid(app)
        assert heartbeat_seen(lock(app)), "the keeper did not send a heartbeat"
        for keeper in group_members(first.pid, "lock.sh keep"):
            os.kill(int(keeper), signal.SIGKILL)
        second = start(app, "b", GC_LOCK_EXPIRY_SECONDS="6", GC_LOCK_HEARTBEAT_SECONDS="1")
        # five expiries
        entered = wait_for(lambda: len(started(app, "serve")) == 2, 30)
        age = lease_age(lock(app))
        print("second instance in:", entered, "; frozen GreyCat alive:", alive(pid), "; lease age:", age, "s ; second:", second.poll())
        assert entered and not alive(pid), "after five expiries, the frozen GreyCat still keeps the storage closed"
    finally:
        kill_all(first, pid, second)


# --- what holds -------------------------------------------------------------------------------------------------

def test_a_launcher_killed_outright_leaves_greycat_under_a_kept_lease(app):
    """The start script killed outright, GreyCat alive: the keeper still sends heartbeats, the watcher still watches,
    and a second instance does not get in. Then the lock is lost: GreyCat is stopped."""
    slow_stop(app, 0)
    first = start(app, "a", GC_LOCK_EXPIRY_SECONDS="6", GC_LOCK_HEARTBEAT_SECONDS="1")
    second, pid = None, None
    try:
        pid = greycat_pid(app)
        assert heartbeat_seen(lock(app)), "the keeper did not send a heartbeat"
        os.kill(first.pid, signal.SIGKILL)
        second = start(app, "b", GC_LOCK_EXPIRY_SECONDS="6", GC_LOCK_HEARTBEAT_SECONDS="1")
        time.sleep(12)  # a silence that must last two expiries: the second instance does not get in
        age = lease_age(lock(app))
        assert alive(pid) and len(started(app, "serve")) == 1 and age <= 4, (alive(pid), launches(app), age)
        stop(second)
        second = None
        assert taken_by_another(lock(app), "b", lambda: not alive(pid), 12, expiry=6), "lock lost, launcher dead: GreyCat is still writing"
    finally:
        kill_all(first, pid, second)


@pytest.mark.parametrize("round_", range(6))
def test_of_eight_acquisitions_at_the_same_instant_one_succeeds(tmp_path, round_):
    """Eight acquisitions started together on a free storage: only one succeeds."""
    marker = tmp_path / "volume" / "instance.lock"
    marker.parent.mkdir()
    acquisitions = [subprocess.Popen(["bash", SCRIPT, "acquire", str(marker), "90"], stderr=subprocess.DEVNULL,
                                     env={"PATH": os.environ["PATH"], "LOCK_INSTANCE": f"i{n}", "LOCK_MARK": mark_of(f"i{n}")}) for n in range(8)]
    codes = [acquisition.wait(timeout=60) for acquisition in acquisitions]
    assert codes.count(0) == 1, codes


# --- a switch read by the shell ---------------------------------------------------------------------------------

def test_a_warm_up_switch_written_another_way_is_not_ignored_without_a_word(app):
    """A shell-side switch: GC_WARM_UP written as "yes" must not leave the warm-up neither started nor reported.
    The unknown value is refused before anything is started, as the Python tools do."""
    (app / "scripts" / "warmup.sh").write_text('#!/usr/bin/env bash\necho started >> "$(dirname "$0")/../warmup.txt"\n')
    (app / "scripts" / "warmup.sh").chmod(0o755)
    slow_stop(app, 0)
    # The unknown value is refused before anything is started: the script exits without starting GreyCat, and the
    # test does not wait for its start-up.
    first = start(app, "a", GC_WARM_UP="yes", GC_START_TIMEOUT_SECONDS="1")
    try:
        out, err = first.communicate(timeout=30)
    finally:
        kill_all(first)
    warmed = (app / "warmup.txt").exists()
    assert first.returncode == 2 and started(app, "serve") == [] and lease(lock(app)) is None
    print("warm-up started:", warmed, "; code:", first.returncode, "; said:", (out + err).strip()[-300:])
    assert warmed or "GC_WARM_UP" in out + err, "GC_WARM_UP=yes silently ignored"


# --- the death table of the launcher, the keeper and the watcher --------------------------------------------------

def trio(app, expiry="6", **more):
    """Starts an instance and returns (launcher, GreyCat process ID, keepers, watchers)."""
    first = start(app, "a", GC_LOCK_EXPIRY_SECONDS=expiry, GC_LOCK_HEARTBEAT_SECONDS="1", **more)
    pid = greycat_pid(app)
    assert wait_for(lambda: group_members(first.pid, "lock.sh keep") and watchers(first), 20)
    return first, pid, [int(p) for p in group_members(first.pid, "lock.sh keep")], watchers(first)


def age(app):
    return lease_age(lock(app))


def lost(app, done, seconds):
    """Another instance has taken the storage, and keeps it until `done()` (see `taken_by_another`).
    The test puts the other instance's entry after a fresh one, which a real acquisition never does: it waits for the
    lease to go stale. The next heartbeat of this instance meets that entry."""
    return taken_by_another(lock(app), "b", done, seconds, expiry=600)


@pytest.mark.parametrize("who", ["keeper", "watcher"])
def test_death_table_a_stop_signal_kills_neither_the_keeper_nor_the_watcher(app, who):
    """Death table, TERM, INT, HUP to the keeper alone or to the watcher alone: ignored, GreyCat keeps running."""
    slow_stop(app, 0)
    first, pid, keepers, watcher_pids = trio(app)
    try:
        for target in (keepers if who == "keeper" else watcher_pids):
            for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
                os.kill(target, number)
        time.sleep(3)  # a silence that must last: the ignored signals stop nothing
        assert alive(pid) and first.poll() is None
        assert all(alive(p) for p in keepers + watcher_pids)
    finally:
        kill_all(first, pid)


def test_death_table_the_launcher_asked_to_stop_stops_greycat_then_releases_the_lock(app):
    """Death table, TERM to the launcher: orderly stop. GreyCat first, then the lease, and no process left."""
    slow_stop(app, 2)
    first, pid, keepers, watcher_pids = trio(app)
    try:
        os.kill(first.pid, signal.SIGTERM)
        wait_or_fail(lambda: first.poll() is not None, first)
        assert not alive(pid) and released(lock(app))
        assert wait_for(lambda: not any(alive(p) for p in keepers + watcher_pids), 10)
    finally:
        kill_all(first, pid)


def test_death_table_a_watcher_killed_alone_is_started_again(app):
    """Death table, KILL of the watcher alone: the launcher restarts it, and the log records the restart. GreyCat is not
    stopped. The new watcher stops GreyCat when the lock is lost."""
    slow_stop(app, 0)
    first, pid, keepers, watcher_pids = trio(app, expiry="600")
    try:
        for w in watcher_pids:
            os.kill(w, signal.SIGKILL)
        assert wait_for(lambda: watchers(first) and not set(watchers(first)) & set(watcher_pids), 20), "watcher not restarted"
        assert alive(pid) and first.poll() is None
        # the keeper is frozen: only the new watcher can see the loss
        frozen(keepers)
        assert lost(app, lambda: not alive(pid), 20), "the restarted watcher does not stop GreyCat"
    finally:
        for keeper in keepers:
            try:
                os.kill(keeper, signal.SIGCONT)
            except ProcessLookupError:
                pass
        kill_all(first, pid)


def test_death_table_the_keeper_alone_stops_greycat_when_the_lock_is_lost(app):
    """Death table, KILL of the launcher and the watcher: the keeper is left alone. It sends heartbeats, GreyCat keeps
    running. Once the lock is lost, the keeper is the one that stops GreyCat: it does not exit without stopping
    anything."""
    slow_stop(app, 0)
    first, pid, keepers, watcher_pids = trio(app)
    try:
        os.kill(first.pid, signal.SIGKILL)
        for w in watcher_pids:
            os.kill(w, signal.SIGKILL)
        time.sleep(3)  # a silence that must last: the keeper alone sends heartbeats, GreyCat keeps running
        assert alive(pid) and age(app) <= 3
        assert lost(app, lambda: not alive(pid), 20), "lock lost, keeper alone: GreyCat is still writing"
        assert wait_for(lambda: not any(alive(p) for p in keepers), 20)
    finally:
        kill_all(first, pid)


def test_death_table_keeper_and_watcher_killed_the_launcher_stops_greycat_and_sends_heartbeats_meanwhile(app):
    """Death table, KILL of the keeper and the watcher: the launcher sees it, stops GreyCat, sends heartbeats in the
    keeper's place while GreyCat finishes writing (8 s here), then releases the lock."""
    slow_stop(app, 8)
    first, pid, keepers, watcher_pids = trio(app)
    try:
        for target in keepers + watcher_pids:
            os.kill(target, signal.SIGKILL)
        wait_or_fail(lambda: any(line.startswith("serve end") for line in launches(app)) or not alive(pid) or age(app) > 5, first)
        # while GreyCat finishes writing, the lease stays fresh
        while alive(pid):
            assert age(app) <= 5, "nobody sends heartbeats while GreyCat finishes writing"
            time.sleep(0.5)
        assert wait_for(lambda: first.poll() is not None, 20) and released(lock(app))
    finally:
        kill_all(first, pid)


def test_death_table_launcher_and_keeper_killed_the_watcher_stops_greycat_sends_heartbeats_then_releases_the_lock(app):
    """Death table, KILL of the launcher and the keeper: the watcher is left alone. It stops GreyCat, sends heartbeats
    while GreyCat finishes writing, then releases the lock: nobody else would."""
    slow_stop(app, 8)
    first, pid, keepers, watcher_pids = trio(app)
    try:
        os.kill(first.pid, signal.SIGKILL)
        for keeper in keepers:
            os.kill(keeper, signal.SIGKILL)
        while alive(pid):
            assert age(app) <= 5, "nobody sends heartbeats while GreyCat finishes writing"
            time.sleep(0.5)
        assert any(line.startswith("serve end") for line in launches(app))
        assert wait_for(lambda: released(lock(app)), 20), "lock never released"
    finally:
        kill_all(first, pid)


def test_death_table_a_keeper_killed_stops_greycat_and_a_greycat_that_never_ends_is_killed_at_the_bound(app):
    """Death table, KILL of the keeper alone, and a GreyCat that never finishes, with the bound set: GreyCat receives
    the stop order, the watcher sends heartbeats in the keeper's place, and kills it after GC_STOP_TIMEOUT_SECONDS
    seconds if it has not finished. The log records it."""
    slow_stop(app, 300)
    first, pid, keepers, watcher_pids = trio(app, GC_STOP_TIMEOUT_SECONDS="8")
    try:
        for keeper in keepers:
            os.kill(keeper, signal.SIGKILL)
        killed_at = time.time()
        wait_or_fail(lambda: not alive(pid), first)
        took = time.time() - killed_at
        assert took >= 6, f"killed before the bound ({took:.1f} s)"
        assert wait_for(lambda: first.poll() is not None, 20) and released(lock(app))
        # (the output is not read to its end: a child of the killed fake GreyCat keeps it open for five minutes)
        import select
        said, deadline = b"", time.time() + bounded(20)
        while b"stop order" not in said and time.time() < deadline and select.select([first.stderr], [], [], 1)[0]:
            said += os.read(first.stderr.fileno(), 4096)
        assert "had not finished writing 8 s after the stop order" in said.decode("utf-8", "replace")
    finally:
        kill_all(first, pid)


def test_death_table_all_three_killed_is_the_limit_that_remains(app):
    """Death table, KILL of all three: the known limit. Nothing watches over GreyCat any more, which knows nothing of
    it and keeps running; the lease gets no more heartbeats and expires. This test records the state, it does
    not defend it: the day GreyCat stops on its own when its launcher disappears, it must be reversed."""
    slow_stop(app, 0)
    first, pid, keepers, watcher_pids = trio(app)
    try:
        for target in [first.pid] + keepers + watcher_pids:
            os.kill(target, signal.SIGKILL)
        held = lease(lock(app))
        time.sleep(4)  # silence: nobody sends heartbeats any more, the lease no longer changes
        assert alive(pid), "GreyCat stopped on its own: the limit is lifted, reverse this test"
        assert lease(lock(app)) == held
    finally:
        kill_all(first, pid)


@pytest.mark.parametrize("value", ["3", "abc", "0x20", "-1"])
def test_the_bound_is_a_checked_setting(app, value):
    """GC_STOP_TIMEOUT_SECONDS: a whole number, at least the lease's expiry. Otherwise nothing is started."""
    first = start(app, "a", GC_LOCK_EXPIRY_SECONDS="6", GC_LOCK_HEARTBEAT_SECONDS="1", GC_STOP_TIMEOUT_SECONDS=value)
    out, err = first.communicate(timeout=30)
    assert first.returncode == 1 and "GC_STOP_TIMEOUT_SECONDS" in err and started(app, "serve") == []


def test_no_shell_script_reads_a_switch_by_itself():
    """Every switch read in shell goes through `switch` (switch.sh), which refuses what it does not know. This sweep
    reads the server scripts: no environment variable is compared with 1 or 0 in them."""
    import re
    from pathlib import Path
    here = Path(HERE)
    scripts = sorted(here.glob("*.sh"))
    assert {"run.sh", "lock.sh", "switch.sh"} <= {p.name for p in scripts}
    for script in scripts:
        found = re.findall(r"""\$\{?[A-Z][A-Z0-9_]*(?::-[^}]*)?\}?"?\s*(?:=|==|!=|-eq|-ne)\s*"?[01]"?(?![0-9])""", script.read_text())
        assert found == [], (script.name, found)
    for value, code in (("1", 0), ("", 1), ("0", 1), ("yes", 2), ("true", 2), (" 1", 2), ("01", 2)):
        run = subprocess.run(["bash", "-c", f'source "{here}/switch.sh"; if switch X; then exit 0; else exit 1; fi'],
                             env={"PATH": os.environ["PATH"], "X": value}, capture_output=True, text=True)
        assert run.returncode == code, (value, run.returncode, run.stderr)
        assert (code == 2) == ("X is a switch" in run.stderr)
