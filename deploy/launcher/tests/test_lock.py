"""Tests of the storage lock (scripts/lock.sh), its actions one by one.

Two GreyCat instances that open the same storage during a redeployment can make a large graph unreadable. The lock
refuses to start a second instance. The races, and what a network volume does to the reads, are in the bench of
the lease (test_lock_lease.py).
"""
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from conftest import bounded, entries, heartbeat_seen, holder, lease, mark_of, put_lease, released, taken_by_another

SCRIPT = Path(__file__).resolve().parents[1] / "lock.sh"
HERE = Path(__file__).resolve().parents[1]  # the launcher folder, deploy/launcher


def environment(instance, mark, path=None):
    env = {key: value for key, value in os.environ.items()
           if not key.startswith("LOCK_") and key not in ("INSTANCE_ID", "KUBERNETES_SERVICE_HOST")}
    env.update(LOCK_INSTANCE=instance, LOCK_MARK=mark or mark_of(instance))
    if path:
        env["PATH"] = path
    return env


def run(action, lock, *extra, instance="a", mark=None, path=None):
    """One action of lock.sh, by instance `instance` (its mark: `mark`, or `mark_of(instance)`)."""
    return subprocess.run(["bash", str(SCRIPT), action, str(lock), *map(str, extra)], capture_output=True, text=True,
                          env=environment(instance, mark, path), timeout=30)


def keep(lock, *extra, instance="a", mark=None, path=None):
    return subprocess.Popen(["bash", str(SCRIPT), "keep", str(lock), *map(str, extra)], stderr=subprocess.PIPE,
                            text=True, env=environment(instance, mark, path))


def older(lock, seconds):
    """Every entry of the lock looks `seconds` older, as if its holder had stopped that long ago."""
    for number in entries(lock):
        entry = lock / str(number)
        when = os.lstat(entry).st_mtime - seconds
        os.utime(entry, (when, when), follow_symlinks=False)


def start_time(pid):
    """The start time of process `pid`, as `started_at` (alive.sh) gives it to the keeper and to run.sh."""
    script = f'source "{HERE / "alive.sh"}"; started_at {pid}; printf %s "$started"'
    found = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=10).stdout
    assert found, f"the start time of process {pid} cannot be read"
    return found


def stop_all(*processes):
    for process in processes:
        if process is not None and process.poll() is None:
            process.kill()
            process.wait()


def test_the_first_instance_takes_the_lock(tmp_path):
    lock = tmp_path / "instance.lock"
    assert run("acquire", lock, 90).returncode == 0
    found = lease(lock)
    assert (found.name, found.expiry, found.mark, found.released) == ("a", 90, mark_of("a"), False)
    assert abs(found.time - time.time()) < 5 and entries(lock) == [1]


def test_a_second_instance_is_refused_while_the_first_is_alive(tmp_path):
    lock = tmp_path / "instance.lock"
    put_lease(lock, "a", time.time() - 30)
    held = lease(lock)
    second = run("acquire", lock, 90, instance="b")
    assert second.returncode == 3
    # read a second later under load
    assert re.search(r"already opened by instance a, seen 3[01] s ago", second.stderr), second.stderr
    assert lease(lock) == held and entries(lock) == [1]


def test_the_lock_of_a_dead_instance_is_taken_over(tmp_path):
    lock = tmp_path / "instance.lock"
    put_lease(lock, "a", time.time() - 91)
    later = run("acquire", lock, 90, instance="b")
    assert later.returncode == 0, later.stderr
    assert "lease of a stopped instance (a) taken over" in later.stdout
    assert holder(lock) == "b" and entries(lock) == [1, 2]


