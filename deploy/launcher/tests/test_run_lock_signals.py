"""The storage lock and the start script facing signals and the clock, with a fake GreyCat.
No usual stop signal leaves GreyCat writing without the lock. The lease runs on the volume's clock.
A launcher killed outright, a frozen instance or a transient volume failure never lets two instances write."""
import os
import signal
import subprocess
import time

import pytest

from conftest import heartbeat_seen, holder, lease, mark_of, put_lease, shown, taken_by_another
from test_run_lock_maintenance import SERVE, app, in_place, launches, lock, start, started, stop, wait_for  # noqa: F401
from test_run import wait_or_fail

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # the launcher folder


# the orderly stop after HUP, GreyCat included: the test lasts about 21 s
@pytest.mark.timeout(60)
def test_a_hangup_sent_to_the_group_does_not_leave_greycat_writing_without_the_lock(app):
    """SIGHUP sent to the whole group (the closed terminal of a launch by hand, or a supervisor that uses it): if the
    lock keeper ignored TERM and INT but not HUP, it would die, and the watcher too. A GreyCat finishing its writes (or
    ignoring HUP) would carry on without the lease being refreshed, and a second instance would take the lock."""
    # a GreyCat that takes 20 s to finish writing on the stop signal, and records its real end
    fake = app / "bin" / "greycat"
    fake.write_text(fake.read_text().replace(SERVE, 'if [ "$1" = "serve" ]; then exec python3 "$here/bin/answer.py" "$2" HUP,TERM 20; fi'))
    assert "HUP,TERM 20" in fake.read_text()
    # the stop bound (GC_STOP_TIMEOUT_SECONDS) defaults to 18 s here: raised to 30 s, above GreyCat's 20 s stop, so that
    # GreyCat ends on its own, without KILL
    first = start(app, "a", GC_LOCK_EXPIRY_SECONDS="6", GC_LOCK_HEARTBEAT_SECONDS="1", GC_STOP_TIMEOUT_SECONDS="30")
    second = None
    try:
        assert wait_for(lambda: len(started(app, "serve")) == 1)
        in_place(app, first)
        os.killpg(first.pid, signal.SIGHUP)
        time.sleep(1)  # the second instance arrives one second after the signal, while GreyCat finishes writing
        second = start(app, "b", GC_LOCK_EXPIRY_SECONDS="6", GC_LOCK_HEARTBEAT_SECONDS="1")
        wait_for(lambda: len(started(app, "serve")) == 2 or any(line.startswith("serve end") for line in launches(app)), 30)
        lines = launches(app)
        print("launches:", lines, "; lease:", shown(lock(app)))
        serve = [i for i, line in enumerate(lines) if line.startswith("serve begin")]
        end = [i for i, line in enumerate(lines) if line.startswith("serve end")]
        assert len(serve) < 2 or (end and end[0] < serve[1]), "GreyCat of b started while a's was still writing"
    finally:
        if second is not None:
            stop(second)
        stop(first)


# --- every usual stop signal, the real clock, deaths and transient failures ---------------------------------------

SCRIPT = os.path.join(HERE, "lock.sh")


def lock_sh(action, marker, *extra, instance="a", **env):
    return subprocess.run(["bash", SCRIPT, action, str(marker), *map(str, extra)], capture_output=True, text=True, timeout=60,
                          env={"PATH": os.environ["PATH"], "LOCK_INSTANCE": instance, "LOCK_MARK": mark_of(instance), **env})


def slow_stop(app, signals="HUP TERM INT QUIT"):
    """A GreyCat that takes 8 s to finish writing on any stop signal, and records its real end."""
    fake = app / "bin" / "greycat"
    # python ignores SIGPIPE from its start, as `trap "" PIPE` does
    fake.write_text(fake.read_text().replace(SERVE, f'if [ "$1" = "serve" ]; then exec python3 "$here/bin/answer.py" "$2" {",".join(signals.split())} 8; fi'))
    assert "answer.py\" \"$2\" " in fake.read_text()


