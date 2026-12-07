"""The lock and the start script facing volume failures, with a fake GreyCat.
A lost lock stops GreyCat, even when nobody reads the log. A keeper that gives up stays until GreyCat has really
ended. A short volume outage does not stop a lone instance. A lease dated in the future, a check that cannot be
started or an unreadable folder neither loses nor takes the lock wrongly."""
import os
import signal
import subprocess
import time

import pytest

from conftest import heartbeat_seen, holder, lease, mark_of, put_lease, shown, taken_by_another
from test_lock_lease import start_time
from test_run_lock_maintenance import SERVE, app, launches, lock, start, started, stop, wait_for  # noqa: F401

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # the launcher folder
SCRIPT = os.path.join(HERE, "lock.sh")


def slow_stop(app, seconds):
    """A GreyCat that records its process ID and, on the stop signal, takes `seconds` to finish writing."""
    fake = app / "bin" / "greycat"
    fake.write_text(fake.read_text().replace(
        SERVE, 'if [ "$1" = "serve" ]; then\n  echo $$ >> "$here/pids.txt"\n'
        f'  exec python3 "$here/bin/answer.py" "$2" HUP,TERM,INT,QUIT {seconds}\nfi'))
    assert "pids.txt" in fake.read_text(), fake.read_text()


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


