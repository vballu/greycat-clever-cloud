"""A lost lock kills whatever writes at once, with a fake GreyCat.

Once the lease has passed to another instance, that instance may already be writing to the storage. The launcher does
not let its own GreyCat finish writing (TERM, then up to GC_STOP_TIMEOUT_SECONDS): it sends KILL as soon as it
sees the loss. Two writers then coexist for the detection time alone: the watcher's second between two heartbeats.

- A GreyCat that ignores TERM, serving or compacting, is killed within 2 s of the loss.
- A stale lease taken while the old GreyCat lives, end to end: instance a's lock keeper and watcher are frozen for
  longer than the expiry while its GreyCat lives on; instance b takes the stale lease and starts its GreyCat. Once
  they resume, the time both GreyCat processes live together is measured, and stays under 2 s."""
import os
import signal
import subprocess
import time

import pytest

from conftest import heartbeat_seen, holder, shown, taken_by_another
from test_run_lock_maintenance import app, launches, lock, protected_numbers, start, started, stop, wait_for  # noqa: F401
from test_run_lock_volume_failures import alive, slow_stop
from test_run_lock_kill_matrix import watchers

# the bound of the launcher's promise: a heartbeat every second, then KILL
WITHIN = 2.0
# how long the fake GreyCat would take to finish writing after TERM: much longer than WITHIN, shorter than the
# default stop bound (three expiries of 6 s), so that only a KILL on loss can end it within WITHIN
DRAIN = "25"


def dead_within(pid, seconds):
    """Seconds until the process `pid` has gone, or None if it is still alive after `seconds`."""
    began = time.monotonic()
    if wait_for(lambda: not alive(pid), seconds):
        return time.monotonic() - began
    return None


def keeper_of(launcher):
    """The process ID of the lock keeper (`lock.sh keep`) started by the launcher `launcher`."""
    listing = subprocess.run(["ps", "-axwwo", "pid=,pgid=,command="], capture_output=True, text=True, timeout=10).stdout
    for line in listing.splitlines():
        pid, pgid, command = line.split(None, 2)
        if int(pgid) == launcher and "lock.sh keep" in command:
            return int(pid)
    return None


def end_group(process):
    """Resumes and kills the whole group of a launch: its fake GreyCat, keeper and watcher included."""
    for sig in (signal.SIGCONT, signal.SIGKILL):
        try:
            os.killpg(process.pid, sig)
        except (ProcessLookupError, PermissionError):
            pass
    process.wait(timeout=15)


def test_a_lost_lock_kills_a_serving_greycat_that_ignores_term_within_two_seconds(app):
    slow_stop(app, DRAIN)
    first = start(app, "a", GC_LOCK_EXPIRY_SECONDS="6", GC_LOCK_HEARTBEAT_SECONDS="1")
    try:
        assert wait_for(lambda: len(started(app, "serve")) == 1 and (app / "pids.txt").exists())
        pid = int((app / "pids.txt").read_text().split()[0])
        assert heartbeat_seen(lock(app)), "the keeper did not send a heartbeat"
        began = time.monotonic()
        stopped = taken_by_another(lock(app), "b", lambda: not alive(pid), 5, expiry=6)
        took = time.monotonic() - began
        print(f"GreyCat of a stopped: {stopped} after {took:.2f} s; launches: {launches(app)}; lease: {shown(lock(app))}")
        assert stopped and took < WITHIN, f"the lock belongs to another instance and GreyCat of a still lived {took:.2f} s later"
        assert not [line for line in launches(app) if line.startswith("serve end")], "GreyCat finished its writes: it got TERM, not KILL"
    finally:
        end_group(first)


def test_a_lost_lock_kills_a_compaction_that_ignores_term_within_two_seconds(app):
    first = start(app, "a", GC_LOCK_EXPIRY_SECONDS="6", GC_LOCK_HEARTBEAT_SECONDS="1", GC_MAINTENANCE="defrag",
                  DEAF="1", DEFRAG_DURATION_SECONDS=DRAIN)
    try:
        assert wait_for(lambda: [line for line in launches(app) if line.startswith("defrag deaf")]), "the compaction did not set its TERM trap"
        # the run (`guarded`) and the fake GreyCat it started, both recorded as writing
        assert wait_for(lambda: len(protected_numbers(app)) >= 2), "the compaction is not recorded in the protected processes file"
        writers = [int(pid) for pid in protected_numbers(app)]
        assert heartbeat_seen(lock(app)), "the keeper did not send a heartbeat"
        began = time.monotonic()
        stopped = taken_by_another(lock(app), "b", lambda: not any(alive(pid) for pid in writers), 5, expiry=6)
        took = time.monotonic() - began
        print(f"compaction of a ({writers}) stopped: {stopped} after {took:.2f} s; launches: {launches(app)}")
        assert stopped and took < WITHIN, f"the lock belongs to another instance and the compaction of a still lived {took:.2f} s later"
        assert started(app, "serve") == [], "GreyCat was started on a storage that belongs to another instance"
    finally:
        end_group(first)