@pytest.mark.parametrize("name", ["SIGHUP", "SIGQUIT", "SIGINT", "SIGTERM", "SIGPIPE"])
def test_no_usual_stop_signal_leaves_greycat_writing_without_the_lock(app, name):
    """The keeper, the watcher and the orderly stop hold for every usual stop signal sent to the group. Until GreyCat
    has finished, the lease is refreshed and nobody comes in. SIGPIPE stops nothing: GreyCat carries on, and so
    does the lock."""
    slow_stop(app)
    first = start(app, "a", GC_LOCK_EXPIRY_SECONDS="6", GC_LOCK_HEARTBEAT_SECONDS="1")
    second = None
    try:
        assert wait_for(lambda: len(started(app, "serve")) == 1)
        in_place(app, first)
        os.killpg(first.pid, getattr(signal, name))
        time.sleep(1)  # the second instance arrives one second after the signal, while GreyCat finishes writing
        second = start(app, "b", GC_LOCK_EXPIRY_SECONDS="6", GC_LOCK_HEARTBEAT_SECONDS="1")
        if name == "SIGPIPE":
            time.sleep(8)  # a silence that must last: SIGPIPE stops nothing
            assert first.poll() is None and len(started(app, "serve")) == 1
            assert holder(lock(app)) == "a"
            return
        # GreyCat takes 8 s to finish, and the second instance tries again every 5 s: 10.5 s at rest. The whole test
        # takes about 12 s under load, within the 20 s of the wait.
        wait_or_fail(lambda: len(started(app, "serve")) == 2, second)
        lines = launches(app)
        serve = [i for i, line in enumerate(lines) if line.startswith("serve begin")]
        end = [i for i, line in enumerate(lines) if line.startswith("serve end")]
        assert end and end[0] < serve[1], lines
    finally:
        if second is not None:
            stop(second)
        stop(first)


@pytest.mark.parametrize("name", ["SIGINT", "SIGQUIT"])
def test_a_script_launched_by_the_tests_can_trap_int_and_quit(name):
    """The prerequisite of the signal test: a bash started by a test traps INT and QUIT. A suite started in the
    background by a non-interactive shell receives them as ignored, and bash cannot trap a signal ignored on entry:
    the signal test would then fail for SIGINT and SIGQUIT (conftest.py restores their ordinary handling)."""
    number = int(getattr(signal, name))
    done = subprocess.run(["bash", "-c", f"trap 'exit 7' {name[3:]}; kill -{number} $$; sleep 2; exit 0"], timeout=30)
    assert done.returncode == 7


def test_the_real_clock_goes_through_the_whole_lock(tmp_path):
    """The lock through the real path, with the volume's clock: an entry's date is the time the volume gave it. It has
    10 digits, the keeper's heartbeats keep the lease fresh for longer than its expiry, and a lease whose last entry is
    older than its expiry is taken over."""
    marker = tmp_path / "t.lock"
    assert lock_sh("acquire", marker, 3).returncode == 0
    found = lease(marker)
    assert found.name == "a" and found.expiry == 3 and found.mark == mark_of("a") and not found.released \
        and len(str(found.time)) == 10 and abs(found.time - time.time()) < 5
    refused = lock_sh("acquire", marker, 3, instance="b")
    assert refused.returncode == 3 and "s ago: start refused" in refused.stderr
    put_lease(marker, "a", time.time() - 10, expiry=3)
    assert lock_sh("acquire", marker, 3, instance="b").returncode == 0
    # the keeper of b sends heartbeats on the real clock, and the lease holds for longer than its expiry
    keeper = subprocess.Popen(["bash", SCRIPT, "keep", str(marker), "1", "6"], stderr=subprocess.PIPE, text=True,
                              env={"PATH": os.environ["PATH"], "LOCK_INSTANCE": "b", "LOCK_MARK": mark_of("b")})
    try:
        time.sleep(7)  # longer than the expiry (6 s): the lease holds while the keeper sends heartbeats
        assert abs(lease(marker).time - time.time()) < 3
        assert lock_sh("acquire", marker, 3, instance="c").returncode == 3
    finally:
        keeper.send_signal(signal.SIGUSR1)
        keeper.wait(timeout=10)
    assert lock_sh("verify", marker, instance="c").returncode == 4


def test_a_launcher_killed_outright_does_not_leave_a_keeper_sending_heartbeats_for_ever(app):
    """`run.sh` killed outright (SIGKILL) does not leave an orphaned keeper sending heartbeats endlessly, which would
    close the storage to every other instance. The keeper knows its launcher and what writes: it keeps the lock while
    GreyCat is alive, then releases it."""
    first = start(app, "a", GC_LOCK_EXPIRY_SECONDS="6", GC_LOCK_HEARTBEAT_SECONDS="1")
    second = None
    try:
        assert wait_for(lambda: len(started(app, "serve")) == 1)
        assert heartbeat_seen(lock(app)), "the keeper did not send a heartbeat"
        os.kill(first.pid, signal.SIGKILL)
        first.wait(timeout=10)
        # GreyCat is still alive (orphaned): the lease stays, and stays fresh
        time.sleep(4)  # a silence that must last: the orphaned keeper still sends heartbeats
        found = lease(lock(app))
        assert found.name == "a" and abs(found.time - time.time()) < 3
        second = start(app, "b", GC_LOCK_EXPIRY_SECONDS="6", GC_LOCK_HEARTBEAT_SECONDS="1")
        time.sleep(4)  # a silence that must last: the second instance does not come in
        assert len(started(app, "serve")) == 1
        # GreyCat finally stops: the keeper releases the lock, and the second instance starts
        for line in subprocess.run(["ps", "-axww", "-o", "pid,pgid,command"], capture_output=True, text=True).stdout.splitlines():
            pid, pgid, *command = line.split()
            if pgid == str(first.pid) and any(word.endswith("/answer.py") for word in command):
                os.kill(int(pid), signal.SIGKILL)
        # 10 s, far above the time at rest, as the 8 s of silences above already count towards the test's 30 s
        wait_or_fail(lambda: len(started(app, "serve")) == 2, second, 10)
        assert wait_for(lambda: holder(lock(app)) == "b", 10)
    finally:
        if second is not None:
            stop(second)
        stop(first)


