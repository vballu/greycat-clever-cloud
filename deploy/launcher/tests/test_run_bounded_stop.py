"""The bounded stop of GreyCat by the start script (scripts/run.sh), with a fake GreyCat that ignores TERM.

A GreyCat that ignores TERM, on a first start on a slow FS Bucket for instance, would otherwise run for ever after
its start wait ran out, answering 200 on its port with no account set up, while the platform marks the deployment as
successful. The GC_STOP_TIMEOUT_SECONDS bound applies whether the lock keeper is alive or dead.
Expected behaviour: the launcher sends TERM, waits at most GC_STOP_TIMEOUT_SECONDS, sends KILL to the GreyCat it
started, releases the lock once GreyCat has really ended, and exits with a clear message. Settings shorten the delays;
every wait has a deadline and checks an observable state.
"""
import os
import signal
import subprocess
import threading
import time

import pytest

from conftest import released
from test_run import answers, app, free_port, start, stop, wait_for  # noqa: F401

# The fake GreyCat writes down its process ID, ignores TERM (the Python interpreter keeps a signal that was ignored when
# it started), then waits for the gate before it listens: the test opens the gate when it chooses. The wait is bounded
# (60 s), never endless.
DEAF = """#!/usr/bin/env bash
here="$(dirname "$0")/.."
echo "$@" >> "$here/launches.txt"
if [ "$1" = "serve" ]; then
  echo $$ > "$here/greycat.pid"
  trap '' TERM
  for _ in $(seq 1 600); do
    [ -e "$here/gate" ] && exec python3 "$here/bin/answer.py" "$2"
    sleep 0.1
  done
  exit 3
fi
"""

# The bound set in these tests: GC_STOP_TIMEOUT_SECONDS is at least GC_LOCK_EXPIRY_SECONDS, which is at least three
# intervals.
BOUND = 6
SETTINGS = {"GC_LOCK_EXPIRY_SECONDS": str(BOUND), "GC_LOCK_HEARTBEAT_SECONDS": "1", "GC_STOP_TIMEOUT_SECONDS": str(BOUND)}


def deaf(app):
    fake = app / "bin" / "greycat"
    fake.write_text(DEAF)
    fake.chmod(0o755)


def greycat_pid(app):
    path = app / "greycat.pid"
    assert wait_for(lambda: path.exists() and path.read_text().strip().isdigit(), 20), "the fake GreyCat has not started"
    return int(path.read_text())


def running(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def cleanup(app, first):
    """Stops the whole group, even if the launcher does not finish: KILL to the
    group, then to the fake GreyCat, which ignores TERM."""
    try:
        stop(first)
    except subprocess.TimeoutExpired:
        os.killpg(first.pid, signal.SIGKILL)
        first.wait(timeout=15)
    path = app / "greycat.pid"
    # the fake GreyCat, killed with the group, may end between the look and the signal
    if path.exists() and path.read_text().strip().isdigit() and running(int(path.read_text())):
        try:
            os.kill(int(path.read_text()), signal.SIGKILL)
        except ProcessLookupError:
            pass


def reader(process):
    """The launcher's error lines, read as they come in a separate thread."""
    said = []

    def read():
        for line in process.stderr:
            said.append(line)

    threading.Thread(target=read, daemon=True).start()
    return said


def ends_bounded(app, first, said, pid, port, code):
    """The launcher finishes within the bound, with the expected exit code; the fake GreyCat is killed, no longer
    answers, and the lock is released after it has ended."""
    assert wait_for(lambda: first.poll() is not None, BOUND + 20), (
        "the launcher waits endlessly for a GreyCat that ignores TERM:\n" + "".join(said))
    assert first.returncode == code, "".join(said)
    assert not running(pid), "the fake GreyCat is still alive"
    assert not answers(port), "the port still answers"
    assert released(app / "storage" / "v0" / "instance.lock"), "lock never released"
    assert wait_for(lambda: any("killed (KILL)" in line for line in said), 5), "".join(said)
    text = "".join(said)
    assert f"had not finished writing {BOUND} s after the stop order (GC_STOP_TIMEOUT_SECONDS)" in text, text
    assert f"KILL in {BOUND} s" in text, text


# start deadline (3 s), stop bound (6 s) and launcher exit, under load: about 15 s
@pytest.mark.timeout(60)
@pytest.mark.parametrize("failure", ["start timeout", "missing registrations"])
def test_a_failed_start_kills_a_greycat_that_ignores_term_within_the_bound(app, failure):
    """A start that fails after GreyCat was launched (GC_START_TIMEOUT_SECONDS exceeded, or a failed check of the main
    registrations): GreyCat ignores TERM and starts answering 200 on its port, yet the launcher kills it at
    GC_STOP_TIMEOUT_SECONDS, releases the lock and exits with a failure."""
    deaf(app)
    port = free_port()
    if failure == "missing registrations":
        # gate open: the fake GreyCat answers at once, but its `call` never says "registrations: complete"
        (app / "gate").write_text("")
        with open(app / "scripts" / "project.sh", "a") as project:
            project.write('\nPROJECT_START_CHECK="load_api::missing_registrations"\n')
    first = start(app, "a", GC_PORT=str(port), GC_START_TIMEOUT_SECONDS="3", **SETTINGS)
    try:
        said = reader(first)
        pid = greycat_pid(app)
        expected = "GreyCat did not answer within 3 s" if failure == "start timeout" else "registrations from main are missing"
        assert wait_for(lambda: any(expected in line for line in said), 30), "".join(said)
        # a slow start: GreyCat completes it after the deadline, and answers on its port
        (app / "gate").write_text("")
        assert wait_for(lambda: answers(port), BOUND - 1), "the fake GreyCat did not take its port"
        ends_bounded(app, first, said, pid, port, 1)
    finally:
        cleanup(app, first)


# fake GreyCat start, stop bound (6 s) and launcher exit, under load
@pytest.mark.timeout(60)
def test_a_stop_signal_kills_a_greycat_that_ignores_term_within_the_bound(app):
    """A normal stop by the platform (TERM to the group): GreyCat ignores TERM, the launcher kills it at
    GC_STOP_TIMEOUT_SECONDS, releases the lock and exits with 0 (the stop was requested)."""
    deaf(app)
    (app / "gate").write_text("")
    port = free_port()
    first = start(app, "a", GC_PORT=str(port), **SETTINGS)
    try:
        said = reader(first)
        pid = greycat_pid(app)
        assert wait_for(lambda: answers(port), 20), "the fake GreyCat did not take its port"
        os.killpg(first.pid, signal.SIGTERM)
        began = time.time()
        ends_bounded(app, first, said, pid, port, 0)
        assert time.time() - began >= BOUND - 1, "killed before the bound"
    finally:
        cleanup(app, first)