def test_a_lost_lock_seen_by_the_keeper_alone_kills_the_compaction_of_a_dead_launcher(app):
    """The launcher and the watcher are killed outright during a compaction that ignores TERM: only the keeper is left.
    It signals a recorded writer only if its start time is the one recorded, so both the run (`protect`) and its
    GreyCat (WRITER) carry theirs. When another instance takes the lease, the keeper kills both."""
    first = start(app, "a", GC_LOCK_EXPIRY_SECONDS="6", GC_LOCK_HEARTBEAT_SECONDS="1", GC_MAINTENANCE="defrag",
                  DEAF="1", DEFRAG_DURATION_SECONDS=DRAIN)
    try:
        assert wait_for(lambda: [line for line in launches(app) if line.startswith("defrag deaf")]), "the compaction did not set its TERM trap"
        assert wait_for(lambda: len(protected_numbers(app)) >= 2), "the compaction is not recorded in the protected processes file"
        writers = [int(pid) for pid in protected_numbers(app)]
        for pid in [first.pid, *watchers(first)]:
            os.kill(pid, signal.SIGKILL)
        assert heartbeat_seen(lock(app)), "the keeper no longer sends heartbeats"
        stopped = taken_by_another(lock(app), "b", lambda: not any(alive(pid) for pid in writers), 5, expiry=6)
        print(f"compaction of a ({writers}) stopped by the keeper alone: {stopped}; alive: "
              f"{[pid for pid in writers if alive(pid)]}")
        assert stopped, "the lock belongs to another instance and a writer of the dead launcher is still alive"
    finally:
        end_group(first)


def test_a_lock_lost_while_greycat_finishes_after_the_keeper_died_kills_it_within_two_seconds(app):
    """The keeper is killed outright: the watcher sends TERM and lets GreyCat finish, sending heartbeats in the keeper's
    place. That is the case where the lease expires most easily. If another instance takes it during this wait,
    the watcher must kill GreyCat at its next read, not let it finish beside the other instance."""
    slow_stop(app, DRAIN)
    first = start(app, "a", GC_LOCK_EXPIRY_SECONDS="6", GC_LOCK_HEARTBEAT_SECONDS="1")
    try:
        assert wait_for(lambda: len(started(app, "serve")) == 1 and (app / "pids.txt").exists())
        pid = int((app / "pids.txt").read_text().split()[0])
        assert heartbeat_seen(lock(app)), "the keeper did not send a heartbeat"
        keeper = keeper_of(first.pid)
        assert keeper, "the lock keeper of instance a was not found"
        os.kill(keeper, signal.SIGKILL)
        # heartbeats after the keeper's death come from the watcher's wait alone: GreyCat has had its TERM
        assert heartbeat_seen(lock(app)), "nobody sends heartbeats in the dead keeper's place"
        assert alive(pid), "GreyCat must still be finishing its writes"
        began = time.monotonic()
        stopped = taken_by_another(lock(app), "b", lambda: not alive(pid), 5, expiry=6)
        took = time.monotonic() - began
        print(f"GreyCat of a stopped: {stopped} after {took:.2f} s; launches: {launches(app)}; lease: {shown(lock(app))}")
        assert stopped and took < WITHIN, f"the lock belongs to another instance and GreyCat of a still lived {took:.2f} s later"
        assert not [line for line in launches(app) if line.startswith("serve end")], "GreyCat finished its writes: it was not killed"
    finally:
        end_group(first)


def test_a_stale_lease_taken_while_the_old_greycat_lives_overlaps_less_than_two_seconds(app):
    """A stale lease taken while the old GreyCat lives. Instance a serves; its keeper and its watcher, the two that send
    heartbeats, are frozen (a suspended instance, a stalled machine) for longer than the expiry, while its GreyCat goes
    on writing and ignores TERM. Instance b finds the lease stale, takes it and starts its GreyCat. Once resumed,
    instance a's watcher sends a heartbeat within the second, which meets b's entry: it must kill its GreyCat within
    the detection time, not let it finish its writes beside b's."""
    slow_stop(app, DRAIN)
    pids = app / "pids.txt"
    first = start(app, "a", GC_LOCK_EXPIRY_SECONDS="6", GC_LOCK_HEARTBEAT_SECONDS="1")
    second = None
    try:
        assert wait_for(lambda: len(started(app, "serve")) == 1 and pids.exists())
        old = int(pids.read_text().split()[0])
        assert heartbeat_seen(lock(app)), "the keeper did not send a heartbeat"
        keeper = keeper_of(first.pid)
        assert keeper, "the lock keeper of instance a was not found"
        frozen = [keeper, *watchers(first)]
        assert len(frozen) == 2, f"keeper and watcher of instance a: {frozen}"
        for pid in frozen:
            os.kill(pid, signal.SIGSTOP)
        second = start(app, "b", GC_LOCK_EXPIRY_SECONDS="6", GC_LOCK_HEARTBEAT_SECONDS="1", GC_TEST_LOCK_RETRY_SECONDS="1")
        assert wait_for(lambda: holder(lock(app)) == "b", 20), \
            f"instance b never took the lease: launches {launches(app)}, lease {shown(lock(app))}"
        assert alive(old), "a's GreyCat ended before b took the lease: nothing measured"
        # From the moment a resumes, it can see the loss: the overlap is counted from there until a's GreyCat has gone.
        for pid in frozen:
            os.kill(pid, signal.SIGCONT)
        overlap = dead_within(old, 5)
        print(f"b holds the storage while a's GreyCat lives for {overlap if overlap is None else round(overlap, 2)} s "
              f"after a resumed; launches: {launches(app)}; lease: {shown(lock(app))}")
        assert overlap is not None and overlap < WITHIN, \
            f"instance b holds the storage and a's GreyCat still writes: overlap {'over 5' if overlap is None else round(overlap, 2)} s"
        assert wait_for(lambda: len(pids.read_text().split()) >= 2, 20), f"instance b never started its GreyCat: {launches(app)}"
        assert alive(int(pids.read_text().split()[1])), "b's GreyCat must keep serving: the storage is its own"
    finally:
        if second is not None:
            end_group(second)
        end_group(first)