def test_the_same_name_with_another_mark_is_another_instance(tmp_path):
    """Two instances with the same name (LOCK_INSTANCE given to the whole application, two pods of one StatefulSet):
    the mark of each launch tells them apart. The second launch waits for the first one's lease to expire, then takes
    it; the first then sees the loss."""
    lock = tmp_path / "instance.lock"
    first, second = mark_of("first launch"), mark_of("second launch")
    assert run("acquire", lock, 90, mark=first).returncode == 0
    assert run("acquire", lock, 90, mark=second).returncode == 3
    assert run("verify", lock, mark=first).returncode == 0
    older(lock, 91)
    assert run("acquire", lock, 90, mark=second).returncode == 0
    assert run("verify", lock, mark=first).returncode == 4
    assert run("release", lock, mark=first).returncode == 0 and lease(lock).mark == second
    assert run("verify", lock, mark=second).returncode == 0


def test_the_lock_is_released_only_by_its_own_launch_and_never_removed(tmp_path):
    lock = tmp_path / "instance.lock"
    assert run("acquire", lock, 90).returncode == 0
    assert run("release", lock, instance="b").returncode == 0
    assert not released(lock)
    assert run("release", lock).returncode == 0
    assert released(lock) and entries(lock) == [1, 2]
    # a release is taken over at once, however recent
    taken = run("acquire", lock, 90, instance="b")
    assert taken.returncode == 0 and "lease released by instance a taken over" in taken.stdout
    assert holder(lock) == "b" and entries(lock) == [1, 2, 3]


def test_keeping_the_lock_keeps_it_alive_and_stops_when_it_is_lost(tmp_path):
    lock = tmp_path / "instance.lock"
    assert run("acquire", lock, 90).returncode == 0
    keeper = keep(lock, 1, 90)
    try:
        assert heartbeat_seen(lock, times=2), "the keeper sent no heartbeat"
        assert holder(lock) == "a"
        assert run("acquire", lock, 90, instance="b").returncode == 3
        assert taken_by_another(lock, "b", lambda: keeper.poll() is not None, 10)
        assert keeper.wait(timeout=5) == 4
        assert "must stop" in keeper.stderr.read()
        assert holder(lock) == "b"
    finally:
        stop_all(keeper)


def test_a_pause_of_the_keeper_that_fails_does_not_end_it(tmp_path):
    """The keeper pauses in the foreground, under `set -e`: a `sleep` that fails (killed by someone) would end it on
    the spot, without a word, its heartbeat under way left behind. Here every pause of the keeper pauses, then fails:
    the keeper goes on sending heartbeats."""
    lock = tmp_path / "instance.lock"
    shadow = tmp_path / "shadow"
    shadow.mkdir()
    (shadow / "sleep").write_text('#!/usr/bin/env bash\nif [ "$1" = 0.1 ]; then /bin/sleep 0.1; exit 1; fi\n'
                                  'exec /bin/sleep "$@"\n')
    (shadow / "sleep").chmod(0o755)
    assert run("acquire", lock, 90).returncode == 0
    keeper = keep(lock, 1, 90, path=f"{shadow}:{os.environ['PATH']}")
    try:
        assert heartbeat_seen(lock, times=2), "the keeper sent no heartbeat"
        assert keeper.poll() is None, keeper.stderr.read()
    finally:
        stop_all(keeper)


def test_a_malformed_call_is_refused(tmp_path):
    assert run("acquire", "").returncode == 2
    assert run("steal", tmp_path / "x").returncode == 2


def test_the_expiry_and_the_interval_have_no_default_in_the_lock(tmp_path):
    """The start script is the one place that declares the expiry (GC_LOCK_EXPIRY_SECONDS) and the heartbeat interval
    (GC_LOCK_HEARTBEAT_SECONDS): a missing value is refused, and nothing is written."""
    lock = tmp_path / "instance.lock"
    missing = run("acquire", lock)
    assert missing.returncode == 2 and "the lock expiry" in missing.stderr and lease(lock) is None
    assert run("acquire", lock, 90).returncode == 0
    for extra, named in (((), "the heartbeat interval"), (("", "90"), "the heartbeat interval"),
                         (("1",), "the lock expiry"), (("1", "5"), "the lock expiry")):
        refused = run("keep", lock, *extra)
        assert refused.returncode == 2 and f"lock: {named} must be a whole number" in refused.stderr, (extra, refused.stderr)
    # half the expiry must cover a heartbeat and 2 s: every 2 s, 7 s would let a lone keeper give up while its
    # heartbeats succeed
    short = run("keep", lock, 2, 7)
    assert short.returncode == 2 and "must be at least 2 x (the heartbeat interval + 2 s) = 8 s" in short.stderr, short.stderr
    assert entries(lock) == [1]