@pytest.mark.parametrize("closed", [False, True])
def test_a_lost_lock_stops_greycat_even_when_nobody_reads_the_log(app, closed):
    """The lock passes to another instance: the watcher must stop GreyCat. It first writes "lock lost" to its standard
    error. If nobody reads that output any more (log pipe closed), the write fails, and under `set -e` the watcher
    would stop before sending the signal to GreyCat."""
    slow_stop(app, 0)
    first = start(app, "a", GC_LOCK_EXPIRY_SECONDS="6", GC_LOCK_HEARTBEAT_SECONDS="1")
    try:
        assert wait_for(lambda: len(started(app, "serve")) == 1 and (app / "pids.txt").exists())
        pid = int((app / "pids.txt").read_text().split()[0])
        assert heartbeat_seen(lock(app)), "the keeper did not send a heartbeat"
        if closed:
            first.stderr.close()
            first.stdout.close()
        # another instance has taken the storage (instance a frozen for longer than the expiry, for example)
        stopped = taken_by_another(lock(app), "b", lambda: not alive(pid), 12, expiry=6)
        print("output closed:", closed, "; GreyCat of a stopped:", stopped, "; lease:", shown(lock(app)))
        assert stopped, "the lock belongs to another instance and this instance's GreyCat is still writing"
    finally:
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, UnboundLocalError):
            pass
        try:
            os.killpg(first.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        first.wait(timeout=15)


# three missed heartbeats, then GreyCat's real end: the test lasts about 24 s
@pytest.mark.timeout(60)
def test_after_three_failed_heartbeats_nobody_enters_before_greycat_has_really_ended(app):
    """Three failed writes of the lease (volume unavailable for three seconds): the keeper gives up, the watcher
    stops GreyCat. But nobody refreshes the lease any more while GreyCat finishes writing: if it takes longer
    than the remaining expiry, a second instance opens the storage alongside it."""
    # The margins: with an expiry of 6 s and a 4 s outage, one second between the last heartbeat and the outage, and
    # another before the first successful attempt after it, the lease would reach 6 s and the second instance
    # would rightfully take it. Expiry 12 s, outage 7 s: the keeper gives up at 6 s, and the lease is never more
    # than 9 s old.
    slow_stop(app, 16)
    first = start(app, "a", GC_LOCK_EXPIRY_SECONDS="12", GC_LOCK_HEARTBEAT_SECONDS="1")
    second = None
    folder = lock(app).parent
    try:
        assert wait_for(lambda: len(started(app, "serve")) == 1)
        assert heartbeat_seen(lock(app)), "the keeper did not send a heartbeat"
        os.chmod(folder, 0o555)          # the volume refuses writes
        time.sleep(7)                    # the length of the outage is what this test is about
        os.chmod(folder, 0o755)          # it comes back
        second = start(app, "b", GC_LOCK_EXPIRY_SECONDS="12", GC_LOCK_HEARTBEAT_SECONDS="1")
        # a's GreyCat ends about 16 s after the watcher stops it: 30 s keeps the whole test under its 60 s limit
        wait_for(lambda: len(started(app, "serve")) == 2 or any(line.startswith("serve end") for line in launches(app)), 30)
        # a GreyCat of b rightfully started comes after the recorded end of a's, higher up in the log
        lines = launches(app)
        print("launches:", lines)
        serve = [i for i, line in enumerate(lines) if line.startswith("serve begin") or line.startswith("serve --")]
        end = [i for i, line in enumerate(lines) if line.startswith("serve end")]
        assert len(serve) < 2 or (end and end[0] < serve[1]), "GreyCat of b started while a's was still writing"
    finally:
        os.chmod(folder, 0o755)
        if second is not None:
            stop(second)
        stop(first)


def test_a_short_outage_of_the_volume_does_not_stop_a_lone_instance(app):
    """A lone instance with a fresh lease (expiry 30 s). The volume refuses writes for 4 seconds, then comes
    back. Nothing threatens the storage: the instance should carry on. The keeper gives up only after half the expiry
    without a heartbeat (15 s here): 4 s stays far below it."""
    slow_stop(app, 0)
    first = start(app, "a", GC_LOCK_EXPIRY_SECONDS="30", GC_LOCK_HEARTBEAT_SECONDS="1")
    folder = lock(app).parent
    try:
        assert wait_for(lambda: len(started(app, "serve")) == 1 and (app / "pids.txt").exists())
        pid = int((app / "pids.txt").read_text().split()[0])
        assert heartbeat_seen(lock(app)), "the keeper did not send a heartbeat"
        os.chmod(folder, 0o555)
        time.sleep(4)                    # the length of the outage is what this test is about
        os.chmod(folder, 0o755)
        time.sleep(4)                    # a silence that must last: the instance carries on
        print("GreyCat alive after a 4 s outage:", alive(pid), "; script alive:", first.poll() is None)
        assert alive(pid) and first.poll() is None, "lone instance stopped by a 4 s outage, with an expiry of 30 s"
    finally:
        os.chmod(folder, 0o755)
        stop(first)


def test_a_volume_mounted_on_the_storage_folder_holds_everything_the_launcher_writes(app):
    """With a volume mounted on the storage's own folder, a lease, `initialised` or markers written in its parent
    folder would lie on the instance's local disk: each machine would have its own lock, and two GreyCat instances
    would write the same storage during a redeployment. Everything the launcher writes lies in GC_STORE_DIR itself.
    A folder whose parent is elsewhere (`volume/x`), reached through a link (`storage/v0`), stands in for the volume:
    the database, the lease and the proof of service are all in `volume/x`, nothing lies beside the link, and a
    second instance started by the second name, the real path, waits for the same lock, then gives up, without
    starting GreyCat."""
    real = app / "volume" / "x"
    real.mkdir(parents=True)
    (app / "storage").mkdir()
    (app / "storage" / "v0").symlink_to(real)
    marker = real / "instance.lock"
    first = start(app, "a")
    second = None
    try:
        assert wait_for(lambda: len(started(app, "serve")) == 1), "the first instance did not serve"
        assert heartbeat_seen(marker), "no heartbeat in the folder the link leads to"
        assert wait_for(lambda: (real / "initialised").is_file()), "no proof of service in the folder of the volume"
        assert (real / "gcdata").is_dir() and not (real / "gcdata").is_symlink()
        assert os.readlink(app / "gcdata") == str((real / "gcdata").resolve())
        assert sorted(path.name for path in (app / "storage").iterdir()) == ["v0"], "a file was written beside the link"
        assert sorted(path.name for path in (app / "volume").iterdir()) == ["x"], "a file was written above the volume"
        second = start(app, "b", GC_STORE_DIR=str(real), GC_LOCK_EXPIRY_SECONDS="6", GC_TEST_LOCK_RETRY_SECONDS="1")
        assert second.wait(timeout=30) == 1
        errors = second.stderr.read()
        assert "another instance holds this storage" in errors, errors
        assert len(started(app, "serve")) == 1, launches(app)
        assert holder(marker) == "a"
    finally:
        if second is not None and second.poll() is None:
            stop(second)
        stop(first)


def test_a_volume_clock_that_stays_unreadable_stops_the_start_and_says_so(app, tmp_path):
    """A start that finds a lease and cannot read the volume's clock is
    refused (lock.sh, code 5): nothing shows that the lease in place is stale. run.sh tries again, as for a lock held by
    another instance; past its attempts, it stops with code 1 and says what is wrong and what to do, rather than
    "another instance holds this storage". GreyCat never starts. The volume's clock is made unreadable by a `stat`
    that fails, as GNU's does on a path that does not resolve."""
    from test_lock import FAILING_STAT
    fake = tmp_path / "unreadable-clock"
    fake.mkdir()
    # the device numbers stay readable: the launcher refuses a storage folder whose device it cannot read
    real = subprocess.run(["bash", "-c", "command -v stat"], capture_output=True, text=True).stdout.strip()
    devices = f'#!/usr/bin/env bash\nif [ "$2" = "%d" ]; then exec {real} "$@"; fi\n'
    (fake / "stat").write_text(FAILING_STAT.replace("#!/usr/bin/env bash\n", devices, 1))
    (fake / "stat").chmod(0o755)
    marker = lock(app)
    marker.parent.mkdir(parents=True, exist_ok=True)
    put_lease(marker, "a", expiry=90)
    second = start(app, "b", PATH=f"{fake}:{os.environ['PATH']}", GC_LOCK_EXPIRY_SECONDS="6", GC_TEST_LOCK_RETRY_SECONDS="1")
    try:
        assert second.wait(timeout=30) == 1
        errors = second.stderr.read()
        assert errors.count("the volume's clock cannot be read: nothing shows that the lease in place is stale") == 12, errors
        assert "another instance holds this storage" not in errors, errors
        assert "the volume's clock could not be read for" in errors, errors
        named = f"{(app / 'storage' / 'v0').resolve()}/instance.lock"
        assert f"a file created in {named} must have a readable modification time), then start again" in errors, errors
        assert not started(app, "serve"), launches(app)
        assert holder(marker) == "a"
    finally:
        if second.poll() is None:
            stop(second)


@pytest.mark.parametrize("ahead", [20, 30 * 86400], ids=["a few seconds", "a month"])
def test_an_entry_dated_in_the_future_keeps_the_storage_closed_and_says_so(app, ahead):
    """An entry dated after the volume's time: the volume's clock went back. The lease counts as recent until the
    volume's time passes its date plus the expiry: taking it could give the storage two writers, while refusing only
    closes it. The refusal names the entry, its date and the volume's time, so that someone can act (operations.md)."""
    marker = app / "t.lock"
    at = int(time.time()) + ahead
    put_lease(marker, "living", at, expiry=90)
    took = subprocess.run(["bash", SCRIPT, "acquire", str(marker), "90"], capture_output=True, text=True, timeout=30,
                          env={"PATH": os.environ["PATH"], "LOCK_INSTANCE": "b", "LOCK_MARK": mark_of("b")})
    print("acquisition:", took.returncode, took.stdout.strip(), took.stderr.strip())
    assert took.returncode == 8 and holder(marker) == "living"
    assert f"entry 1 of {marker} is dated {at}, after the volume's time " in took.stderr, took.stderr
    assert f"its lease counts as recent until {at + 90}, start refused" in took.stderr, took.stderr


def test_a_check_that_cannot_be_run_once_is_not_a_lost_lock(app):
    """The watcher sends a heartbeat every second by running `lock.sh verify`. If any exit code other than 0
    meant "lock lost", a command that could not be started once (process refused by the system for lack of memory,
    script file briefly unavailable) would stop GreyCat while the lease is still its own."""
    slow_stop(app, 0)
    first = start(app, "a", GC_LOCK_EXPIRY_SECONDS="30", GC_LOCK_HEARTBEAT_SECONDS="1")
    script = app / "scripts" / "lock.sh"
    try:
        assert wait_for(lambda: len(started(app, "serve")) == 1 and (app / "pids.txt").exists())
        pid = int((app / "pids.txt").read_text().split()[0])
        assert heartbeat_seen(lock(app)), "the keeper did not send a heartbeat"
        os.chmod(script, 0o000)      # the command cannot start, for two seconds
        time.sleep(2)                # the length of the failure is what this test is about
        os.chmod(script, 0o755)
        time.sleep(3)                # a silence that must last: GreyCat carries on
        print("GreyCat alive:", alive(pid), "; lock held by:", holder(lock(app)))
        assert alive(pid), "GreyCat stopped for 'lock lost' while the lease belongs to this instance"
    finally:
        os.chmod(script, 0o755)
        stop(first)


# --- the keeper that gives up, the unreadable folder -----------------------------------------------------------------

def test_the_keeper_that_gave_up_stays_until_greycat_has_ended(tmp_path):
    """The keeper on its own: when it gives up, it tells the launcher ("stop" file) and stays, trying again to send
    heartbeats, while a protected process is alive. Only then does it exit."""
    folder = tmp_path / "volume"
    folder.mkdir()
    marker, protected = folder / "t.lock", tmp_path / "protected"
    took = subprocess.run(["bash", SCRIPT, "acquire", str(marker), "12"], capture_output=True, text=True,
                          env={"PATH": os.environ["PATH"], "LOCK_INSTANCE": "a", "LOCK_MARK": mark_of("a")})
    assert took.returncode == 0
    # The writer here ignores the stop order, like a GreyCat finishing its writes: the keeper that gives up sends this
    # order itself, and a plain `sleep` would die of it at once.
    # Its own process group: stopped by its group ID, the shell and its `sleep` go together. Killed alone, the shell
    # would leave its `sleep` orphaned for five minutes, and verification would still find it at the end of the step.
    writer = subprocess.Popen(["bash", "-c", "trap '' TERM; sleep 300 & wait"], start_new_session=True)
    launcher = subprocess.Popen(["sleep", "300"])
    protected.write_text(f"{writer.pid} {start_time(writer.pid)}\n")
    keeper = subprocess.Popen(["bash", SCRIPT, "keep", str(marker), "1", "12", str(launcher.pid), str(protected)],
                              stderr=subprocess.PIPE, text=True, env={"PATH": os.environ["PATH"], "LOCK_INSTANCE": "a", "LOCK_MARK": mark_of("a")})
    flag = tmp_path / "protected.stop"
    try:
        assert heartbeat_seen(marker), "the keeper did not send a heartbeat"
        os.chmod(marker, 0o500)     # the lock folder can still be listed and read, no entry can be created in it
        assert wait_for(flag.exists, 15), "the keeper did not ask for GreyCat to stop"
        assert keeper.poll() is None
        os.chmod(marker, 0o700)
        # the volume is back, GreyCat finishes writing: the lease is renewed again, nobody comes in
        time.sleep(3)                # a silence that must last: the keeper stays and sends heartbeats
        assert keeper.poll() is None
        assert abs(lease(marker).time - time.time()) < 3
        refused = subprocess.run(["bash", SCRIPT, "acquire", str(marker), "6"], capture_output=True, text=True,
                                 env={"PATH": os.environ["PATH"], "LOCK_INSTANCE": "b", "LOCK_MARK": mark_of("b")})
        assert refused.returncode == 3
        # GreyCat has finished: the keeper leaves
        os.killpg(writer.pid, signal.SIGKILL)
        writer.wait()
        assert keeper.wait(timeout=10) == 4
    finally:
        os.chmod(marker, 0o700)
        try:
            os.killpg(writer.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        for process in (writer, launcher, keeper):
            if process.poll() is None:
                process.kill()


def test_a_lease_that_cannot_be_seen_is_not_taken_for_absent(tmp_path):
    """A lease is not treated as absent on a transient volume error. Acquisition needs two answers before it
    treats the lease as absent: the folder must be listable, and the lease absent from the listing. This
    test covers the first: a folder that cannot be listed stops the acquisition, with the lease intact. A
    transient error of the file test itself cannot be produced here."""
    folder = tmp_path / "volume"
    folder.mkdir()
    marker = folder / "t.lock"
    put_lease(marker, "living", expiry=90)
    os.chmod(folder, 0o300)      # the folder can be written and traversed, but no longer listed
    try:
        took = subprocess.run(["bash", SCRIPT, "acquire", str(marker), "90"], capture_output=True, text=True, timeout=30,
                              env={"PATH": os.environ["PATH"], "LOCK_INSTANCE": "b", "LOCK_MARK": mark_of("b")})
    finally:
        os.chmod(folder, 0o700)
    assert took.returncode == 7 and "cannot be listed" in took.stderr
    assert holder(marker) == "living"


def test_the_keeper_s_own_loop_reads_and_writes_nothing_on_the_volume(app):
    """The keeper reads the protected processes file and writes its `stop` file in its own loop, outside the heartbeat
    it sends in the background. On the volume, a server that stops answering on a `hard` mount would block that loop:
    the keeper would never reach its patience, and GreyCat would never get TERM. A local disk cannot make an open
    block, so the test checks where they lie, as in production: in the server folder, nothing beside the lock. The
    messages its heartbeats write while one is under way lie there too, beside the protected processes file. The
    lock folder then refuses every creation: the keeper gives up after half the expiry (3 s), and GreyCat is
    stopped."""
    slow_stop(app, 0)
    first = start(app, "a", GC_LOCK_EXPIRY_SECONDS="6", GC_LOCK_HEARTBEAT_SECONDS="1")
    folder = lock(app)
    try:
        assert wait_for(lambda: len(started(app, "serve")) == 1 and (app / "pids.txt").exists())
        pid = int((app / "pids.txt").read_text().split()[0])
        assert heartbeat_seen(folder), "the keeper did not send a heartbeat"
        protected = sorted(p.name for p in app.glob("gcdata.protected.*"))
        assert len(protected) == 2 and protected[1] == protected[0] + ".said", protected
        assert [p.name for p in folder.parent.glob(folder.name + "*")] == [folder.name], "a file of the lock beside it"
        folder.chmod(0o500)
        stopped = wait_for(lambda: not alive(pid), 10)
        print("GreyCat stopped:", stopped, "; launches:", launches(app))
        assert stopped, "the keeper never gave up: GreyCat never got TERM"
        assert [p.name for p in folder.parent.glob(folder.name + "*")] == [folder.name], "a file of the lock beside it"
    finally:
        folder.chmod(0o700)
        try:
            os.killpg(first.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        first.wait(timeout=10)
