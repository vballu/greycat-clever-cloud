"""The lock and the start script facing races between instances, with a fake GreyCat.
Two acquisitions never both succeed, even when the volume is slow at the final step. A keeper killed outright does not
let a second instance in while GreyCat is writing. A frozen instance notices a takeover by another one with the same
name. A short read outage does not stop a lone instance."""
import os
import signal
import subprocess
import time

import pytest

from conftest import heartbeat_seen, mark_of, shown
from test_run_lock_maintenance import app, launches, lock, start, started, stop, wait_for  # noqa: F401
from test_run_lock_volume_failures import alive, slow_stop
from test_run import wait_or_fail

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # the launcher folder
SCRIPT = os.path.join(HERE, "lock.sh")


def slow_creation(folder, seconds):
    """A folder to put at the front of an instance's PATH: its first creation of an entry (`ln`) reaches the volume
    only after `seconds`, as on a volume that stops answering for a while. Later ones are immediate."""
    folder.mkdir()
    fake = folder / "ln"
    fake.write_text(f'#!/bin/bash\ncase "$*" in *"v1;held;"*)\n'
                    f'  if [ ! -e "{folder}/done" ]; then : > "{folder}/done"; sleep {seconds}; fi ;;\nesac\nexec /bin/ln "$@"\n')
    fake.chmod(0o755)
    return f"{folder}:{os.environ['PATH']}"


def group_members(group, word):
    """The process IDs in process group `group` whose command contains `word`."""
    listing = subprocess.run(["ps", "-axww", "-o", "pid=,pgid=,command="], capture_output=True, text=True).stdout
    found = []
    for line in listing.splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[1] == str(group) and word in parts[2]:
            found.append(parts[0])
    return found


def serve_spans(app):
    """(start, end) of each GreyCat started, from the fake GreyCat's log; end is None while it is still running."""
    begins = [int(line.split()[-1]) for line in launches(app) if line.startswith("serve begin")]
    ends = [int(line.split()[-1]) for line in launches(app) if line.startswith("serve end")]
    return begins, ends


# --- the race between reading the last entry and creating the next one -------------------------------------------

def test_two_acquisitions_never_both_succeed_when_the_volume_is_slow_at_the_final_step(tmp_path):
    """The acquisition reads the last entry, THEN creates the next one. The volume takes 4 s to perform this final
    step. Another acquisition meanwhile reads the same last entry and creates the same next one. Both acquisitions
    returning 0 would leave two instances each believing they were alone: only one may succeed."""
    marker = tmp_path / "volume" / "instance.lock"
    marker.parent.mkdir()
    slow_path = slow_creation(tmp_path / "slow", 4)
    slow = subprocess.Popen(["bash", SCRIPT, "acquire", str(marker), "90"], stderr=subprocess.PIPE, text=True,
                            env={"PATH": slow_path, "LOCK_INSTANCE": "slow", "LOCK_MARK": mark_of("slow")})
    try:
        # the slow one is at its final step: its creation has started (and takes 4 s)
        assert wait_for(lambda: (tmp_path / "slow" / "done").exists()), "the slow acquisition has not started its creation"
        quick = subprocess.run(["bash", SCRIPT, "acquire", str(marker), "90"], capture_output=True, text=True,
                               env={"PATH": os.environ["PATH"], "LOCK_INSTANCE": "quick", "LOCK_MARK": mark_of("quick")})
        code = slow.wait(timeout=20)
    finally:
        if slow.poll() is None:
            slow.kill()
    print("quick acquisition:", quick.returncode, quick.stderr.strip(), "; slow acquisition:", code, slow.stderr.read().strip(),
          "; lease:", shown(marker))
    assert not (quick.returncode == 0 and code == 0), "both acquisitions succeeded: two instances will open the storage"


# two lock acquisitions on a volume slow at the final step, then the retries of the slow one every 5 s
@pytest.mark.timeout(60)
def test_two_instances_never_run_greycat_together_when_the_volume_is_slow_at_the_final_step(app):
    """The same fault, end to end: two start scripts, the first slowed down when creating its entry. The second's
    GreyCat must not run beside the first's."""
    slow_stop(app, 3)
    slow_path = slow_creation(app / "slow", 4)
    first = start(app, "slow", PATH=slow_path, GC_LOCK_EXPIRY_SECONDS="6", GC_LOCK_HEARTBEAT_SECONDS="1")
    second = None
    try:
        assert wait_for(lambda: (app / "slow" / "done").exists()), "the slow acquisition has not started its creation"
        second = start(app, "quick", GC_LOCK_EXPIRY_SECONDS="6", GC_LOCK_HEARTBEAT_SECONDS="1")
        wait_for(lambda: len(started(app, "serve")) == 2, 20)
        # A GreyCat rightfully started after the other one is started after the other's recorded end: no further wait.
        begins, ends = serve_spans(app)
        print("launches:", launches(app))
        assert len(begins) < 2 or (ends and ends[0] <= begins[1]), \
            f"two GreyCat instances on the same storage: the second started at {begins[1]}, the first only finished writing at {ends[:1] or 'never'}"
    finally:
        if second is not None:
            stop(second)
        stop(first)


# --- the keeper killed outright ------------------------------------------------------------------------------------