def test_the_keeper_writes_the_expiry_it_is_given(tmp_path):
    """The keeper takes the expiry from the start script: acquired with 90 s, kept with 6 s, the heartbeats say 6 s."""
    lock = tmp_path / "instance.lock"
    assert run("acquire", lock, 90).returncode == 0
    keeper = keep(lock, 1, 6)
    try:
        assert heartbeat_seen(lock), "the keeper sent no heartbeat"
        assert (lease(lock).name, lease(lock).expiry) == ("a", 6), lease(lock)
    finally:
        stop_all(keeper)


def test_a_name_with_a_line_break_or_a_semicolon_leaves_a_readable_lease(tmp_path):
    """The name is the last field of an entry's target: a `;` in it stays there, a line break is replaced, and it is
    cut to 200 bytes. The lease stays readable: another instance is refused while it is fresh."""
    lock = tmp_path / "instance.lock"
    assert run("acquire", lock, 90, instance="a\n9;x").returncode == 0
    assert holder(lock) == "a_9;x"
    assert run("acquire", lock, 90, instance="b").returncode == 3
    other = tmp_path / "other.lock"
    assert run("acquire", other, 90, instance="n" * 300).returncode == 0
    assert holder(other) == "n" * 200


MARK = mark_of("a")
WRITTEN = f"v1;held;90;{MARK};a"


@pytest.mark.parametrize("name, target", [
    ("01", WRITTEN), ("1x", WRITTEN), ("clock.short", WRITTEN), ("1", f"v2;held;90;{MARK};a"),
    ("1", f"v1;taken;90;{MARK};a"), ("1", f"v1;held;090;{MARK};a"), ("1", f"v1;held;0;{MARK};a"),
    ("1", f"v1;held;86401;{MARK};a"), ("1", f"v1;held;90;{MARK.upper()};a"), ("1", f"v1;held;90;{MARK[:31]};a"),
    ("1", f"v1;held;90;{MARK};"), ("1", f"v1;held;90;{MARK};a\n"), ("1", f"v1;held;90;{MARK};{'n' * 201}"),
    ("1", f" {WRITTEN}"),
], ids=["padded number", "letters after the number", "probe of another length", "another version", "another state",
        "padded expiry", "expiry zero", "expiry past a day", "uppercase mark", "short mark", "empty name",
        "line break", "name past 200", "leading space"])
def test_the_reader_of_the_lease_refuses_what_lock_sh_never_writes(tmp_path, name, target):
    """Every assertion on the lock reads it through `lease` (conftest.py). A reader that let through an entry lock.sh
    never writes would weaken them all at once: each such entry fails the test that reads it."""
    lock = tmp_path / "instance.lock"
    lock.mkdir()
    (lock / name).symlink_to(target)
    with pytest.raises(AssertionError):
        lease(lock)


def test_the_reader_of_the_lease_refuses_a_last_entry_that_is_not_a_link(tmp_path):
    lock = tmp_path / "instance.lock"
    lock.mkdir()
    (lock / "1").write_text(WRITTEN)
    with pytest.raises(AssertionError):
        lease(lock)


def test_the_reader_of_the_lease_reads_every_form_lock_sh_writes(tmp_path):
    """The limits on the other side: the longest expiry and name, a `;` in the name, a released entry, and a clock
    probe left beside the entries."""
    lock = tmp_path / "instance.lock"
    lock.mkdir()
    (lock / "9").symlink_to(f"v1;held;86400;{MARK};{'n' * 200}")
    (lock / "10").symlink_to(f"v1;free;3;{MARK};a;b")
    (lock / "clock.Ab3dE6gH").write_text("")
    assert entries(lock) == [9, 10]
    found = lease(lock)
    assert (found.name, found.expiry, found.mark, found.released) == ("a;b", 3, MARK, True)
    (lock / "11").symlink_to(f"v1;held;86400;{MARK};{'n' * 200}")
    assert lease(lock).name == "n" * 200 and lease(lock).expiry == 86400


