"""The lock during a slow stop, and during maintenance."""
import os
import signal
import time

import pytest

from conftest import taken_by_another
from test_run import app, log_lines, launches, start, stop, wait_for  # noqa: F401

VERY_SLOW_STOP = """#!/usr/bin/env bash
# fake GreyCat that takes 12 seconds to stop, longer than the lease's expiry
log="$(dirname "$0")/../log.txt"
echo "$@" >> "$(dirname "$0")/../launches.txt"
if [ "$1" = "serve" ]; then
  # the trap comes before the "start" line: the test sends TERM as soon as it reads that line (under load, a TERM
  # arriving between the two would kill the fake without a "stop" line)
  trap 'sleep 12; echo "stop $LOCK_INSTANCE $(date +%s)" >> "$log"; exit 0' TERM
  echo "start $LOCK_INSTANCE $(date +%s)" >> "$log"
  # bounded (300 s), never endless: the test stops it long before
  for _ in $(seq 1 3000); do sleep 0.1; done
fi
"""

SLOW_DEFRAG = """#!/usr/bin/env bash
log="$(dirname "$0")/../log.txt"
echo "$@" >> "$(dirname "$0")/../launches.txt"
if [ "$1" = "defrag" ]; then
  echo "defrag-start $(date +%s)" >> "$log"
  sleep 6
  echo "defrag-end $(date +%s)" >> "$log"
fi
if [ "$1" = "serve" ]; then exec sleep 300; fi
"""


def fake(app, text):
    f = app / "bin" / "greycat"
    f.write_text(text)
    f.chmod(0o755)


# a fake GreyCat that takes 12 s to stop, longer than the lease's expiry: the test lasts about 25 s
@pytest.mark.timeout(60)
def test_a_greycat_slower_to_stop_than_the_lock_expiry_is_never_beside_another(app):
    """The platform sends TERM to the whole process group: `lock.sh keep` keeps refreshing the lease while GreyCat
    drains. Without it, a second instance would start past the expiry."""
    fake(app, VERY_SLOW_STOP)
    # the stop bound (GC_STOP_TIMEOUT_SECONDS) defaults to 12 s here: raised to 30 s, above GreyCat's 12 s stop, so that
    # GreyCat ends on its own, without KILL
    first = start(app, "a", GC_LOCK_EXPIRY_SECONDS="6", GC_STOP_TIMEOUT_SECONDS="30")
    second = None
    try:
        assert wait_for(lambda: log_lines(app, "start"))
        os.killpg(first.pid, signal.SIGTERM)
        second = start(app, "b", GC_LOCK_EXPIRY_SECONDS="6")
        wait_for(lambda: len(log_lines(app, "start")) == 2, 20)
        wait_for(lambda: log_lines(app, "stop a"), 20)
        starts = {line.split()[1]: int(line.split()[2]) for line in log_lines(app, "start")}
        stopped_a = int(log_lines(app, "stop a")[0].split()[2])
        # b must start only after a has fully stopped
        assert "b" not in starts or starts["b"] >= stopped_a, f"b starts at {starts.get('b')}, a stops at {stopped_a}"
    finally:
        if second is not None:
            stop(second)
        first.wait(timeout=30)


def test_a_maintenance_run_stops_when_the_lock_is_lost(app):
    """GC_MAINTENANCE=defrag (or restore) runs before the lock watcher exists: without the keeper, the lock could pass
    to another instance while the compaction goes on writing to the storage. The run stops once the lock is lost."""
    fake(app, SLOW_DEFRAG)
    first = start(app, "a", GC_MAINTENANCE="defrag")
    try:
        assert wait_for(lambda: log_lines(app, "defrag-start"))
        lock = app / "storage" / "v0" / "instance.lock"
        stolen = time.time()
        taken_by_another(lock, "b", lambda: log_lines(app, "defrag-end"), 15)
        ended = log_lines(app, "defrag-end")
        assert not ended or int(ended[0].split()[1]) < stolen, "the compaction finished after the lock was lost"
    finally:
        stop(first)
