"""The storage lock and the start script during a maintenance run, with a fake GreyCat.
A lost lock stops the maintenance run and prevents the start. The lock stays held while the maintenance run writes.
Inconsistent lock settings are refused. Two instances with the same name do not open the same storage.
This file also provides the fake GreyCat and the helpers of the other lock suites."""
import os
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

from conftest import bounded, heartbeat_seen, install_project, holder, lease, mark_of, protected, put_lease, released, remove_lease, shown, taken_by_another
from test_run import answers, free_port, without_start_check, write_answer  # noqa: F401

HERE = Path(__file__).resolve().parents[1]  # the launcher folder, deploy/launcher
# fake GreyCat: records its launches with the time. `defrag` lasts DEFRAG_DURATION_SECONDS seconds and, like a program
# that finishes writing before it exits, does not stop on the stop signal if DEAF=1. `serve` takes its port and answers,
# like a real one (`ANSWER` in test_run.py): run.sh stops the start of a GreyCat that does not answer.
# The words it writes to launches.txt ("begin", "end", "deaf") are shared with the other lock suites.
SERVE = 'if [ "$1" = "serve" ]; then exec python3 "$here/bin/answer.py" "$2"; fi'
FAKE = """#!/usr/bin/env bash
here="$(dirname "$0")/.."
echo "$1 begin $(date +%s)" >> "$here/launches.txt"
# like a real GreyCat, `serve` writes its storage: run.sh refuses an empty storage once the volume has served
if [ "$1" = "serve" ]; then : > gcdata/data_0.bin; fi
if [ "$1" = "serve" ]; then exec python3 "$here/bin/answer.py" "$2"; fi
if [ "$1" = "defrag" ]; then
  if [ "${DEAF:-}" != "1" ]; then exec sleep "${DEFRAG_DURATION_SECONDS:-30}"; fi
  trap '' TERM
  echo "defrag deaf $(date +%s)" >> "$here/launches.txt"
  sleep "${DEFRAG_DURATION_SECONDS:-30}"
  echo "defrag end $(date +%s)" >> "$here/launches.txt"
fi
"""


@pytest.fixture
def app(tmp_path):
    (tmp_path / "scripts").mkdir()
    for name in ("run.sh", "lock.sh", "switch.sh", "alive.sh"):
        shutil.copy(HERE / name, tmp_path / "scripts" / name)
    install_project(tmp_path / "scripts" / "project.sh")
    without_start_check(tmp_path)
    (tmp_path / "bin").mkdir()
    fake = tmp_path / "bin" / "greycat"
    fake.write_text(FAKE)
    fake.chmod(0o755)
    write_answer(tmp_path)
    return tmp_path


def start(app, instance, **extra):
    """Starts run.sh. The fake GreyCat's port is recorded in `process.port`."""
    env = {"PATH": os.environ["PATH"], "GC_STORE_DIR": "storage/v0", "LOCK_INSTANCE": instance,
           "GC_LOCK_EXPIRY_SECONDS": "20", "GC_LOCK_HEARTBEAT_SECONDS": "1", "GC_START_TIMEOUT_SECONDS": "20", "GC_PORT": str(free_port()), **extra}
    process = subprocess.Popen(["bash", str(app / "scripts" / "run.sh")], env=env, cwd=app, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, start_new_session=True)
    process.port = int(env["GC_PORT"])
    return process


def stop(process):
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    process.wait(timeout=15)


def wait_for(condition, seconds=15):
    # never past the test's deadline (conftest.py)
    deadline = time.time() + bounded(seconds)
    while time.time() < deadline:
        if condition():
            return True
        time.sleep(0.1)
    return False


def in_place(app, process):
    """The instance started by `start` is in place: its fake GreyCat is listening (it set its signal traps first), and
    its keeper has written at least one heartbeat. Fails saying what is missing."""
    assert wait_for(lambda: answers(process.port)), "the fake GreyCat is not listening: its signal traps are not set"
    assert heartbeat_seen(lock(app)), "the keeper did not send a heartbeat"


def launches(app):
    path = app / "launches.txt"
    return path.read_text().splitlines() if path.exists() else []


