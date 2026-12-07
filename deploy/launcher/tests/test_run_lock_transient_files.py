"""The lock and the start script: what is left in and next to the lock folder, with the fake GreyCat of the other
suites. The lock is released after GreyCat ends, even when the protected processes file has been deleted. A GreyCat
slow to stop is waited for, with the lock held, up to the GC_STOP_TIMEOUT_SECONDS bound. Protected processes files and
clock probes do not pile up over launches killed outright. The waits are generous bounds, and the expiries are short."""
import os
import signal
import time

import pytest

from test_run_lock_maintenance import app, launches, lock, protected_numbers, start, started, stop, wait_for  # noqa: F401
from test_run_lock_volume_failures import slow_stop
from test_run_lock_races import group_members
from test_run_lock_kill_matrix import age, greycat_pid, kill_all, trio, watchers
from test_run_lock_protected_and_clock import kill_pids, protected_file, running
from conftest import heartbeat_seen, released
from test_run import wait_or_fail


def beside(app):
    """Everything the lock has written next to the lock folder, the folder included."""
    return sorted(p.name for p in lock(app).parent.glob(lock(app).name + "*"))


# --- protected processes file deleted, launcher killed outright: the lock is released after GreyCat ---------------

@pytest.mark.parametrize("erased", [False, True], ids=["file in place", "file deleted"])
def test_the_lock_is_released_once_greycat_ended_even_when_the_protected_file_was_deleted(app, erased):
    """The keeper remembers what it read from the protected processes file; a missing file means "I do not know".
    The file can disappear while the launcher is alive (a clean-up in the volume's folder, a batch of `protected.*`
    removed by another launch), and the launcher can then be killed outright. The keeper then keeps the lock while
    GreyCat is alive, but not after it ends: it does not send heartbeats for ever, which would close the storage to
    every instance.
    Once GreyCat has finished, the lock is released, whether the file is there or not."""
    slow_stop(app, 1)
    first, pid, keepers, _ = trio(app)
    try:
        # the keeper has read GreyCat's process ID from the protected processes file: it is there, then two heartbeats
        # (a full round of the keeper after the write)
        assert wait_for(lambda: str(pid) in protected_numbers(app), 20), "GreyCat is not recorded among the protected processes"
        assert heartbeat_seen(lock(app), times=2), "the keeper did not send a heartbeat"
        if erased:
            for path in protected_file(app):
                path.unlink()
        os.kill(first.pid, signal.SIGKILL)       # the launcher killed outright
        first.wait(timeout=10)
        time.sleep(3)                             # a silence that must last: the keeper sees the launcher dead; GreyCat still runs
        assert running(pid) and not released(lock(app)), "the lock must hold while GreyCat is alive"
        os.kill(pid, signal.SIGTERM)             # GreyCat stops (on its own, or stopped by the operator)
        # GreyCat ends 1 s after TERM, and the keeper releases at its next round: both bounds keep the test, which has
        # the suite's 30 s limit, failing on its own message
        assert wait_for(lambda: not running(pid), 10)
        freed = wait_for(lambda: released(lock(app)), 15)
        left = [h for h in keepers if running(h)]
        print(f"lock released: {freed}; keepers still alive: {left}; next to the lease: {beside(app)}"
              + f"; lease age: {age(app)} s")
        assert freed, (f"GreyCat finished 15 s ago, keeper {left} still sends heartbeats (lease {age(app)} s old): the "
                       "storage is closed to every instance")
    finally:
        kill_pids(group_members(first.pid, "") + [pid])
        kill_all(first, pid)


# --- a GreyCat that does not finish after the stop order, keeper alive ---------------------------------------------

# GreyCat takes 90 s to end after the stop order, the GC_STOP_TIMEOUT_SECONDS bound is 30 s, and the test checks that
# the lock is held for 15 s and then 8 s more, before the bound: these durations are what the test is about
@pytest.mark.timeout(100)
def test_a_greycat_that_does_not_end_after_the_stop_order_is_waited_for_with_the_lock_held_until_the_bound(app):
    """Reference case: GreyCat takes 90 s to end after the stop order. The launcher waits for it and the lock keeper
    sends heartbeats: 23 s after the order (before `GC_STOP_TIMEOUT_SECONDS`, 30 s here), the launcher, the lock keeper
    and GreyCat are alive, and the lease is fresh. A second instance does not come in.
    Then the bound passes: GreyCat is killed (KILL), the launcher exits and releases the lock, and the second instance
    comes in. Without the bound while the keeper is alive, a GreyCat that ignores TERM would make the launcher wait
    for ever."""
    slow_stop(app, 90)
    first, pid, keepers, _ = trio(app, GC_STOP_TIMEOUT_SECONDS="30")
    second = None
    try:
        os.kill(first.pid, signal.SIGTERM)
        time.sleep(15)  # less than GC_STOP_TIMEOUT_SECONDS: the duration is what the test is about
        second = start(app, "b", GC_LOCK_EXPIRY_SECONDS="6", GC_LOCK_HEARTBEAT_SECONDS="1")
        time.sleep(8)   # a silence that must last: the second instance does not get in
        print(f"23 s after the order: launcher {first.poll()}, GreyCat {running(pid)}, keepers {[running(h) for h in keepers]}, "
              f"lease age {age(app)} s, launches {launches(app)}")
        assert first.poll() is None and running(pid) and all(running(h) for h in keepers)
        assert not released(lock(app)) and age(app) < 6
        assert len(started(app, "serve")) == 1, "a second instance got in while GreyCat was finishing"
        # the bound passes: GreyCat killed, launcher gone, and the second instance comes in only after GreyCat has ended
        assert wait_for(lambda: first.poll() is not None, 30), "the launcher waits endlessly for a GreyCat that does not finish"
        assert not running(pid), "GreyCat is still alive after the bound"
        assert wait_for(lambda: len(started(app, "serve")) == 2, 30), launches(app)
    finally:
        kill_pids(group_members(first.pid, "") + [pid])
        kill_all(first, pid, second)