def test_an_instance_frozen_longer_than_its_lock_expiry_stops_greycat_when_it_wakes(app):
    """An instance frozen for longer than its lease's expiry (suspended machine) loses it, another one starts,
    and the first resumes where it was. Its keeper would only notice at its next heartbeat (up to
    GC_LOCK_HEARTBEAT_SECONDS seconds). The watcher sends a heartbeat every second: GreyCat is stopped within seconds of
    resuming.
    Known limit: GreyCat itself resumes with the other processes, and can write during those seconds."""
    first = start(app, "a", GC_LOCK_EXPIRY_SECONDS="15", GC_LOCK_HEARTBEAT_SECONDS="5")
    second = None
    try:
        assert wait_for(lambda: len(started(app, "serve")) == 1)
        assert heartbeat_seen(lock(app)), "the keeper did not send a heartbeat"
        os.killpg(first.pid, signal.SIGSTOP)
        # another instance takes the stale lease
        put_lease(lock(app), "b", expiry=15)
        os.killpg(first.pid, signal.SIGCONT)
        resumed = time.time()
        # a heartbeat the frozen processes had under way lands on resuming, before or after the other instance's entry
        assert taken_by_another(lock(app), "b", lambda: first.poll() is not None, 10, expiry=15)
        assert time.time() - resumed < 4
        assert "lock lost: stopping GreyCat" in first.stderr.read()
        # it did not take the other instance's lease with it on exit
        assert holder(lock(app)) == "b"
    finally:
        try:
            os.killpg(first.pid, signal.SIGCONT)
        except (ProcessLookupError, PermissionError):
            pass
        stop(first)


def test_a_transient_failure_of_the_volume_does_not_kill_the_keeper(tmp_path):
    """A failed heartbeat (volume briefly unavailable) does not make the keeper exit: the instance does not stop for a
    one-second failure. It tries again every second, and gives up only when the lease nears the end of its expiry:
    half its expiry without a heartbeat, not a fixed number of seconds."""
    marker = tmp_path / "volume" / "t.lock"
    marker.parent.mkdir()
    assert lock_sh("acquire", marker, 12).returncode == 0
    keeper = subprocess.Popen(["bash", SCRIPT, "keep", str(marker), "1", "12"], stderr=subprocess.PIPE, text=True,
                              env={"PATH": os.environ["PATH"], "LOCK_INSTANCE": "a", "LOCK_MARK": mark_of("a")})
    try:
        assert heartbeat_seen(marker), "the keeper did not send a heartbeat"
        marker.chmod(0o500)     # the lock folder can still be listed and read, no entry can be created in it
        time.sleep(2.2)         # the length of the failure is what this test is about
        marker.chmod(0o700)
        # The test waits for a fact, a heartbeat written after the volume came back, not for a fixed duration. On a
        # loaded machine the keeper may send only one heartbeat in 2.5 s, and the measurement that follows would start
        # from an already old heartbeat.
        back = time.time()
        deadline = back + 30
        while lease(marker).time < int(back) + 1 and time.time() < deadline:
            time.sleep(0.1)
        assert keeper.poll() is None
        assert abs(lease(marker).time - time.time()) < 3
        # a failure lasting longer than half the expiry (6 s): the keeper gives up, so that the instance stops before
        # another one can treat its lease as stale
        # The lower bound is measured from where the keeper measures it, not from the failure. The keeper counts in
        # whole seconds from its last successful heartbeat, which may date from one second before the failure: 3 s
        # since the failure are not guaranteed. It does not give up before half the expiry (6 s) since the last
        # heartbeat, read here before the failure. A heartbeat sent between this read and the failure only lengthens
        # the measured duration. The keeper dates a heartbeat at its start, in whole seconds: it may give up up to 1 s
        # before half the expiry counted from the date of the entry.
        last_heartbeat = lease(marker).time
        marker.chmod(0o500)
        started_at = time.time()
        assert keeper.wait(timeout=15) == 4
        ended = time.time()
        assert ended - last_heartbeat >= 5, f"the keeper gave up {ended - last_heartbeat:.2f} s after its last heartbeat, before half the expiry"
        assert ended - started_at < 10
        assert "no heartbeat for 6 s: this instance must stop" in keeper.stderr.read()
    finally:
        marker.chmod(0o700)
        if keeper.poll() is None:
            keeper.kill()