def test_a_keeper_killed_outright_does_not_let_a_second_instance_in_while_greycat_still_writes(app):
    """"GreyCat never writes without someone keeping the lease." The keeper ignores TERM, INT, HUP, QUIT, PIPE,
    and stays when it gives up. If it is killed outright (KILL: the system's out-of-memory killer, operator error), the
    watcher stops GreyCat. If nobody sent heartbeats any more and GreyCat took longer to finish writing than the marker
    file had left to live, another instance would open the storage alongside it."""
    slow_stop(app, 14)
    first = start(app, "a", GC_LOCK_EXPIRY_SECONDS="6", GC_LOCK_HEARTBEAT_SECONDS="1")
    second = None
    try:
        assert wait_for(lambda: len(started(app, "serve")) == 1 and (app / "pids.txt").exists())
        assert heartbeat_seen(lock(app)), "the keeper did not send a heartbeat"
        keepers = group_members(first.pid, "lock.sh keep")
        assert keepers, "keeper not found"
        for pid in keepers:
            os.kill(int(pid), signal.SIGKILL)
        second = start(app, "b", GC_LOCK_EXPIRY_SECONDS="6", GC_LOCK_HEARTBEAT_SECONDS="1")
        # not asserted: what counts is the order of the spans below. Held under the test's time limit.
        wait_for(lambda: len(started(app, "serve")) == 2 or any(line.startswith("serve end") for line in launches(app)), 20)
        # a GreyCat of b rightfully started is started after the recorded end of a's: no further wait
        begins, ends = serve_spans(app)
        print("launches:", launches(app))
        assert len(begins) < 2 or (ends and ends[0] <= begins[1]), "b's GreyCat started while a's is still writing"
    finally:
        if second is not None:
            stop(second)
        stop(first)


# --- two instances with the same deliberately given name ------------------------------------------------------------

def test_a_frozen_instance_with_a_given_name_notices_that_another_one_with_the_same_name_took_over(app):
    """run.sh adds its process ID and a random number to the instance name, "so that the lease says which of the
    two holds it", unless LOCK_INSTANCE is given: it is "kept as it is". A variable set on the application applies to
    all its instances. The first is frozen for longer than the lease's expiry, and the second takes the storage
    under the same name. On resuming, the first reads its own name in the lease, but another launch mark: it sees the
    loss and stops its GreyCat, so that the two GreyCat instances never write together."""
    slow_stop(app, 0)
    first = start(app, "same-name", GC_LOCK_EXPIRY_SECONDS="6", GC_LOCK_HEARTBEAT_SECONDS="1")
    second = None
    try:
        assert wait_for(lambda: len(started(app, "serve")) == 1 and (app / "pids.txt").exists())
        pid = int((app / "pids.txt").read_text().split()[0])
        assert heartbeat_seen(lock(app)), "the keeper did not send a heartbeat"
        os.killpg(first.pid, signal.SIGSTOP)
        os.kill(pid, signal.SIGSTOP)
        second = start(app, "same-name", GC_LOCK_EXPIRY_SECONDS="6", GC_LOCK_HEARTBEAT_SECONDS="1")
        wait_or_fail(lambda: len(started(app, "serve")) == 2, second)
        os.kill(pid, signal.SIGCONT)
        os.killpg(first.pid, signal.SIGCONT)
        stopped = wait_for(lambda: not alive(pid), 10)
        print("GreyCat of the first instance stopped on resuming:", stopped, "; launches:", launches(app))
        assert stopped, "two GreyCat instances are writing to the same storage: the first instance does not see that it lost the lock"
    finally:
        for process in (first,):
            try:
                os.killpg(process.pid, signal.SIGCONT)
            except (ProcessLookupError, PermissionError):
                pass
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, UnboundLocalError):
            pass
        if second is not None:
            stop(second)
        stop(first)


# --- the patience of half an expiry also applies to reads -----------------------------------------------------------

def test_a_short_outage_of_reads_does_not_stop_a_lone_instance(app):
    """The keeper waits half the lease's expiry before giving up when the volume refuses writes. The same holds
    when the volume can no longer be read (the lease cannot be seen for 5 seconds): the keeper does not conclude
    after three reads that the storage has passed to another instance, and GreyCat is not stopped. Expiry 60 s, lone
    instance: nothing threatens the storage."""
    slow_stop(app, 0)
    first = start(app, "a", GC_LOCK_EXPIRY_SECONDS="60", GC_LOCK_HEARTBEAT_SECONDS="1")
    folder = lock(app).parent
    try:
        # the file exists before its process ID is written to it: the wait is on the ID, not on the file alone
        assert wait_for(lambda: len(started(app, "serve")) == 1 and (app / "pids.txt").exists()
                        and (app / "pids.txt").read_text().split())
        pid = int((app / "pids.txt").read_text().split()[0])
        assert heartbeat_seen(lock(app)), "the keeper did not send a heartbeat"
        os.chmod(folder, 0o000)          # the volume stops answering: neither reads nor writes
        time.sleep(5)                    # the length of the outage is what the test is about
        os.chmod(folder, 0o755)          # it comes back
        time.sleep(4)                    # a silence that must last: the instance carries on
        print("GreyCat alive after a 5 s outage:", alive(pid), "; script alive:", first.poll() is None)
        assert alive(pid) and first.poll() is None, "lone instance stopped by a 5 s outage, with a 60 s expiry"
    finally:
        os.chmod(folder, 0o755)
        stop(first)