# --- nothing piles up next to the lease over launches killed outright ------------------------------------------

# launches killed outright one after another, each one waited for: the test lasts about 22 s
@pytest.mark.timeout(60)
def test_nothing_piles_up_beside_the_lock_over_launches_killed_outright(app):
    """The protected processes file and the date of the last heartbeat (`gcdata.renewed.<mark>`) live
    in the server folder, under each launch's name. Three launches killed outright (the whole process group), then a
    fourth stopped in an orderly way: no earlier one of those files remains while the fourth runs, nothing at all after
    it stops (not even the aside of a date whose write was cut short), and nothing is ever written beside the lock
    folder."""
    slow_stop(app, 0)
    seen = []
    for turn in range(3):
        first = start(app, f"i{turn}", GC_LOCK_EXPIRY_SECONDS="6", GC_LOCK_HEARTBEAT_SECONDS="1")
        wait_or_fail(lambda: len(started(app, "serve")) == turn + 1 and len(protected_file(app)) >= 1, first)
        assert heartbeat_seen(lock(app)), "the keeper did not send a heartbeat"
        seen.append(beside(app))
        members = group_members(first.pid, "")
        os.killpg(first.pid, signal.SIGKILL)
        first.wait(timeout=10)
        kill_pids(members)
    last = start(app, "last", GC_LOCK_EXPIRY_SECONDS="6", GC_LOCK_HEARTBEAT_SECONDS="1", GC_TEST_LOCK_RETRY_SECONDS="1")
    try:
        wait_or_fail(lambda: len(started(app, "serve")) == 4, last)
        assert wait_for(lambda: len(protected_file(app)) >= 1, 20)
        assert heartbeat_seen(lock(app)), "the keeper did not send a heartbeat"
        running_now = beside(app)
        renewed_now = [path.name for path in app.glob("gcdata.renewed.*") if len(path.name) == len("gcdata.renewed.") + 32]
        # the aside of a date whose write was cut short between its creation and its rename (`renewed_at`)
        for name in renewed_now:
            (app / f"{name}.Ab12Cd").write_text("1000\n")
        protected_now = protected_file(app)
        os.kill(last.pid, signal.SIGTERM)
        last.wait(timeout=30)
        after = beside(app)
        print(f"next to the lease, during each killed launch: {seen}; during the fourth: {running_now}; after it stopped: {after}")
        assert len(protected_now) == 1 and protected_file(app) == [], protected_now
        assert len(renewed_now) == 1 and list(app.glob("gcdata.renewed.*")) == [], renewed_now
        assert all(names == [lock(app).name] for names in seen + [running_now])
        assert after == [lock(app).name] and released(lock(app))
    finally:
        kill_pids(group_members(last.pid, ""))
        stop(last)


def test_the_transient_files_left_by_an_instance_killed_outright_are_removed_by_the_next_acquisition(app):
    """An instance killed outright between creating a clock probe and removing it leaves it in the lock folder: the
    next acquisition removes it. The test places this leftover itself, then starts an instance and stops it in an
    orderly way: only entries remain in the folder, and nothing beside it."""
    lock(app).mkdir(parents=True, exist_ok=True)
    left = [lock(app) / "clock.wFsbGww0"]
    for path in left:
        path.write_text("")
    slow_stop(app, 0)
    first = start(app, "a", GC_LOCK_EXPIRY_SECONDS="6", GC_LOCK_HEARTBEAT_SECONDS="1")
    try:
        wait_or_fail(lambda: len(started(app, "serve")) == 1 and len(protected_file(app)) == 1, first)
        assert not any(path.exists() for path in left), beside(app)
        os.kill(first.pid, signal.SIGTERM)
        first.wait(timeout=30)
        assert beside(app) == [lock(app).name] and released(lock(app))
        assert all(name.isdigit() for name in os.listdir(lock(app))), os.listdir(lock(app))
    finally:
        kill_pids(group_members(first.pid, ""))
        stop(first)