def test_a_setting_that_is_not_a_whole_number_is_refused(tmp_path):
    """The shell reads "0x14" as 20 and "UID" as the variable of that name; "0" would make every lease stale."""
    lock = tmp_path / "instance.lock"
    put_lease(lock, "a")
    for expiry in ("0", "0x14", "UID", "-5", "1e3", "020", " 90", "90 ", "9" * 12, "90;id", ""):
        taken = run("acquire", lock, expiry, instance="b")
        assert taken.returncode == 2, expiry
        assert holder(lock) == "a" and entries(lock) == [1], expiry
    assert "whole number" in run("acquire", lock, "UID", instance="b").stderr
    assert run("keep", lock, "0x1", 90).returncode == 2
    assert run("keep", lock, 1, "UID").returncode == 2
    assert run("keep", lock, 1, 90, "PPID", tmp_path / "protected").returncode == 2


def test_a_keeper_that_loses_the_lock_kills_what_writes(tmp_path):
    """On a lost lock, another instance may already write: the keeper kills (KILL) what the protected processes file
    names, without letting it finish its writes. The writer here ignores TERM, as a GreyCat finishing its writes
    does: only KILL stops it."""
    lock = tmp_path / "instance.lock"
    protected = tmp_path / "protected"
    assert run("acquire", lock, 90).returncode == 0
    writer = subprocess.Popen([sys.executable, "-c", "import signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                               "print('ready', flush=True)\ntime.sleep(300)"], stdout=subprocess.PIPE, text=True)
    keeper = None
    try:
        assert writer.stdout.readline() == "ready\n"
        protected.write_text(f"{writer.pid} {start_time(writer.pid)}\n")
        keeper = keep(lock, 1, 90, os.getpid(), protected)
        assert taken_by_another(lock, "b", lambda: keeper.poll() is not None, 10)
        assert keeper.wait(timeout=10) == 4
        assert writer.wait(timeout=5) == -signal.SIGKILL
    finally:
        stop_all(keeper, writer)


def test_a_keeper_leaves_once_its_own_launch_has_released_the_lock(tmp_path):
    """A keeper still running when its launch releases the lock (a late round) leaves: a heartbeat would take the lock
    back, with nobody to keep it."""
    lock = tmp_path / "instance.lock"
    assert run("acquire", lock, 90).returncode == 0
    keeper = keep(lock, 1, 90)
    try:
        assert heartbeat_seen(lock), "the keeper sent no heartbeat"
        assert run("release", lock).returncode == 0 and released(lock)
        assert keeper.wait(timeout=10) == 0
        assert released(lock)
    finally:
        stop_all(keeper)


def test_a_keeper_whose_launcher_is_gone_releases_the_lock_once_nothing_writes(tmp_path):
    """The launcher killed outright: the keeper keeps the lock while what writes is alive, then releases it and
    leaves, rather than sending heartbeats for ever."""
    lock = tmp_path / "instance.lock"
    protected = tmp_path / "protected"
    assert run("acquire", lock, 90).returncode == 0
    launcher = subprocess.Popen(["sleep", "60"])
    writer = subprocess.Popen(["sleep", "60"])
    keeper = None
    try:
        protected.write_text(f"{writer.pid} {start_time(writer.pid)}\n")
        keeper = keep(lock, 1, 90, launcher.pid, protected)
        assert heartbeat_seen(lock), "the keeper sent no heartbeat"
        launcher.kill()
        launcher.wait()
        assert heartbeat_seen(lock), "the keeper stopped its heartbeats while the writer is alive"
        assert not released(lock) and keeper.poll() is None
        writer.kill()
        writer.wait()
        assert keeper.wait(timeout=10) == 0
        assert released(lock)
    finally:
        stop_all(keeper, launcher, writer)


def test_a_keeper_that_cannot_list_the_lock_waits_half_the_expiry(tmp_path):
    """A volume that does not answer for a moment is not a lost lock: the keeper waits half the expiry (here 1800 s)
    before stopping anything, and sends heartbeats again once the volume answers."""
    lock = tmp_path / "instance.lock"
    assert run("acquire", lock, 3600).returncode == 0
    keeper = keep(lock, 1, 3600)
    try:
        assert heartbeat_seen(lock), "the keeper sent no heartbeat"
        away = tmp_path / "elsewhere"
        lock.rename(away)
        time.sleep(3)                      # a silence that must last: three heartbeats missed, the keeper stays
        assert keeper.poll() is None, "the keeper gave up after a few failed heartbeats"
        away.rename(lock)
        assert heartbeat_seen(lock), "the keeper did not send heartbeats again"
        assert keeper.poll() is None and holder(lock) == "a"
    finally:
        stop_all(keeper)


def test_a_lock_folder_emptied_by_hand_is_filled_again_by_its_keeper(tmp_path):
    """Every entry removed by hand while the holder runs: its keeper creates entry 1 again and keeps the lock, and a
    newcomer finds it fresh."""
    lock = tmp_path / "instance.lock"
    assert run("acquire", lock, 90).returncode == 0
    keeper = keep(lock, 1, 90)
    try:
        assert heartbeat_seen(lock), "the keeper sent no heartbeat"
        for number in entries(lock):
            (lock / str(number)).unlink()
        deadline = time.time() + bounded(10)
        while not entries(lock) and time.time() < deadline:
            time.sleep(0.1)
        assert holder(lock) == "a" and keeper.poll() is None
        assert run("acquire", lock, 90, instance="b").returncode == 3
    finally:
        stop_all(keeper)


# `stat` as GNU's behaves when a path does not resolve: `stat -c` fails; `stat -f` prints the status of the file system
# of the paths it can read, takes `%m` for a missing file name, and fails too
FAILING_STAT = """#!/usr/bin/env bash
if [ "$1" = "-c" ]; then echo "stat: cannot statx '$3': No such file or directory" >&2; exit 1; fi
if [ "$1" = "-f" ]; then
  printf '  File: "%s"\\n    ID: 7c47e2d6321dcfdd Namelen: 255     Type: tmpfs\\nBlock size: 4096\\n' "$3"
  echo "stat: cannot read file system information for '%m': No such file or directory" >&2
  exit 1
fi
exit 1
"""


def test_a_date_that_cannot_be_read_is_never_a_time(tmp_path):
    """A date read as GNU's `stat -f` prints the status of a file system is not a time. Here every date
    is unreadable: an acquisition over a held lease cannot measure its age (code 5, nothing taken), and a heartbeat
    cannot check its own (code 1, "I do not know")."""
    fake = tmp_path / "fake"
    fake.mkdir()
    (fake / "stat").write_text(FAILING_STAT)
    (fake / "stat").chmod(0o755)
    path = f"{fake}:{os.environ['PATH']}"
    lock = tmp_path / "instance.lock"
    put_lease(lock, "a", time.time() - 3600)
    taken = run("acquire", lock, 90, instance="b", path=path)
    assert taken.returncode == 5, taken.stderr
    assert holder(lock) == "a"
    assert run("verify", lock, path=path).returncode == 1


def test_the_names_two_containers_create_do_not_bear_the_process_id():
    """Two containers often share process IDs: a name made of one would be another container's too. The one file
    this script names itself, the clock probe, gets its name from mktemp; the keeper's file of messages takes the name
    of the protected processes file, which the launcher draws. (The script is read: two containers with the same
    process ID cannot be simulated here.)"""
    code = "\n".join(line for line in SCRIPT.read_text().splitlines() if not line.lstrip().startswith("#"))
    assert "$$" not in code
    assert code.count("mktemp") == 1