def started(app, what):
    return [line for line in launches(app) if line.startswith(f"{what} begin")]


def lock(app):
    return app / "storage" / "v0" / "instance.lock"


def deaf(app):
    """The deaf compaction (DEAF=1) has set its TERM trap."""
    return [line for line in launches(app) if line.startswith("defrag deaf")]


def protected_numbers(app):
    """The process IDs recorded in the launch's protected processes file, in the server folder, as text."""
    return [str(pid) for pid in protected(app)]


def test_greycat_is_not_started_after_the_lock_was_lost_during_maintenance(app):
    """The lock passes to another instance during compaction. The compaction is stopped. The script must not carry on:
    it would start `greycat serve` on a storage that belongs to the other instance."""
    first = start(app, "a", GC_MAINTENANCE="defrag")
    try:
        assert wait_for(lambda: started(app, "defrag"))
        taken_by_another(lock(app), "b", lambda: started(app, "serve") or first.poll() is not None, 20)
        time.sleep(1)  # a silence that must last: no GreyCat starts after the lock is lost
        print("launches:", launches(app), "; lease:", shown(lock(app)))
        assert started(app, "serve") == []
    finally:
        stop(first)


def test_the_lock_is_kept_while_a_maintenance_still_runs_after_the_stop_signal(app):
    """The platform sends the stop to the whole group during a compaction that takes a few seconds to finish writing.
    The lock must stay until the compaction ends, as it does for GreyCat."""
    first = start(app, "a", GC_MAINTENANCE="defrag", DEAF="1", DEFRAG_DURATION_SECONDS="8")
    try:
        # the deaf compaction has set its TERM trap, and the launcher has recorded it among the writers
        assert wait_for(lambda: deaf(app)), "the compaction did not set its TERM trap"
        assert wait_for(lambda: protected_numbers(app)), "the compaction is not recorded in the protected processes file"
        os.killpg(first.pid, signal.SIGTERM)
        freed = wait_for(lambda: released(lock(app)), 6)
        at = time.time()
        running = not any(line.startswith("defrag end") for line in launches(app))
        print(f"lock released: {freed}; compaction still running at that moment: {running}")
        # a second instance arrives: it must not start GreyCat while the compaction is writing
        second = start(app, "b")
        try:
            wait_for(lambda: started(app, "serve") or any(line.startswith("defrag end") for line in launches(app)), 12)
            print("launches:", launches(app), f"; lock released at {int(at)}")
            lines = launches(app)
            serve = [i for i, line in enumerate(lines) if line.startswith("serve begin")]
            end = [i for i, line in enumerate(lines) if line.startswith("defrag end")]
            assert not serve or (end and end[0] < serve[0]), "GreyCat of b started during a's compaction"
        finally:
            stop(second)
    finally:
        stop(first)


@pytest.mark.parametrize("expiry", ["0", "0x14", "UID"])
def test_a_strange_lock_expiry_never_lets_a_second_instance_in(app, expiry):
    """GC_LOCK_EXPIRY_SECONDS set to 0, in hexadecimal, or to the name of a shell variable: the second instance must not
    take the lock of a live instance. Refusing to start is acceptable, starting alongside is not."""
    first = start(app, "a")
    try:
        assert wait_for(lambda: len(started(app, "serve")) == 1)
        second = start(app, "b", GC_LOCK_EXPIRY_SECONDS=expiry)
        try:
            wait_for(lambda: len(started(app, "serve")) == 2 or second.poll() is not None, 20)
            print(f"GC_LOCK_EXPIRY_SECONDS={expiry}: launches {launches(app)}; lock held by {holder(lock(app))}")
            assert len(started(app, "serve")) == 1
        finally:
            stop(second)
    finally:
        stop(first)


def test_a_heartbeat_slower_than_the_lock_expiry_is_refused(app):
    """GC_LOCK_HEARTBEAT_SECONDS longer than a third of GC_LOCK_EXPIRY_SECONDS: a live instance's lease looks stale
    between two heartbeats, and a second instance would take it over. The setting is refused from the first instance
    on: it does not start."""
    first = start(app, "a", GC_LOCK_EXPIRY_SECONDS="9", GC_LOCK_HEARTBEAT_SECONDS="4")
    try:
        assert first.wait(timeout=20) == 1
        assert "at least three times GC_LOCK_HEARTBEAT_SECONDS" in first.stderr.read()
        assert started(app, "serve") == [] and lease(lock(app)) is None
    finally:
        stop(first)
    # the boundaries: an expiry of 6 s at least, three heartbeats per expiry, half the expiry covering a heartbeat and
    # 2 s, and one heartbeat every 5 s at most
    for expiry, every, starts in (("6", "1", True), ("5", "1", False), ("7", "2", False), ("15", "5", True),
                                  ("90", "6", False), ("20", "0", False), ("20", "x", False)):
        one = start(app, "a", GC_LOCK_EXPIRY_SECONDS=expiry, GC_LOCK_HEARTBEAT_SECONDS=every)
        try:
            if starts:
                assert wait_for(lambda: len(started(app, "serve")) == 1), (expiry, every)
            else:
                assert one.wait(timeout=20) == 1 and started(app, "serve") == [], (expiry, every)
                if expiry == "5":
                    # refused by run.sh before anything starts, not only by the keeper (lock.sh `keep`) later on
                    assert "GC_LOCK_EXPIRY_SECONDS must be a whole number of seconds between 6 and 86400" in one.stderr.read()
                if expiry == "7":
                    # a lone keeper would stop GreyCat at 3 s while its heartbeats, every 2 s, succeed
                    assert "must be at least 2 x (GC_LOCK_HEARTBEAT_SECONDS + 2 s) = 2 x (2 + 2) = 8 s" in one.stderr.read()
        finally:
            stop(one)
            (app / "launches.txt").unlink(missing_ok=True)
            remove_lease(lock(app))


def acquire(app, instance, mark):
    env = {"PATH": os.environ["PATH"], "LOCK_INSTANCE": instance, "LOCK_MARK": mark}
    return subprocess.run(["bash", str(HERE / "lock.sh"), "acquire", str(app / "t.lock"), "90"], env=env,
                          capture_output=True, text=True, timeout=30)


def test_the_same_name_does_not_open_the_storage_of_a_living_instance(app):
    """Two instances with the same name (no INSTANCE_ID, same host name: two pods of one StatefulSet, or two launches
    by hand): the second, with its own mark, must not take the lock while the first's lease is fresh."""
    assert acquire(app, "greycat-0", mark_of("first launch")).returncode == 0
    again = acquire(app, "greycat-0", mark_of("second launch"))
    print("second acquisition, same name, another mark:", again.returncode, again.stdout, again.stderr)
    assert again.returncode == 3


def test_the_output_of_a_maintenance_run_goes_to_the_maintenance_log_and_the_output(app):
    """The maintenance run is not started in a pipeline (its process ID must be known to the stop), and what it writes
    goes to the maintenance log and to the output."""
    fake = app / "bin" / "greycat"
    fake.write_text(FAKE.replace('if [ "$1" = "defrag" ]; then', 'if [ "$1" = "defrag" ]; then\n  echo "compaction: 3 zones"; echo "an error" >&2; exit 0'))
    first = start(app, "a", GC_MAINTENANCE="defrag")
    try:
        assert wait_for(lambda: started(app, "serve"))
        log = (app / "storage" / "v0" / "maintenance.log").read_text()
        assert "compaction: 3 zones" in log and "an error" in log and "compaction: finished" in log
        assert "compaction failed" not in log
    finally:
        os.killpg(first.pid, signal.SIGTERM)
        first.wait(timeout=15)
    assert "compaction: 3 zones" in first.stdout.read()
    # orderly stop: the lock is released
    assert wait_for(lambda: released(lock(app)), 5)


def test_a_missing_lease_is_shown_as_absent(tmp_path):
    """Displaying the lock does not make a test fail when there is no lease (never written, or removed by hand)."""
    marker = tmp_path / "instance.lock"
    assert shown(marker) == "absent"
    put_lease(marker, "a", 1)
    assert shown(marker)[:2] == ("a", 1)
