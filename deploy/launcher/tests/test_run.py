"""Tests of the GreyCat start script (scripts/run.sh), with a fake GreyCat program.

Two GreyCat instances on the same storage are never allowed. The start script must refuse to start a
second one, and stop its own if the lock slips away from it.
"""
import collections
import http.server
import json
import os
import random
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from conftest import STOP_GRACE, bounded, install_project, project_text, heartbeat_seen, holder, lease, lease_command, protected, put_lease, released, taken_by_another

HERE = Path(__file__).resolve().parents[1]  # the launcher folder, deploy/launcher


def LONG(start):
    """A test password made longer than the 32 characters run.sh requires, with more than 8 different
    characters."""
    return start + "-" + "0123456789abcdefghijklmnopqrstuv"


# The fake server listens on its port (`--port=N`) and answers 200 to every request, as a real one does: before any
# call that carries the root token or a password, run.sh checks that the port is held by the GreyCat it started,
# and a GreyCat that does not answer within GC_START_TIMEOUT_SECONDS stops the start. If it cannot take the port, it
# waits anyway, without listening. It is started with `exec`: it keeps the fake GreyCat's process ID.
# `bin/answer.py --port=N [SIGNALS DELAY [FILE TEXT]]`: with SIGNALS ("HUP,TERM"), it takes DELAY seconds to finish
# writing on one of these signals, then records "serve end <time>" in launches.txt (or "TEXT <time>" in FILE).
# FAKE_DURATION_SECONDS (300 by default): it stops on its own after that many seconds, with exit code
# FAKE_EXIT_CODE (0).
ANSWER = r'''import os, signal, socket, sys, time
launches = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "launches.txt")
notes_file, text = (sys.argv[4], sys.argv[5]) if len(sys.argv) > 5 else (launches, "serve end")
if len(sys.argv) > 3:
    ending = []
    def finish(signum, frame):
        if ending:
            return
        ending.append(signum)
        time.sleep(float(sys.argv[3]))
        with open(notes_file, "a") as notes:
            notes.write("%s %d\n" % (text, time.time()))
        os._exit(0)
    for name in sys.argv[2].split(","):
        signal.signal(getattr(signal, "SIG" + name), finish)
deadline = time.time() + float(os.environ.get("FAKE_DURATION_SECONDS", "300"))
try:
    server = socket.socket()
    server.bind(("0.0.0.0", int(sys.argv[1].split("=", 1)[1])))
    server.listen()
except (OSError, IndexError, ValueError):
    while time.time() < deadline:
        time.sleep(1)
    sys.exit(0)
server.settimeout(0.5)
while time.time() < deadline:
    try:
        connection, _ = server.accept()
    except socket.timeout:
        continue
    with connection:
        try:
            connection.settimeout(2)
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = connection.recv(65536)
                if not chunk:
                    break
                data += chunk
            head, _, body = data.partition(b"\r\n\r\n")
            size = 0
            for line in head.split(b"\r\n"):
                if line.lower().startswith(b"content-length:"):
                    size = int(line.split(b":", 1)[1])
            while len(body) < size:
                chunk = connection.recv(65536)
                if not chunk:
                    break
                body += chunk
            connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\nConnection: close\r\n\r\ntrue")
        except OSError:
            pass
sys.exit(int(os.environ.get("FAKE_EXIT_CODE", "0")))
'''
LISTEN = """exec python3 "$(dirname "$0")/answer.py" "$2\""""


# `greycat restore` and `greycat stats` as the real GreyCat 8.4.666 behaves (each in a
# folder of its own, which it writes `gcdata` into):
# - `restore` with no archive: "No file to restore", nothing written, code 0;
# - `restore` with a missing archive: "restore: cannot open archive …", nothing written, code 1;
# - `restore` with a truncated archive: part of the storage written (`index.bin`, not `program/`), code 1;
# - `restore` with a whole archive: the whole storage (`program/` included), code 0;
# - `stats` on the storage of a truncated archive, or with none: "no store here…", code 1; on a whole one: code 0;
#   either way it writes a log stream and a task result in `files/` of its current folder (`files/root/streams`,
#   `files/root/tasks`), and it follows a `gcdata` link.
# Here the archive's text is copied to `gcdata/index.bin`, so that a test can read what was restored, and an archive
# whose text starts with TRUNCATED stands for a truncated one.
# where `fake_greycat` puts a test's own behaviour, before the measured one
CHANGES = "# the changes of a test"
RESTORE_AND_STATS = r'''if [ "$1" = "restore" ]; then
  if [ -z "${2:-}" ]; then echo '{"level":"warn","data":"No file to restore"}'; exit 0; fi
  if [ ! -f "$2" ]; then echo "restore: cannot open archive $2: No such file or directory"; exit 1; fi
  echo "{\"level\":\"info\",\"data\":\"Restoring $2\"}"
  mkdir -p gcdata && cp "$2" gcdata/index.bin
  case "$(head -c 9 "$2")" in TRUNCATED) exit 1 ;; esac
  mkdir gcdata/program && echo '{"level":"info","data":"Restored"}'
  exit 0
fi
if [ "$1" = "stats" ]; then
  mkdir -p files/root/streams files/root/tasks/3 && echo '{}' > files/root/streams/log.ndjson && : > files/root/tasks/3/result.gcb
  if [ -d gcdata/program ]; then echo "Store:"; exit 0; fi
  echo "no store here, and no server holds one: run or serve the project first, or pass --url"; exit 1
fi'''


def write_answer(app):
    """The fake server that answers, next to the fake GreyCat (see `ANSWER`)."""
    (app / "bin" / "answer.py").write_text(ANSWER)

FAKE = """#!/usr/bin/env bash
# fake GreyCat: records that it was started, then waits
echo "$@" >> "$(dirname "$0")/../launches.txt"
# what ps shows during a call, for the test of passwords hidden from ps
if [ "$1" = "call" ]; then ps -axww -o command= >> "$(dirname "$0")/../ps.txt"; fi
""" + CHANGES + """
""" + RESTORE_AND_STATS + """
# the environment the server receives, for the test of an environment without passwords; like a real GreyCat, it
# writes its storage (run.sh refuses an empty storage once the volume has served)
if [ "$1" = "serve" ]; then : > gcdata/data_0.bin; env > "$(dirname "$0")/../server_env.txt"; """ + LISTEN + """; fi
"""


def free_port():
    """A free port on the machine, specific to this test: the fake GreyCat listens on it (see `LISTEN`).

    An ephemeral port (port 0), released at once, does not do. Under load, thousands of outgoing connections on the
    machine draw their port from that range (49152 to 65535 on macOS, 32768 to 60999 on Linux), and as many again
    remain in TIME_WAIT: by the time the fake GreyCat starts, a connection may have taken its port. The fake GreyCat
    would then wait without listening, and run.sh would set no password. The port is drawn outside both ranges, from
    20000 to 32767, in a slice specific to each pytest-xdist process.

    A port handed out recently is not handed out again (`RECENT_PORTS`). The probe only sees a port once its server
    listens: two instances started one after the other in a test ("a", then "b") could otherwise get the same port
    before the first fake GreyCat has taken it, one chance in 798, and the second start would stop on a port held by
    another program."""
    worker = os.environ.get("PYTEST_XDIST_WORKER", "gw0")
    index = int(worker[2:]) if worker[2:].isdigit() else 0
    low = 20000 + (index % 16) * 798
    # a bounded number of draws: a slice where no port comes free fails at once, with its range, instead of looping
    for _ in range(FREE_PORT_DRAWS):
        port = random.randrange(low, low + 798)
        if port in RECENT_PORTS:
            continue
        with socket.socket() as probe:
            try:
                probe.bind(("0.0.0.0", port))
            except OSError:
                continue
        RECENT_PORTS.append(port)
        return port
    raise RuntimeError(f"no free port between {low} and {low + 797} after {FREE_PORT_DRAWS} draws: "
                       "the slice of this test process is held by other programs")


# The draws of `free_port` before it gives up, against 798 ports to try: 10,000 refused binds take a fraction of a
# second.
FREE_PORT_DRAWS = 10_000


# The last ports `free_port` handed out in this process: far more than the servers a test runs at once, and few enough
# to leave most of the 798 ports of the slice free.
RECENT_PORTS = collections.deque(maxlen=64)


def without_start_check(app):
    """The fake GreyCat programs of these tests have no `main`: the check of its registrations (PROJECT_START_CHECK) is
    removed from their copy of project.sh, and tested separately, with project.sh as it is
    (test_a_missing_registration_of_main_stops_the_start)."""
    with open(app / "scripts" / "project.sh", "a") as project:
        project.write('\nPROJECT_START_CHECK=""\n')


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
    # Under load the fake GreyCat takes a while to take its port (a python process starting up): run.sh calls GreyCat
    # with a secret only once the port is held by it, and waits for it for up to GC_START_TIMEOUT_SECONDS seconds.
    # A setting given as None is left out of the environment, so that run.sh uses its default.
    env = {"PATH": os.environ["PATH"], "GC_STORE_DIR": "storage/v0", "LOCK_INSTANCE": instance,
           "GC_LOCK_EXPIRY_SECONDS": "20", "GC_LOCK_HEARTBEAT_SECONDS": "1", "GC_START_TIMEOUT_SECONDS": "20", "GC_PORT": str(free_port()), **extra}
    env = {name: value for name, value in env.items() if value is not None}
    return subprocess.Popen(["bash", str(app / "scripts" / "run.sh")], env=env, cwd=app, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, start_new_session=True)


def stop(process):
    # a process group that has already finished: depending on the system, "not found" or "not permitted"
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass
    process.wait(timeout=15)


def wait_for(condition, seconds=15):
    # never past the test's deadline (conftest.py): a wait that runs out fails with its own message
    deadline = time.time() + bounded(seconds)
    while time.time() < deadline:
        if condition():
            return True
        time.sleep(0.1)
    return False


# The wait for the passwords set by run.sh. Each account goes through two `lsof` calls (port check, on macOS), a
# `ps -axww` from the fake `greycat call` and one from the fake curl, and a 0.3 s pause: all of them slow down under
# load. These tests look at what is set, not how long it takes: the wait returns as soon as it is done.
ACCOUNTS_WAIT = 20
# The longest wait for a launcher's progress (`wait_or_fail`). Every wait also ends before the test's deadline
# (`bounded`, conftest.py), early enough to stop the launcher (up to twice `STOP_GRACE`, set in conftest.py) and read
# its errors.
WAIT_MOST = 20


def launches(app):
    path = app / "launches.txt"
    return path.read_text().splitlines() if path.exists() else []


def calls(app):
    """The calls of the greycat command, without their address, which is always that of the local GreyCat (`--url=…`,
    see test_every_call_names_the_local_greycat). A call without this address is not returned."""
    local = re.compile(r"^call --url=http://127\.0\.0\.1:[0-9]+ ")
    return [local.sub("call ", line) for line in launches(app) if local.match(line)]


def test_the_first_instance_starts_greycat_and_holds_the_lock(app):
    first = start(app, "a")
    try:
        assert wait_for(lambda: any(line.startswith("serve") for line in launches(app)))
        lock = app / "storage" / "v0" / "instance.lock"
        assert holder(lock) == "a"
        # the heartbeat is refreshed while GreyCat runs
        stamp = lease(lock).time
        assert wait_for(lambda: lease(lock).time != stamp, 10)
    finally:
        stop(first)


# run.sh's lock acquisition retries (GC_LOCK_EXPIRY_SECONDS / interval + 6 attempts) go through the test setting
# GC_TEST_LOCK_RETRY_SECONDS: one attempt per second, so the second instance gives up within about ten seconds instead
# of about thirty. It also shortens the whole patience (a 6 s margin instead of 30): it is only for tests where the
# second instance must give up. The service interval (5 s) has its own test, further down.
RETRY = {"GC_TEST_LOCK_RETRY_SECONDS": "1"}


def test_a_second_instance_on_the_same_storage_never_starts_greycat(app):
    first = start(app, "a")
    try:
        assert wait_for(lambda: len(launches(app)) == 1)
        # the second waits its turn, then gives up: the first keeps sending heartbeats
        second = start(app, "b", GC_LOCK_EXPIRY_SECONDS="6", **RETRY)
        assert second.wait(timeout=30) == 1
        errors = second.stderr.read()
        assert "another instance holds this storage" in errors
        # the test setting shows in the log; 6 / 1 + 6 attempts, one refusal per attempt
        assert "test setting GC_TEST_LOCK_RETRY_SECONDS: one lock acquisition attempt every 1 s" in errors
        assert errors.count("start refused") == 12, errors
        assert len(launches(app)) == 1
        assert holder(app / "storage" / "v0" / "instance.lock") == "a"
    finally:
        stop(first)


def test_the_lock_is_retried_every_five_seconds_in_production(app):
    """Without the test setting, the lock acquisition is retried every 5 s: each refused attempt writes a line, and the
    second comes at least 5 s after the first. Nothing in the log mentions the test setting."""
    first = start(app, "a")
    second = None
    try:
        assert wait_for(lambda: len(launches(app)) == 1)
        second = start(app, "b")
        refusals, said = [], []

        def read():
            for line in second.stderr:
                said.append(line)
                if "start refused" in line:
                    refusals.append(time.monotonic())

        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        assert wait_for(lambda: len(refusals) >= 2, 15), f"two refused acquisition attempts expected: {said}"
        assert refusals[1] - refusals[0] >= 4.5, refusals
        assert not any("test setting" in line for line in said), said
    finally:
        if second is not None:
            stop(second)
        stop(first)


@pytest.mark.parametrize("platform", [{"INSTANCE_ID": "test-instance"}, {"KUBERNETES_SERVICE_HOST": "10.0.0.1"}])
def test_the_retry_setting_of_the_tests_stops_the_start_on_the_platform(app, platform):
    errors = refused_at_start(app, **RETRY, **platform)
    assert "GC_TEST_LOCK_RETRY_SECONDS: test setting, refused on the platform" in errors and "remove it" in errors


@pytest.mark.parametrize("platform", [{"INSTANCE_ID": "test-instance"}, {"KUBERNETES_SERVICE_HOST": "10.0.0.1"}])
def test_the_mounts_setting_of_the_tests_stops_the_start_on_the_platform(app, platform):
    errors = refused_at_start(app, GC_TEST_MOUNTS_FILE=str(app / "mounts"), **platform)
    assert "GC_TEST_MOUNTS_FILE: test setting, refused on the platform" in errors and "remove it" in errors


@pytest.mark.parametrize("platform", [{"INSTANCE_ID": "test-instance"}, {"KUBERNETES_SERVICE_HOST": "10.0.0.1"}])
def test_the_clock_setting_of_the_tests_stops_the_start_on_the_platform(app, platform):
    errors = refused_at_start(app, GC_TEST_CLOCK_FILE=str(app / "clock"), **platform)
    assert "GC_TEST_CLOCK_FILE: test setting, refused on the platform" in errors and "remove it" in errors


def test_a_clock_that_cannot_be_read_stops_the_start_before_the_lock(app):
    """The acquisition dates the launch's first heartbeat on the clock of every duration: a clock that cannot be read
    stops the start before the lock is taken, and the machine's time never stands in for it."""
    (app / "clock").write_text("soon\n")
    errors = refused_at_start(app, GC_TEST_CLOCK_FILE=str(app / "clock"))
    assert f"the clock ({app / 'clock'}) cannot be read: nothing would measure the heartbeats of the lock" in errors, errors


def move_clock(clock, seconds):
    """The test's clock reads `seconds` from now on, replaced in one rename: a reader never finds it half written."""
    (clock.parent / "clock.new").write_text(f"{seconds}\n")
    os.replace(clock.parent / "clock.new", clock)


def test_the_lock_keeper_counts_on_the_launcher_s_clock(app):
    """run.sh chooses the clock of every duration once and hands it to the lock keeper (LOCK_CLOCK): both date the
    heartbeats they record in the same renewal file on it. Counting on its own clock, the keeper would write dates of
    another origin there (its uptime, or the machine's time), and every later reading would mix the two. Here the clock
    is a file the test moves (GC_TEST_CLOCK_FILE): every date in the renewal file is one it read. The dates are read
    until 2 s after the first 1005, 20 s at most: a heartbeat slowed by the load still gets there."""
    clock = app / "clock"
    move_clock(clock, 1000)
    first = start(app, "a", GC_TEST_CLOCK_FILE=str(clock))
    seen = set()
    try:
        wait_or_fail(lambda: any(line.startswith("serve") for line in launches(app)), first, 20)
        move_clock(clock, 1005)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            for path in app.glob("gcdata.renewed.*"):
                if len(path.name) == len("gcdata.renewed.") + 32:
                    try:
                        seen.add(path.read_text().strip())
                    except FileNotFoundError:
                        pass
            if "1005" in seen:
                deadline = min(deadline, time.monotonic() + 2)
            time.sleep(0.05)
    finally:
        stop(first)
    assert "1005" in seen and seen <= {"1000", "1005"}, seen


def test_the_acquisition_counts_as_the_first_heartbeat(app):
    """The acquisition is the launch's first heartbeat that succeeded, recorded before anything else: the watcher's
    first check may fail (a passing fault of the volume) before the keeper has recorded a heartbeat of its own. Without
    that date, the watcher would find no heartbeat recorded, and kill GreyCat at once. Here every check of the watcher
    fails (a fake `ls`, for `lock.sh verify` only) and the clock stands still, so that the keeper records nothing:
    GreyCat still serves 4 s later."""
    clock = app / "clock"
    move_clock(clock, 1000)
    fake = app / "verify-fails"
    fake.mkdir()
    (fake / "ls").write_text('#!/bin/sh\ncase "$(ps -o args= -p $PPID 2>/dev/null)" in\n'
                             '  *" verify "*) echo "ls: cannot open directory: Input/output error" >&2; exit 2 ;;\nesac\n'
                             f'exec {shutil.which("ls")} "$@"\n')
    (fake / "ls").chmod(0o755)
    first = start(app, "a", GC_TEST_CLOCK_FILE=str(clock), PATH=f"{fake}:{os.environ['PATH']}")
    try:
        wait_or_fail(lambda: any(line.startswith("serve") for line in launches(app)), first, 20)
        time.sleep(4)                      # four checks of the watcher that fail: the subject of the test
        assert first.poll() is None, "GreyCat was stopped although the lease was renewed at the acquisition"
    finally:
        stop(first)
    assert "no heartbeat recorded" not in first.stderr.read()


@pytest.mark.parametrize("name", ["LOCK_INSTANCES", "LOCK_EXPIRY_SECONDS", "LOCK_HEARTBEAT_SECONDS"])
def test_an_unknown_lock_setting_stops_the_start(app, name):
    """A misspelt LOCK_ setting would be ignored by lock.sh: run.sh stops, naming it and the accepted ones, never its
    value."""
    errors = refused_at_start(app, **{name: "secret-value-7"})
    assert f"{name}: lock setting unknown to the launcher (typo?)" in errors, errors
    assert "Accepted LOCK_ settings: LOCK_INSTANCE LOCK_MARK." in errors and "secret-value-7" not in errors
    assert "lock:" not in errors, errors


def test_each_launch_draws_its_own_mark_of_128_bits(app):
    """A LOCK_MARK given in the environment is replaced: each launch draws 32 hexadecimal digits, and two launches
    never write the same."""
    lock = app / "storage" / "v0" / "instance.lock"
    marks = []
    for name in ("a", "b"):
        first = start(app, name, LOCK_MARK="0" * 32)
        try:
            assert wait_for(lambda: holder(lock) == name and not lease(lock).released, 20)
            marks.append(lease(lock).mark)
        finally:
            stop(first)
    assert all(re.fullmatch("[0-9a-f]{32}", mark) for mark in marks) and "0" * 32 not in marks, marks
    assert marks[0] != marks[1], marks


def test_a_launch_mark_that_cannot_be_drawn_stops_the_start(app, tmp_path):
    """`od` that prints nothing: the start stops before the lock, saying why."""
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "od").write_text("#!/bin/sh\nexit 0\n")
    (tools / "od").chmod(0o755)
    errors = refused_at_start(app, PATH=f"{tools}:{os.environ['PATH']}")
    assert "the launch mark cannot be drawn from /dev/urandom" in errors, errors


@pytest.mark.parametrize("kind", ["file", "link"])
def test_a_lock_folder_that_is_not_a_plain_folder_stops_the_start_at_once(app, kind):
    """A file, or a link to a folder elsewhere, in the place of the lock folder: lock.sh gives up with code 6 and never
    removes it, as entries created through a link would lie out of the storage. run.sh stops at once, naming it,
    instead of trying again."""
    folder = app / "storage" / "v0"
    folder.mkdir(parents=True)
    if kind == "file":
        (folder / "instance.lock").write_text("a\n")
    else:
        (app / "elsewhere").mkdir()
        (folder / "instance.lock").symlink_to(app / "elsewhere")
    first = start(app, "a")
    try:
        first.wait(timeout=20)
    finally:
        stop(first)
    errors = first.stderr.read()
    assert first.returncode == 1 and launches(app) == [], errors
    assert f"{folder.resolve()}/instance.lock is a file or a link, not a plain folder" in errors, errors
    assert "the lock folder is a file or a link, not a plain folder (code 6" in errors, errors
    assert "another instance holds this storage" not in errors, errors
    if kind == "file":
        assert (folder / "instance.lock").is_file()
    else:
        assert (folder / "instance.lock").is_symlink() and list((app / "elsewhere").iterdir()) == []


def mounts(app, *lines):
    """A mounts file in the format of /proc/mounts, `{store}` standing for the real storage folder, `{parent}` for the
    folder that holds it, `{server}` for the server folder, and `{above}` for the folder that holds the server folder.
    A local disk mounted on `/` comes first, as on every machine."""
    store = os.path.realpath(app / "storage" / "v0")
    server = os.path.realpath(app)
    lines = ("/dev/root / ext4 rw 0 0", *lines)
    (app / "mounts").write_text("".join(line.format(store=store, parent=os.path.dirname(store), server=server,
                                                    above=os.path.dirname(server)) + "\n" for line in lines))
    return str(app / "mounts")


BUCKET = "nfs.example:/bucket {store} nfs rw,relatime,vers=3,sync,hard,nolock,proto=tcp 0 0"


@pytest.mark.parametrize("line, refused", [
    (BUCKET.replace("hard", "soft"), "without the option hard"),
    (BUCKET.replace("sync,", ""), "without the option sync"),
    (BUCKET.replace("nfs ", "nfs4 ").replace("hard", "soft"), "without the option hard"),
    (BUCKET.replace("nolock", "nolock,acregmax=600,acdirmax=61"), "with acdirmax=61"),
    (BUCKET.replace("nolock", "nolock,acdirmax=600"), "with acdirmax=600"),
    (BUCKET.replace("nolock", "nolock,acdirmin=61"), "with acdirmin=61"),
])
def test_a_storage_on_an_nfs_mount_the_lock_cannot_trust_stops_the_start(app, line, refused):
    (app / "storage" / "v0").mkdir(parents=True)
    errors = refused_at_start(app, GC_TEST_MOUNTS_FILE=mounts(app, "/dev/root / ext4 rw 0 0", line))
    assert f"the storage folder is on an NFS mount {refused}" in errors, errors


def test_the_mount_that_holds_the_storage_is_the_one_with_the_longest_mount_point(app):
    """A volume mounted on the storage's parent folder, under a local disk mounted further up: the volume decides."""
    (app / "storage" / "v0").mkdir(parents=True)
    parent = os.path.realpath(app / "storage")
    soft = BUCKET.replace("hard", "soft").replace("{store}", parent)
    errors = refused_at_start(app, GC_TEST_MOUNTS_FILE=mounts(app, soft, f"/dev/sdb {os.path.dirname(parent)} ext4 rw 0 0"))
    assert "without the option hard" in errors, errors


@pytest.mark.parametrize("lines", [
    [BUCKET.replace("nolock", "nolock,actimeo=0,acdirmax=60")],
    # an NFS mount the lock cannot trust, on the storage's parent folder, above a local disk mounted on the storage
    # folder
    [BUCKET.replace("hard", "soft").replace("{store}", "{parent}"), "/dev/sdb {store} ext4 rw 0 0"],
    # an NFS mount above the server folder, under a local disk mounted on the server folder: the local disk decides
    [BUCKET.replace("{store}", "{above}"), "/dev/sdb {server} ext4 rw 0 0"],
])
def test_a_storage_on_a_mount_the_lock_can_trust_starts(app, lines):
    (app / "storage" / "v0").mkdir(parents=True)
    first = start(app, "a", GC_TEST_MOUNTS_FILE=mounts(app, *lines))
    try:
        assert wait_for(lambda: len(launches(app)) == 1, 20), first.stderr
    finally:
        stop(first)
    assert "test setting GC_TEST_MOUNTS_FILE: mount options read in" in first.stderr.read()


@pytest.mark.parametrize("kind", ["nfs", "cifs", "smb3", "9p", "virtiofs", "fuse.sshfs"])
def test_a_server_folder_on_a_network_mount_stops_the_start(app, kind):
    """The server folder holds what the lock keeper reads in its loop: on a volume whose server stops answering, the
    keeper would block there and never stop GreyCat. A server folder on anything but a local disk stops the start, even
    when the storage folder's mount has every option the lock needs. The launcher lists the file systems it accepts:
    one it does not name (virtiofs, the 9p of WSL's /mnt/c) is refused as NFS is."""
    (app / "storage" / "v0").mkdir(parents=True)
    line = BUCKET.replace("{store}", "{server}").replace(" nfs ", f" {kind} ")
    errors = refused_at_start(app, GC_TEST_MOUNTS_FILE=mounts(app, "/dev/root / ext4 rw 0 0", line))
    assert f"the server folder {os.path.realpath(app)} is on a {kind} mount (" in errors, errors


@pytest.mark.parametrize("kind", ["cifs", "9p", "virtiofs", "glusterfs", "fuse.s3fs"])
def test_a_storage_on_a_network_file_system_never_tried_stops_the_start(app, kind):
    """The lock is proven on a local disk and on NFS: on another file system, what its server arbitrates and what its
    client keeps in cache are not known. The start stops, naming the file system, whether or not the launcher knows
    it by name (an allow list)."""
    (app / "storage" / "v0").mkdir(parents=True)
    line = BUCKET.replace("{store}", "{parent}").replace(" nfs ", f" {kind} ")
    errors = refused_at_start(app, GC_TEST_MOUNTS_FILE=mounts(app, "/dev/root / ext4 rw 0 0", line))
    assert f"the storage folder is on a {kind} mount" in errors, errors


def test_a_mounts_file_that_cannot_be_read_stops_the_start(app):
    """A safety check is never skipped: a mounts file that cannot be read stops the start. One rule for /proc/mounts on
    Linux and for the file the test setting names, which stands in for it here."""
    errors = refused_at_start(app, GC_TEST_MOUNTS_FILE=str(app / "absent"))
    assert f"{app / 'absent'} cannot be read: the options of the storage folder's mount cannot be checked" in errors, errors


def test_a_mount_point_written_with_octal_escapes_is_decoded(app):
    """/proc/mounts writes a space as `\\040` and a backslash as `\\134` in a mount point: both are decoded, so that a
    storage folder with such a name is still checked against its own mount."""
    folder = app / "storage" / "a\\b c"
    folder.mkdir(parents=True)
    escaped = os.path.realpath(folder).replace("\\", "\\134").replace(" ", "\\040")
    (app / "mounts").write_text("/dev/root / ext4 rw 0 0\n" + BUCKET.replace("hard", "soft").replace("{store}", escaped) + "\n")
    errors = refused_at_start(app, GC_STORE_DIR="storage/a\\b c", GC_TEST_MOUNTS_FILE=str(app / "mounts"))
    assert "without the option hard" in errors, errors


@pytest.mark.parametrize("refused", ["an entry", "the lock folder"])
def test_a_lock_folder_the_volume_refuses_to_write_stops_the_start_at_once(app, refused):
    """A volume that refuses to create an entry, or the lock folder itself (read-only, full, forbidden), is not another
    instance: lock.sh answers code 7 with the volume's words, and the start stops at once instead of trying again for
    two minutes, then blaming another instance."""
    lock = app / "storage" / "v0" / "instance.lock"
    lock.mkdir(parents=True)
    closed = lock
    if refused == "the lock folder":
        lock.rmdir()
        closed = lock.parent
    closed.chmod(0o500)
    try:
        errors = refused_at_start(app)
    finally:
        closed.chmod(0o700)
    assert "the volume refuses to create, read or write the lock folder (code 7" in errors, errors
    assert "Permission denied" in errors and "another instance holds this storage" not in errors, errors


def test_an_entry_dated_after_the_volume_s_time_stops_the_start_at_once_and_says_what_to_do(app):
    lock = app / "storage" / "v0" / "instance.lock"
    put_lease(lock, "living", time.time() + 600)
    first = start(app, "a")
    try:
        first.wait(timeout=20)
    finally:
        stop(first)
    errors = first.stderr.read()
    assert first.returncode == 1 and launches(app) == [], errors
    assert "(code 8" in errors and "When the volume clock goes back" in errors, errors
    assert "another instance holds this storage" not in errors, errors


@pytest.mark.parametrize("value", ["0", "6", "1.5", "01", ""])
def test_the_retry_setting_of_the_tests_is_a_whole_number_of_seconds_from_one_to_five(app, value):
    errors = refused_at_start(app, GC_TEST_LOCK_RETRY_SECONDS=value)
    assert "GC_TEST_LOCK_RETRY_SECONDS must be a whole number of seconds between 1 and 5" in errors


def test_an_instance_that_starts_after_a_crash_waits_then_takes_over(app):
    # the lease of an instance killed before it could release it, last renewed 3 seconds ago, expiring in 6
    lock = app / "storage" / "v0" / "instance.lock"
    lock.parent.mkdir(parents=True)
    put_lease(lock, "dead", time.time() - 3, expiry=6)
    survivor = start(app, "b", GC_LOCK_EXPIRY_SECONDS="6")
    try:
        # not before the lease expires
        time.sleep(1)
        assert launches(app) == []
        assert wait_for(lambda: len(launches(app)) == 1, 20)
        assert holder(lock) == "b"
    finally:
        stop(survivor)


def long_pauses(app, seconds):
    """A PATH in which a pause of `seconds` (`sleep SECONDS`) lasts 30 s while the file `long` exists in `app`, and is
    recorded in `pauses` (its ID and its parent's). Every other pause is the real one."""
    return shadowed(app, "sleep", f'if [ "$1" = "{seconds}" ] && [ -e "{app / "long"}" ]; then\n'
                                  f'  echo "$$ $PPID" >> "{app / "pauses"}"\n'
                                  '  exec /bin/sleep 30 > /dev/null 2>&1\n'
                                  'fi\nexec /bin/sleep "$@"\n')


def recorded_pauses(app):
    """The (ID, parent ID) of each long pause recorded by `long_pauses`."""
    record = app / "pauses"
    return [tuple(map(int, line.split())) for line in record.read_text().splitlines()] if record.exists() else []


def end_pauses(app, launcher):
    for pid, parent in recorded_pauses(app):
        for left in (pid, parent):
            if left != launcher:
                try:
                    os.kill(left, signal.SIGKILL)
                except ProcessLookupError:
                    pass


def test_a_stop_during_the_lock_wait_leaves_no_pause_behind(app):
    """TERM to the start alone while it waits for the lock: a pause between two attempts run in the background would
    outlive the start, alone in its process group, for up to 5 s. Here the pause lasts 30 s: the stop must end it."""
    lock = app / "storage" / "v0" / "instance.lock"
    put_lease(lock, "living")
    (app / "long").touch()
    first = start(app, "a", PATH=long_pauses(app, "3"), GC_TEST_LOCK_RETRY_SECONDS="3")
    try:
        assert wait_for(lambda: recorded_pauses(app), 20), "the start never paused between two attempts"
        os.kill(first.pid, signal.SIGTERM)
        first.wait(timeout=20)
        pause = recorded_pauses(app)[0][0]
        assert wait_for(lambda: not alive_pid(pause), 5), "the pause of the lock wait outlived the start"
        # the pause is disowned before it is killed: bash writes nothing about it
        errors = first.stderr.read()
        assert "Killed" not in errors, errors
    finally:
        stop(first)
        end_pauses(app, first.pid)


def test_a_stop_of_the_launcher_alone_while_greycat_serves_leaves_no_pause_behind(app):
    """TERM to the launcher alone while GreyCat serves: its trap stops GreyCat and releases the lock, and a
    one-second pause run in the background would outlive the launcher in its process group. Here the launcher's
    pauses last 30 s once GreyCat has started: the stop must end the one under way."""
    first = start(app, "a", PATH=long_pauses(app, "1"))
    try:
        assert wait_for(lambda: len(launches(app)) == 1)
        (app / "long").touch()
        assert wait_for(lambda: any(parent == first.pid for _, parent in recorded_pauses(app)), 10), \
            "the launcher never paused"
        # its stop pauses for real: only the pause under way lasts
        (app / "long").unlink()
        os.kill(first.pid, signal.SIGTERM)
        first.wait(timeout=30)
        pauses = [pid for pid, parent in recorded_pauses(app) if parent == first.pid]
        assert wait_for(lambda: not any(alive_pid(pid) for pid in pauses), 5), "a pause of the launcher outlived it"
    finally:
        stop(first)
        end_pauses(app, first.pid)
    # read once the watcher, in a pause of 30 s of its own, is gone: it holds the output too
    errors = first.stderr.read()
    assert "Killed" not in errors, errors


def test_greycat_is_stopped_when_the_lock_goes_to_another_instance(app):
    first = start(app, "a")
    try:
        assert wait_for(lambda: len(launches(app)) == 1)
        lock = app / "storage" / "v0" / "instance.lock"
        # the instance stops on its own: GreyCat must never have two writers
        assert taken_by_another(lock, "b", lambda: first.poll() is not None, 30)
        assert "lock lost" in first.stderr.read()
    finally:
        stop(first)


def silent_port():
    """A port held by a program that accepts connections without ever answering, and that program (its socket)."""
    listener = socket.socket()
    listener.bind(("0.0.0.0", free_port()))
    listener.listen()
    return listener.getsockname()[1], listener


def test_the_script_stops_when_the_lock_is_lost_while_the_port_never_answers(app):
    """The curl of the start wait has a maximum duration. With the port held by a program that accepts without
    answering (the fake GreyCat of another test on the same port, under load), a curl without one would never
    return: the lost lock would stop GreyCat, but run.sh would stay there."""
    port, listener = silent_port()
    with listener:
        first = start(app, "a", GC_PORT=str(port))
        try:
            assert wait_for(lambda: len(launches(app)) == 1)
            lock = app / "storage" / "v0" / "instance.lock"
            assert taken_by_another(lock, "b", lambda: first.poll() is not None, 30)
            assert "lock lost" in first.stderr.read()
        finally:
            stop(first)


def test_the_start_wait_is_bounded_in_seconds_when_the_port_never_answers(app):
    """GC_START_TIMEOUT_SECONDS is a bound in seconds, honoured even if the port never answers: once it has passed,
    run.sh stops with a failure, without sending any password, instead of waiting endlessly for the first attempt's
    answer."""
    port, listener = silent_port()
    with listener:
        started = time.time()
        first = start(app, "a", GC_PORT=str(port), GC_START_TIMEOUT_SECONDS="3", GC_ADMIN_PASSWORD=LONG("silence-admin"))
        try:
            assert wait_for(lambda: first.poll() is not None, WAIT_MOST)
            assert time.time() - started < WAIT_MOST and first.returncode == 1
            assert "GreyCat did not answer within 3 s" in first.stderr.read()
        finally:
            stop(first)


def test_the_start_wait_is_300_seconds_by_default(app):
    """Without GC_START_TIMEOUT_SECONDS, GreyCat has 300 s to answer. A first start on network storage can take a few
    minutes: a shorter wait stops such a start before GreyCat is ready."""
    first = start(app, "a", GC_START_TIMEOUT_SECONDS=None)
    said = []

    def read():
        for line in first.stdout:
            said.append(line)

    threading.Thread(target=read, daemon=True).start()
    try:
        assert wait_for(lambda: any("(GC_START_TIMEOUT_SECONDS)" in line for line in said)), "".join(said)
    finally:
        stop(first)
    assert any("answer expected within 300 s (GC_START_TIMEOUT_SECONDS)" in line for line in said), "".join(said)


def test_a_clean_stop_releases_the_lock(app):
    first = start(app, "a")
    assert wait_for(lambda: len(launches(app)) == 1)
    lock = app / "storage" / "v0" / "instance.lock"
    assert lease(lock) is not None
    os.kill(first.pid, signal.SIGTERM)
    first.wait(timeout=15)
    assert wait_for(lambda: released(lock), 5)
    stop(first)


def test_backups_go_next_to_the_storage_not_on_the_local_disk(app):
    """A storage of 34 GB on an instance whose local disk has 18 GB free. A backup in the
    default folder would have filled it. It goes next to the storage, on the same volume."""
    first = start(app, "a", GC_BACKUPS_MAX="5")
    try:
        assert wait_for(lambda: any(line.startswith("serve") for line in launches(app)))
        serve = next(line for line in launches(app) if line.startswith("serve"))
        assert f"--backup_path={(app / 'storage' / 'v0').resolve()}/backups" in serve
        assert "--max_backup_files=5" in serve
        assert (app / "storage" / "v0" / "backups").is_dir()
    finally:
        stop(first)


SLOW_STOP = """#!/usr/bin/env bash
# fake GreyCat that takes three seconds to stop, like a real one flushing its cache to the volume
log="$(dirname "$0")/../log.txt"
echo "$@" >> "$(dirname "$0")/../launches.txt"
if [ "$1" = "serve" ]; then
  echo "start $LOCK_INSTANCE $(date +%s.%N)" >> "$log"
  exec python3 "$(dirname "$0")/answer.py" "$2" TERM 3 "$log" "stop $LOCK_INSTANCE"
fi
"""


def slow_stop(app):
    fake = app / "bin" / "greycat"
    fake.write_text(SLOW_STOP)
    fake.chmod(0o755)


def answers(port):
    """True if a program is listening on this port of the machine."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def log_lines(app, word):
    path = app / "log.txt"
    return [line for line in path.read_text().splitlines() if line.startswith(word)] if path.exists() else []


def test_the_lock_is_kept_until_greycat_has_really_stopped(app):
    """On stopping, the lock is released only once GreyCat has stopped writing: otherwise the next instance could open
    the storage in the meantime."""
    slow_stop(app)
    lock = app / "storage" / "v0" / "instance.lock"
    port = free_port()
    first = start(app, "a", GC_PORT=str(port))
    assert wait_for(lambda: log_lines(app, "start") and lease(lock) is not None)
    # Before the signal: the fake GreyCat has set its TERM trap (it only listens afterwards), and the keeper has sent at
    # least one heartbeat.
    assert wait_for(lambda: answers(port)), "the fake GreyCat is not listening: its TERM trap is not set"
    assert heartbeat_seen(lock), "the keeper has not sent a heartbeat"
    # the platform stops the instance: the whole process group receives the signal
    os.killpg(first.pid, signal.SIGTERM)
    began, gone = time.time(), None
    while time.time() - began < 15:
        # read before GreyCat's stop line: a release seen here happened before GreyCat had stopped, even if this
        # process is descheduled between the two reads
        freed = released(lock)
        if log_lines(app, "stop"):
            break
        if freed and gone is None:
            gone = time.time()
        time.sleep(0.02)
    assert log_lines(app, "stop"), "GreyCat did not stop"
    # while GreyCat was running, the lock stayed held
    assert gone is None
    assert wait_for(lambda: released(lock), 5)
    first.wait(timeout=10)


def test_two_instances_started_at_the_same_instant_start_one_greycat(app):
    """Two acquisitions that read the same last entry and then each create the next never both come out as winners. A
    slowed-down `date` widens the window so that the test is sure to go through it."""
    slow_stop(app)
    shim = app / "shim"
    shim.mkdir()
    (shim / "date").write_text('#!/usr/bin/env bash\nsleep 0.5\nexec /bin/date "$@"\n')
    (shim / "date").chmod(0o755)
    both = []
    for name in ("a", "b"):
        both.append(start(app, name, PATH=f"{shim}:{os.environ['PATH']}", GC_LOCK_EXPIRY_SECONDS="6"))
    try:
        assert wait_for(lambda: len(log_lines(app, "start")) >= 1, 20)
        # long enough for the second to have had every chance
        time.sleep(6)
        assert len(log_lines(app, "start")) == 1, log_lines(app, "start")
    finally:
        for process in both:
            stop(process)


def test_the_watcher_starts_before_greycat_is_ready(app):
    """The lock watcher starts before the start wait: a lost lock is also seen during the two minutes this wait can
    last."""
    first = start(app, "a", GC_START_TIMEOUT_SECONDS="60")
    try:
        assert wait_for(lambda: len(launches(app)) >= 1)
        lock = app / "storage" / "v0" / "instance.lock"
        # well before the end of the start wait
        assert taken_by_another(lock, "b", lambda: first.poll() is not None, 20)
        assert "lock lost" in first.stderr.read()
    finally:
        stop(first)


def test_the_human_account_is_admin_and_only_the_password_settings_create_accounts(app):
    """The human administrator's account is called `admin`, set by GC_ADMIN_PASSWORD and GC_ADMIN_ROLE.
    No other setting name is read as a fallback: an environment that does not set these does not create this
    account."""
    with_token(app)
    first = start(app, "a", PATH=fake_curl(app), GC_AUTOMATE_PASSWORD=LONG("auto"), GC_ADMIN_PASSWORD=LONG("secret-admin"), GC_ADMIN_ROLE="full_admin")
    try:
        assert wait_for(lambda: ["admin", LONG("secret-admin")] in [json.loads(body) for body in bodies(app)])
        assert "call runtime::Identity::create admin full_admin" in calls(app)
    finally:
        stop(first)
    # the accounts come from these password settings, and from them alone: no other name is read as a fallback
    import re
    # run.sh is shared by every program; the accounts of the test program are in its project.sh
    text = (HERE / "run.sh").read_text() + project_text()
    read = set(re.findall(r"GC_[A-Z]+_PASSWORD", text))
    assert read == {"GC_ADMIN_PASSWORD", "GC_AUTOMATE_PASSWORD", "GC_READER_PASSWORD", "GC_WRITER_PASSWORD"}
    assert set(re.findall(r"GC_[A-Z]+_ROLE", text)) == {"GC_ADMIN_ROLE"}


def test_the_admin_account_is_an_explorer_by_default(app):
    with_token(app)
    first = start(app, "a", PATH=fake_curl(app), GC_ADMIN_PASSWORD=LONG("secret-admin"))
    try:
        assert wait_for(lambda: "call runtime::Identity::create admin viewer" in calls(app))
    finally:
        stop(first)


@pytest.mark.parametrize("missing", [False, True], ids=["registrations complete", "registration missing"])
def test_a_missing_registration_of_main_stops_the_start(app, missing):
    """GreyCat 8.4.666 does not stop on an error raised in `main`, and serves without the registrations that follow it
    (checks on uploaded files, scan of files/), silently. run.sh calls project.sh's check function
    (PROJECT_START_CHECK), as it is: a registration still missing at the start deadline stops it with a failure, before
    any account is set up."""
    install_project(app / "scripts" / "project.sh")
    # what `bin/greycat call` writes for a returned string: in double quotes
    answer = '"registrations missing: sweep of files/ (sweep_files)"' if missing else '"registrations: complete"'
    fake = app / "bin" / "greycat"
    fake.write_text(FAKE.replace('if [ "$1" = "serve" ]', 'if [ "$1" = "call" ] && [ "$3" = "load_api::missing_registrations" ]; then '
                                 f"printf '%s\\n' '{answer}'; fi\nif [ \"$1\" = \"serve\" ]"))
    with_token(app)
    first = start(app, "a", PATH=fake_curl(app), GC_AUTOMATE_PASSWORD=LONG("auto"), GC_START_TIMEOUT_SECONDS="6")
    try:
        if missing:
            code = first.wait(timeout=60)
            said = first.stderr.read()
            assert code == 1, said
            assert "registrations from main are missing" in said and "sweep of files/" in said, said
            assert not [line for line in calls(app) if "Identity::create" in line], calls(app)
        else:
            wait_or_fail(lambda: "call runtime::Identity::create automate automate" in calls(app), first, ACCOUNTS_WAIT)
        assert "call load_api::missing_registrations" in calls(app)
    finally:
        stop(first)


@pytest.mark.parametrize("hanging", ["load_api::missing_registrations", "runtime::Identity::create"])
def test_a_call_of_the_greycat_command_that_never_answers_stops_the_start(app, hanging):
    """A GreyCat that accepts the connection without answering would hold the start until GREYCAT_REQUEST_TTL (2 h)
    if GC_START_TIMEOUT_SECONDS were read only between two calls. Each call of the greycat command during the start
    lasts at most 30 s, or GC_START_TIMEOUT_SECONDS if shorter (6 s here): the start then stops, naming the call, and
    the call is stopped too."""
    if hanging == "load_api::missing_registrations":
        install_project(app / "scripts" / "project.sh")
    fake = app / "bin" / "greycat"
    fake.write_text(FAKE.replace('if [ "$1" = "serve" ]', f'if [ "$1" = "call" ] && [ "$3" = "{hanging}" ]; then '
                                 'echo $$ > "$(dirname "$0")/../hanging.pid"; exec sleep 600; fi\nif [ "$1" = "serve" ]'))
    with_token(app)
    first = start(app, "a", PATH=fake_curl(app), GC_AUTOMATE_PASSWORD=LONG("auto"), GC_START_TIMEOUT_SECONDS="6")
    try:
        code = first.wait(timeout=25)
        said = first.stderr.read()
        assert code == 1, said
        assert f"{hanging} did not answer within 6 s" in said, said
        pid = int((app / "hanging.pid").read_text())
        assert wait_for(lambda: not alive_pid(pid), 10), "the call was left running"
    finally:
        stop(first)


def alive_pid(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def test_a_name_or_role_is_never_read_as_an_option_of_the_command(app):
    """No text is ever passed to a command without care. The greycat command takes anything starting with "--" for one
    of its options: on a real GreyCat, a value "--zz" stops the start ("wrong command option"), and "--url=..." would
    send the call elsewhere.
    A password never goes through it: whatever it is, it goes in the body of the HTTP call, in one piece. A role of
    that form stops the start before anything else (see the next test)."""
    odd = LONG('p"a\\ss $(id) `id` \'x\' -- end')
    with_token(app)
    first = start(app, "a", PATH=fake_curl(app), GC_READER_PASSWORD=LONG("--url=http://elsewhere.example"), GC_AUTOMATE_PASSWORD=odd,
                  GC_ADMIN_PASSWORD=LONG("-simple"))
    try:
        wait_or_fail(lambda: len(bodies(app)) >= 3, first, ACCOUNTS_WAIT)
        assert wait_for(lambda: len(curls_done(app)) >= 3), "the three curl calls have not finished"
        lines = calls(app)
        assert first.poll() is None
        # no password in a call of the greycat command; they go in the body, in JSON
        assert not any("set_password" in line or "elsewhere" in line or "end" in line or "simple" in line for line in launches(app))
        assert "call runtime::Identity::create automate automate" in lines
        assert "call runtime::Identity::create reader reader" in lines
        assert "call runtime::Identity::create admin viewer" in lines
        sent = [json.loads(body) for body in bodies(app)]
        assert ["automate", odd] in sent and ["reader", LONG("--url=http://elsewhere.example")] in sent and ["admin", LONG("-simple")] in sent
    finally:
        stop(first)
    # the script was still alive at the stop order: nothing stopped it after the accounts (TERM, then `release`, code 0)
    assert first.returncode == 0, first.stderr.read()


def refused_at_start(app, **settings):
    """The script started with these settings: it must stop on its own, before acquiring the lock or starting
    anything. Returns its error output."""
    first = start(app, "a", **settings)
    try:
        first.wait(timeout=20)
    finally:
        stop(first)
    errors = first.stderr.read()
    assert first.returncode == 1, errors
    assert launches(app) == []
    assert lease(app / "storage" / "v0" / "instance.lock") is None
    assert "start-up stopped" in errors
    return errors


def test_a_role_written_as_an_option_stops_the_start(app):
    """A malformed setting stops the start. The role "--zz" is not skipped with a message: GreyCat would start
    without the account the operator believes is set up."""
    errors = refused_at_start(app, GC_ADMIN_PASSWORD=LONG("secret-admin"), GC_ADMIN_ROLE="--zz")
    assert "GC_ADMIN_ROLE" in errors and "zz" not in errors and "secret" not in errors


def with_token(app):
    """The root token GreyCat writes into its storage, read by run.sh to set the passwords."""
    security = app / "storage" / "v0" / "gcdata" / "security"
    security.mkdir(parents=True, exist_ok=True)
    (security / "token").write_text("test-root-token\n")


FAKE_CURL = """#!/usr/bin/env bash
# fake curl: the call that sets a password (-K) records its configuration, its body, and what ps shows meanwhile
dir="$(dirname "$0")/.."
echo "$@" >> "$dir/curl.txt"
case " $* " in
  *" -K "*) cat /dev/fd/3 >> "$dir/curl_config.txt"
            { cat; echo "--end--"; } >> "$dir/curl_bodies.txt"
            ps -axww -o command= >> "$dir/ps.txt"
            sleep 0.3
            echo done >> "$dir/curl_done.txt" ;;
esac
exit 0
"""


def fake_curl(app):
    """A folder at the head of PATH where `curl` is the fake curl above. Returns the PATH to give the script."""
    folder = app / "fake"
    folder.mkdir(exist_ok=True)
    (folder / "curl").write_text(FAKE_CURL)
    (folder / "curl").chmod(0o755)
    return f"{folder}:{os.environ['PATH']}"


def curls_done(app):
    """The fake curl calls that set a password and have finished: ps reading written, pause done."""
    path = app / "curl_done.txt"
    return path.read_text().splitlines() if path.exists() else []


def bodies(app):
    path = app / "curl_bodies.txt"
    return [part.strip() for part in path.read_text().split("--end--") if part.strip()] if path.exists() else []


def test_no_password_is_seen_by_ps_while_the_accounts_are_set(app):
    """As arguments of `bin/greycat call`, the GreyCat passwords would be readable by any process on the machine (ps)
    during the call. They go in the body of an HTTP call read on curl's standard input, with the address and the root
    token through a separate descriptor. The fake GreyCat and the fake curl take ps readings while they run: no
    password, nor the root token, appears in them."""
    secrets = {"GC_AUTOMATE_PASSWORD": LONG("secret-automate-41"), "GC_READER_PASSWORD": LONG("secret-reader-42"),
               "GC_WRITER_PASSWORD": LONG("secret-writer-43"), "GC_ADMIN_PASSWORD": LONG('secret "admin" \\ 44')}
    with_token(app)
    port = free_port()
    first = start(app, "a", PATH=fake_curl(app), GC_PORT=str(port), **secrets)
    try:
        # (the greycat command line never carries a password)
        wait_or_fail(lambda: len(bodies(app)) >= 4 or sum("set_password" in line for line in launches(app)) >= 3, first,
                     ACCOUNTS_WAIT)
        # each ps reading is written in full before the stop
        assert wait_for(lambda: len(curls_done(app)) >= len(bodies(app))), "a curl call has not finished"
    finally:
        stop(first)
    seen = (app / "ps.txt").read_text()
    for value in [*secrets.values(), "test-root-token"]:
        assert value not in seen, f"{value!r} visible to ps"
    # the reading really was taken during the calls: it sees the fake curl and the start script
    assert "curl -q -sS --noproxy * -m 30 -f -o /dev/null -K /dev/fd/3 --data-binary @-" in seen and "run.sh" in seen
    for line in launches(app):
        assert not any(value in line for value in secrets.values()), line
    # each password arrived in one piece, for the right account, at the right address and with the root token
    assert sorted(json.loads(body) for body in bodies(app)) == sorted([["automate", LONG("secret-automate-41")], ["reader", LONG("secret-reader-42")],
                                                                      ["writer", LONG("secret-writer-43")], ["admin", LONG('secret "admin" \\ 44')]])
    config = (app / "curl_config.txt").read_text()
    assert 'url = "http://127.0.0.1:%s/runtime::Identity::set_password"' % port in config
    assert 'header = "Authorization: test-root-token"' in config
    assert "call runtime::Identity::create writer writer" in calls(app)


def test_a_password_with_a_control_character_stops_the_start(app):
    """A control character has no place in a password, and would break the call body. The start stops, and the
    message gives the reason without the value.
    The password has 32 characters or more: it really is the control character that is refused."""
    errors = refused_at_start(app, GC_AUTOMATE_PASSWORD=LONG("a\tb-secret"), GC_READER_PASSWORD=LONG("clean"))
    assert "GC_AUTOMATE_PASSWORD" in errors and "control character" in errors and "secret" not in errors


@pytest.mark.parametrize("settings, said", [
    ({"GC_MAINTENANCE": "defrga"}, "GC_MAINTENANCE must be defrag, restore or empty"),
    ({"GC_MAINTENANCE": "restore"}, "GC_RESTORE_URL"),
    ({"GC_LOCK_EXPIRY_SECOND": "90"}, "GC_LOCK_EXPIRY_SECOND: unknown setting"),
    ({"TRIPLESTORE_QUERY_TEXT_MAX": "512"}, "TRIPLESTORE_QUERY_TEXT_MAX: unknown setting"),
    ({"TRIPLESTORE_QUERY_TEXT_MAX_KIB": "512k"}, "TRIPLESTORE_QUERY_TEXT_MAX_KIB must be a whole number"),
    ({"TRIPLESTORE_WORD_SEARCH_SUBJECTS_MAX": "-1"}, "TRIPLESTORE_WORD_SEARCH_SUBJECTS_MAX must be a whole number"),
    ({"TRIPLESTORE_WORDS_PER_LITERAL_MAX": "65 536"}, "TRIPLESTORE_WORDS_PER_LITERAL_MAX must be a whole number"),
    ({"TRIPLESTORE_IRI_MAX_BYTES": "0"}, "TRIPLESTORE_IRI_MAX_BYTES must be a whole number from 256 to 16384"),
    ({"TRIPLESTORE_IRI_MAX_BYTES": "255"}, "TRIPLESTORE_IRI_MAX_BYTES must be a whole number from 256 to 16384"),
    ({"TRIPLESTORE_IRI_MAX_BYTES": "16385"}, "TRIPLESTORE_IRI_MAX_BYTES must be a whole number from 256 to 16384"),
    ({"TRIPLESTORE_IRI_MAX_BYTES": "4k"}, "TRIPLESTORE_IRI_MAX_BYTES must be a whole number"),
    ({"TRIPLESTORE_GRAPHS_MAX": "0"}, "TRIPLESTORE_GRAPHS_MAX must be a whole number from 1 to 1000000"),
    ({"TRIPLESTORE_GRAPHS_MAX": "1000001"}, "TRIPLESTORE_GRAPHS_MAX must be a whole number from 1 to 1000000"),
    ({"TRIPLESTORE_GRAPHS_MAX": "100 000"}, "TRIPLESTORE_GRAPHS_MAX must be a whole number"),
    ({"GC_CACHE": "6 GB"}, "GC_CACHE must be a size"),
    ({"GC_STORE_SIZE": "200"}, "GC_STORE_SIZE must be a size"),
    ({"GC_BACKUPS_MAX": "three"}, "GC_BACKUPS_MAX"),
    ({"GC_WARM_UP": "1", "GC_WARM_UP_FILE": "absent.txt", "GC_READER_PASSWORD": LONG("x")}, "GC_WARM_UP_FILE"),
    ({"GC_WARM_UP": "1", "GC_WARM_UP_FILE": "scripts/run.sh"}, "GC_READER_PASSWORD"),
    ({"GC_WARM_UP": "1", "GC_WARM_UP_FILE": "scripts/run.sh", "GC_READER_PASSWORD": LONG("x"), "GC_WARM_UP_QUERY_TIMEOUT_SECONDS": "2m"},
     "GC_WARM_UP_QUERY_TIMEOUT_SECONDS"),
], ids=["misspelt maintenance", "restore without a link", "misspelt GC_ setting", "misspelt TRIPLESTORE_ setting",
        "ceiling with a unit", "negative ceiling", "word bound with a space", "IRI bound at 0",
        "IRI bound too low", "IRI bound too high", "IRI bound with a unit",
        "graph bound at 0", "graph bound too high", "graph bound with a space", "cache with a space", "size without a unit",
        "archives in words", "warm-up without a list", "warm-up without a password", "misspelt warm-up timeout"])
def test_a_wrong_setting_stops_the_start_before_anything(app, settings, said):
    """An unknown, misspelt or incomplete setting stops the start before the lock is acquired, with its name.
    Without that check, a misspelt maintenance would only be logged and GreyCat would start without it."""
    assert said in refused_at_start(app, **settings)


def test_a_setting_outside_the_controlled_prefixes_stops_nothing(app):
    """A variable without a prefix the launcher controls is not the launcher's: it starts as without it, whatever
    its name (a variable named BATCH, for instance)."""
    others = {name: "1" for name in ("BATCH", "TRIAL", "REPOSITORY", "WORDS", "ORDER", "LEASE", "WORK", "PROCESS")}
    first = start(app, "a", **others)
    try:
        assert wait_for(lambda: any(line.startswith("serve") for line in launches(app)))
    finally:
        stop(first)


def test_good_settings_start(app):
    first = start(app, "a", GC_CACHE="1GB", GC_STORE_SIZE="2GB", TRIPLESTORE_QUERY_TEXT_MAX_KIB="512", TRIPLESTORE_WORD_SEARCH_SUBJECTS_MAX="0",
                  TRIPLESTORE_WORDS_PER_LITERAL_MAX="65536", TRIPLESTORE_IRI_MAX_BYTES="16384", TRIPLESTORE_GRAPHS_MAX="1000000", GC_BACKUPS_MAX="3", GC_ADMIN_ROLE="admin")
    try:
        assert wait_for(lambda: any(line.startswith("serve") for line in launches(app)))
        assert any("--store=2GB --cache=1GB" in line and "--max_backup_files=3" in line for line in launches(app))
    finally:
        stop(first)


def test_a_first_start_takes_a_cache_that_fits_a_small_machine(app):
    """A first start on a small instance must not ask GreyCat for more than its memory. Without GC_CACHE, the
    cache is 1GB, below GreyCat's own default (three quarters of the memory) on any machine with 1.4 GB
    of memory or more."""
    first = start(app, "a")
    try:
        assert wait_for(lambda: any(line.startswith("serve") for line in launches(app)))
        assert any("--store=200GB --cache=1GB" in line for line in launches(app)), launches(app)
    finally:
        stop(first)


@pytest.mark.parametrize("maintenance", ["defrag", "restore"])
def test_a_failed_maintenance_stops_the_start(app, tmp_path, maintenance):
    """A failed compaction or restore stops the start: GreyCat never starts on the storage as it is, where a half-done
    restore would be served as a sound database. The start stops, the lock is released, and nothing is served."""
    fake_greycat(app, 'if [ "$1" = "defrag" ] || [ "$1" = "restore" ]; then exit 3; fi')
    archive = tmp_path / "backup.gcbkp"
    archive.write_text("test archive")
    first = start(app, "a", GC_MAINTENANCE=maintenance, GC_RESTORE_URL=archive.as_uri())
    try:
        first.wait(timeout=30)
    finally:
        stop(first)
    errors = first.stderr.read()
    assert first.returncode == 1, errors
    assert "GreyCat is not started" in errors and "failed" in errors
    assert not any(line.startswith("serve") for line in launches(app))
    assert any(line.startswith(maintenance) for line in launches(app))
    assert released(app / "storage" / "v0" / "instance.lock")
    # a failed restore puts nothing in place: the storage stays empty, the new folder stays beside it
    if maintenance == "restore":
        assert_nothing_in_place(app)


def filled_storage(app):
    """A storage that already holds a database: one file in it, as GreyCat leaves after its first start."""
    store = app / "storage" / "v0" / "gcdata"
    store.mkdir(parents=True, exist_ok=True)
    (store / "store.bin").write_text("existing database")
    return store


def fake_busybox(app):
    """A fake busybox next to the fake GreyCat, which records its start in launches.txt: the placeholder server that
    would answer on the port. Returns the PATH that finds it first."""
    fake = app / "bin" / "busybox"
    fake.write_text('#!/usr/bin/env bash\necho "$@" >> "$(dirname "$0")/../launches.txt"\nexec sleep 120\n')
    fake.chmod(0o755)
    return f"{app / 'bin'}:{os.environ['PATH']}"


# `greycat restore` that has already written a storage `greycat stats` would open, then goes on writing for a long while
# and exits with code 0 on TERM, as a command that ends cleanly when told to stop: neither its exit code nor `stats`
# says whether the archive was fully written. The code of the real GreyCat on TERM is taken at its worst.
RESTORE_ENDS_CLEANLY_ON_TERM = ('if [ "$1" = "restore" ]; then mkdir -p gcdata/program && cp "$2" gcdata/index.bin; '
                                'sleep 60 & nap=$!; trap \'kill "$nap"; exit 0\' TERM; '
                                ': > "$(dirname "$0")/../term-trap-set"; wait "$nap"; exit 0; fi')
# A TERM sent between the fake's start and its trap would end it with code 143, not
# the code 0 the tests expect. The fake writes `term-trap-set` once its trap is set: the tests wait for it.
def term_trap_set(app):
    return (app / "term-trap-set").exists()
# `greycat stats` that fails although `greycat restore` exited with code 0
STATS_FAILS = 'if [ "$1" = "stats" ]; then echo "no store here"; exit 1; fi'
# `greycat stats` that takes a long while, to stop the launcher during it
STATS_WAITS = 'if [ "$1" = "stats" ]; then exec sleep 60; fi'


def fake_greycat(app, *changes):
    """The fake GreyCat of `app`, with each change in front of its measured behaviour (`RESTORE_AND_STATS`)."""
    (app / "bin" / "greycat").write_text(FAKE.replace(CHANGES, "\n".join(changes)))


def archive_link(tmp_path):
    archive = tmp_path / "backup.gcbkp"
    archive.write_text("test archive")
    return archive.as_uri()


def assert_nothing_in_place(app):
    """No database in the storage, whatever the restore left beside it, and no proof of service written by it."""
    store = app / "storage" / "v0" / "gcdata"
    assert not store.exists() or list(store.iterdir()) == [], list(store.iterdir())
    assert not (app / "storage" / "v0" / "initialised").exists()


def finished(process, seconds=30):
    try:
        process.wait(timeout=seconds)
    finally:
        stop(process)
    return process.stderr.read()


def test_a_restore_onto_a_filled_storage_is_refused_before_the_port_is_opened(app, tmp_path):
    """`greycat restore` into a filled storage reports success, then GreyCat fails on the mixed storage
    (`block load fail`), the accounts cannot be set up, and the launcher stops. A placeholder server that had already
    answered the platform's health check would leave the deployment "OK" with no process. The restore is therefore
    refused before the download and before anything listens on the port, and the storage is left as it was."""
    store = filled_storage(app)
    first = start(app, "a", PATH=fake_busybox(app), GC_MAINTENANCE="restore", GC_RESTORE_URL=archive_link(tmp_path))
    errors = finished(first)
    assert first.returncode == 1, errors
    assert "restore refused: the database" in errors and "is not empty" in errors
    assert "move the database aside" in errors
    # The same line follows a restore that succeeded, when the platform starts
    # the application again with the same settings: the message says how to tell
    assert "'restore: finished' just before" in errors and "the restore is done" in errors
    # neither the placeholder server, nor the restore, nor GreyCat was started, and nothing was downloaded
    assert launches(app) == []
    assert not (app / "storage" / "v0" / "gcdata.restoring").exists()
    assert [path.name for path in store.iterdir()] == ["store.bin"]
    assert (store / "store.bin").read_text() == "existing database"
    assert released(app / "storage" / "v0" / "instance.lock")


@pytest.mark.parametrize("served_before", [False, True], ids=["new volume", "volume that has served"])
def test_a_restore_puts_the_database_in_place_then_exits_without_serving(app, tmp_path, served_before):
    """A start that restores never serves. The archive is restored beside the storage,
    opened (`greycat stats`), then put in place with one rename; the launcher exits with 0, without starting GreyCat to
    serve, and the next normal start serves the restored database. An empty storage on a volume that has served is
    where a restore goes: the proof of service does not stop it."""
    if served_before:
        (app / "storage" / "v0").mkdir(parents=True)
        (app / "storage" / "v0" / "initialised").write_text("2026-11-20T05:20:00Z\n")
    first = start(app, "a", PATH=fake_busybox(app), GC_MAINTENANCE="restore", GC_RESTORE_URL=archive_link(tmp_path))
    errors = finished(first)
    output = first.stdout.read()
    assert first.returncode == 0, errors
    assert "restore: finished" in output, output
    # The output of `greycat stats` would fill maintenance.log: it stays in the application log only.
    maintenance_log = (app / "storage" / "v0" / "maintenance.log").read_text()
    assert "Store:" in output and "Store:" not in maintenance_log, maintenance_log
    assert "restore: finished" in maintenance_log
    # a start that restores is never ready: it never writes webroot/ready
    assert "GreyCat is ready" not in output and not (app / "webroot" / "ready").exists()
    store = app / "storage" / "v0" / "gcdata"
    assert (store / "index.bin").read_text() == "test archive"
    assert not (app / "storage" / "v0" / "gcdata.restoring").exists()
    assert (app / "storage" / "v0" / "initialised").exists()
    marker = app / "storage" / "v0" / "instance.lock"
    assert released(marker), f"lock not released: {lease(marker)}; said: {errors}"
    started = [line.split()[0] for line in launches(app)]
    assert "restore" in started and "stats" in started and "serve" not in started
    # `greycat restore` with no archive restores nothing and exits with 0. The archive
    # is given, by its absolute path, in the new folder.
    restores = [line.split() for line in launches(app) if line.startswith("restore")]
    assert len(restores) == 1 and len(restores[0]) == 2 and restores[0][1].endswith("/gcdata.restoring/archive.gcbkp")
    assert os.path.isabs(restores[0][1])
    # the placeholder answered on the port while the restore ran, and is gone
    assert any(line.startswith("httpd") for line in launches(app))
    # the service comes back with a normal start, on the restored database
    second = start(app, "a")
    try:
        wait_or_fail(lambda: any(line.startswith("serve") for line in launches(app)), second)
    finally:
        stop(second)
    assert (store / "index.bin").read_text() == "test archive"


def test_the_fake_greycat_restores_nothing_without_an_archive(app):
    """The fake `greycat restore` behaves as the real one, measured on GreyCat 8.4.666: with no archive it restores
    nothing and exits with code 0. A launcher that forgot the archive then fails at "wrote no storage"."""
    folder = app / "trial"
    folder.mkdir()
    done = subprocess.run([str(app / "bin" / "greycat"), "restore"], cwd=folder, capture_output=True, text=True, timeout=10)
    assert done.returncode == 0 and "No file to restore" in done.stdout
    assert list(folder.iterdir()) == []
    missing = subprocess.run([str(app / "bin" / "greycat"), "restore", str(folder / "absent.gcbkp")], cwd=folder,
                             capture_output=True, text=True, timeout=10)
    assert missing.returncode == 1 and "cannot open archive" in missing.stdout
    stats = subprocess.run([str(app / "bin" / "greycat"), "stats"], cwd=folder, capture_output=True, text=True, timeout=10)
    assert stats.returncode == 1 and "no store here" in stats.stdout


def test_a_truncated_archive_is_never_put_in_place(app, tmp_path):
    """Measured on GreyCat 8.4.666: a truncated archive makes `greycat restore` exit with code 1, after it has written
    part of the storage. Nothing is put in place, and the new folder stays beside the storage."""
    archive = tmp_path / "backup.gcbkp"
    archive.write_text("TRUNCATED archive")
    first = start(app, "a", GC_MAINTENANCE="restore", GC_RESTORE_URL=archive.as_uri())
    errors = finished(first)
    assert first.returncode == 1, errors
    assert "restore failed: greycat restore failed" in errors
    assert_nothing_in_place(app)
    assert (app / "storage" / "v0" / "gcdata.restoring" / "gcdata" / "index.bin").exists()
    assert not (app / "storage" / "v0" / "gcdata.restoring" / "archive.gcbkp").exists()


def test_a_restore_whose_storage_does_not_open_is_never_put_in_place(app, tmp_path):
    """`greycat restore` ended with code 0, but `greycat stats` cannot open what it wrote: nothing is put in place, and
    the new folder stays beside the storage."""
    fake_greycat(app, STATS_FAILS)
    first = start(app, "a", GC_MAINTENANCE="restore", GC_RESTORE_URL=archive_link(tmp_path))
    errors = finished(first)
    assert first.returncode == 1, errors
    assert "restore failed: greycat stats could not open the restored storage" in errors
    assert_nothing_in_place(app)
    assert (app / "storage" / "v0" / "gcdata.restoring" / "gcdata" / "index.bin").exists()
    assert not any(line.startswith("serve") for line in launches(app))


def protected_pids(app):
    """The process IDs the launcher records as writing to the storage (gcdata.protected.*, in the server folder)."""
    return protected(app)


def test_a_restore_run_told_to_stop_alone_is_never_put_in_place(app, tmp_path):
    """The lock keeper stops whatever writes to the storage after a volume outage
    (`lock.sh`, `stop_writers`), while the lock may still be held. A `greycat restore` that exits with code 0 on TERM,
    after writing a storage that `greycat stats` opens, must not be put in place. The run that receives TERM passes it
    on to greycat and fails, whatever greycat's code: nothing is put in place."""
    fake_greycat(app, RESTORE_ENDS_CLEANLY_ON_TERM)
    first = start(app, "a", GC_MAINTENANCE="restore", GC_RESTORE_URL=archive_link(tmp_path))
    try:
        wait_or_fail(lambda: term_trap_set(app) and protected_pids(app), first)
        # the run that writes, and only it: as the keeper does
        for pid in protected_pids(app):
            os.kill(pid, signal.SIGTERM)
        first.wait(timeout=30)
    finally:
        stop(first)
    errors, output = first.stderr.read(), first.stdout.read()
    assert first.returncode == 1, errors
    # the run's own lines go to maintenance.log and the output, through `guarded`
    assert "restore: told to stop before it finished (exit code 0): it counts as failed" in output, output
    assert "restore failed: greycat restore failed" in errors and "restore: finished" not in output
    assert_nothing_in_place(app)
    assert (app / "storage" / "v0" / "gcdata.restoring" / "gcdata" / "program").exists()


def test_a_restore_stopped_because_the_lock_was_lost_is_never_put_in_place(app, tmp_path):
    """A restore run that exits with code 0 on TERM, and a lock that comes back, put no database in place.
    The watcher and the keeper stop `greycat restore` when the lock passes to another instance, and it exits with
    code 0. The run that receives TERM fails, and the lock is read again before the rename: the new folder stays beside
    the storage."""
    fake_greycat(app, RESTORE_ENDS_CLEANLY_ON_TERM)
    first = start(app, "a", GC_MAINTENANCE="restore", GC_RESTORE_URL=archive_link(tmp_path))
    try:
        wait_or_fail(lambda: term_trap_set(app), first)
        lock = app / "storage" / "v0" / "instance.lock"
        assert taken_by_another(lock, "b", lambda: first.poll() is not None, 30)
    finally:
        stop(first)
    errors = first.stderr.read()
    assert first.returncode == 1, errors
    assert "lock lost" in errors
    assert "restore failed:" in errors and "Nothing has been put in place" in errors, errors
    assert not any(line.startswith("serve") for line in launches(app))
    assert_nothing_in_place(app)
    assert (app / "storage" / "v0" / "gcdata.restoring" / "gcdata" / "index.bin").read_text() == "test archive"


def test_a_greycat_restore_that_ignores_term_is_killed_with_its_run_before_the_lock_is_released(app, tmp_path):
    """Past the stop bound, the launcher kills the maintenance run (the
    subshell of `in_folder`). Its child, `greycat restore`, must not run on as an orphan once the lock is released,
    so the children are killed first: once the launcher has exited, no GreyCat is left."""
    fake_greycat(app, 'if [ "$1" = "restore" ]; then echo $$ > "$(dirname "$0")/../restore.pid"; trap "" TERM; '
                      'sleep 60 & wait $!; exit 0; fi')
    first = start(app, "a", GC_MAINTENANCE="restore", GC_RESTORE_URL=archive_link(tmp_path), GC_LOCK_EXPIRY_SECONDS="6",
                  GC_LOCK_HEARTBEAT_SECONDS="1", GC_STOP_TIMEOUT_SECONDS="6")
    try:
        wait_or_fail(lambda: (app / "restore.pid").exists() and (app / "restore.pid").read_text().strip(), first)
        pid = int((app / "restore.pid").read_text())
        first.send_signal(signal.SIGTERM)
        first.wait(timeout=25)
    finally:
        stop(first)
    errors = first.stderr.read()
    assert "killed (KILL)" in errors, errors
    # killed, it may stay a zombie until its new parent collects it
    assert wait_for(lambda: not alive_pid(pid), 5), f"greycat restore {pid} outlived the launcher"
    assert released(app / "storage" / "v0" / "instance.lock")
    assert_nothing_in_place(app)


@pytest.mark.parametrize("during", ["restore", "stats"])
def test_a_restore_interrupted_by_a_stop_of_the_launcher_is_never_put_in_place(app, tmp_path, during):
    """TERM reaches the launcher while the restore writes, or while `greycat stats` reads the result: the orderly stop
    ends the run (`greycat restore` exits with code 0) and the launcher exits. Nothing is put in place, the lock is
    released, and the next normal start refuses while the new folder is there."""
    fake_greycat(app, RESTORE_ENDS_CLEANLY_ON_TERM if during == "restore" else STATS_WAITS)
    first = start(app, "a", GC_MAINTENANCE="restore", GC_RESTORE_URL=archive_link(tmp_path))
    try:
        wait_or_fail(lambda: any(line.startswith(during) for line in launches(app)), first)
        first.send_signal(signal.SIGTERM)
        first.wait(timeout=30)
    finally:
        stop(first)
    errors = first.stderr.read()
    assert not any(line.startswith("serve") for line in launches(app)), errors
    assert_nothing_in_place(app)
    assert released(app / "storage" / "v0" / "instance.lock")


# `greycat defrag` that goes on compacting for a long while and exits with code 0 on TERM, as
# RESTORE_ENDS_CLEANLY_ON_TERM does
DEFRAG_ENDS_CLEANLY_ON_TERM = ('if [ "$1" = "defrag" ]; then sleep 60 & nap=$!; trap \'kill "$nap"; exit 0\' TERM; '
                               ': > "$(dirname "$0")/../term-trap-set"; wait "$nap"; exit 0; fi')


@pytest.mark.parametrize("stopped_by", ["lock keeper", "watcher"])
def test_a_compaction_told_to_stop_never_counts_as_finished(app, stopped_by):
    """A `greycat defrag` that exits with code 0 on TERM is not a finished compaction: after a short volume outage
    (the lock keeper stops whatever writes, while the lock comes back) GreyCat would start on a half-compacted
    storage. The compaction runs through `in_folder`, as the restore does: told to stop, it fails, whatever
    greycat's code, and GreyCat is not started.
    When the lock has passed to another instance (the watcher's case), the run is killed at once (KILL), the lock is
    read before the run's code (`! lock_held`), and the log gives that reason; the other instance's lease is left
    alone."""
    fake_greycat(app, DEFRAG_ENDS_CLEANLY_ON_TERM)
    first = start(app, "a", GC_MAINTENANCE="defrag")
    lock = app / "storage" / "v0" / "instance.lock"
    try:
        wait_or_fail(lambda: term_trap_set(app) and protected_pids(app), first)
        if stopped_by == "lock keeper":
            # the run that writes, and only it: as the keeper does (`lock.sh`, `stop_writers`)
            for pid in protected_pids(app):
                os.kill(pid, signal.SIGTERM)
            first.wait(timeout=30)
        else:
            assert taken_by_another(lock, "b", lambda: first.poll() is not None, 30)
    finally:
        stop(first)
    errors, output = first.stderr.read(), first.stdout.read()
    assert first.returncode == 1, errors
    if stopped_by == "lock keeper":
        assert "defrag: told to stop before it finished (exit code 0): it counts as failed" in output, output
        assert "compaction failed: GreyCat is not started" in errors, errors
    else:
        # Another instance may already write: the run and its GreyCat are killed at once (KILL), with no time to say
        # more. The lock keeper ("lock lost: the storage has passed to instance b") and the watcher ("the storage has
        # passed to another instance") both kill on seeing the loss: whichever sees it first, so either line can come.
        assert "the storage has passed to" in errors, errors
        assert "compaction failed: the lock no longer belongs to this instance at the end of the compaction" in errors
        assert holder(lock) == "b"
    assert "compaction: finished" not in output
    assert not any(line.startswith("serve") for line in launches(app))
    # the marker stays, and no start serves until a compaction finishes (test_run_compaction_marker.py)
    assert (app / "storage" / "v0" / "gcdata.compacting").is_file()


def test_a_stop_during_the_download_of_the_archive_ends_it_at_once(app, tmp_path):
    """Bash runs the TERM trap only once a foreground command has ended, so a download in the foreground
    would ignore a stop for hours, until the platform kills everything. The download runs in the background: on
    TERM the launcher stops it, removes the partial archive and the empty new folder, logs why, and releases the
    lock. The download is simulated by a curl that sleeps."""
    path = shadowed(app, "curl", 'echo $$ > "$(dirname "$0")/../curl.pid"\nexec sleep 60\n')
    first = start(app, "a", PATH=path, GC_MAINTENANCE="restore", GC_RESTORE_URL=archive_link(tmp_path))
    try:
        wait_or_fail(lambda: (app / "curl.pid").exists() and (app / "curl.pid").read_text().strip(), first)
        pid = int((app / "curl.pid").read_text())
        first.send_signal(signal.SIGTERM)
        # well before the 60 s of the fake download
        first.wait(timeout=20)
    finally:
        stop(first)
    errors = first.stderr.read()
    assert "restore: download stopped before it finished, nothing has been put in place" in errors, errors
    assert wait_for(lambda: not alive_pid(pid), 5), f"curl {pid} outlived the launcher"
    assert not (app / "storage" / "v0" / "gcdata.restoring").exists()
    assert "download stopped before it finished" in (app / "storage" / "v0" / "maintenance.log").read_text()
    assert released(app / "storage" / "v0" / "instance.lock")
    assert_nothing_in_place(app)


# The lines that end a restore in maintenance.log, as the documents list them for the operator
RESTORE_ENDS = ("restore: finished", "restore: the restored database is in", "restore failed:", "restore: download failed",
                "restore: download stopped before it finished")
# the lines a restore writes on its way, before any end
RESTORE_PROGRESS = ("restore: downloading", "restore: $(wc -c")


def test_the_documents_list_every_line_that_ends_a_restore():
    """The line that follows the last `restore: downloading` is always the size of the archive, never the
    result, so the documents list the ends themselves. Every line run.sh writes to maintenance.log about a restore
    is either a progress line, a refusal, or one of the ends the documents list: the launcher's README.md and the
    restore steps of deploy/linux both list every end."""
    run = (HERE / "run.sh").read_text()
    # a message may go on over several lines, each ended by a backslash, before it reaches `tee -a "$LOG"`
    written = re.findall(r'echo "(restore[^"]*)"(?:[^\n]*\\\n)*[^\n]*\$LOG', run)
    assert len(written) >= 8, written
    for line in written:
        if line.startswith(RESTORE_PROGRESS) or line.startswith("restore refused"):
            continue
        assert line.startswith(RESTORE_ENDS), f"run.sh ends a restore with a line the documents do not list: {line}"
    documents = {"deploy/launcher/README.md": (HERE / "README.md").read_text(),
                 "deploy/linux/docs/restore.md": (HERE.parent / "linux" / "docs" / "restore.md").read_text()}
    for end in RESTORE_ENDS:
        assert f'echo "{end}' in run or f'"{end}' in run, end
        for name, document in documents.items():
            assert f"`{end}" in document, f"{name} does not list {end}"
    for name, document in documents.items():
        assert "no end line" in document and "leaving aside `restore refused`" in document, name


def test_a_folder_left_by_an_unfinished_restore_stops_a_new_restore_before_the_port_is_opened(app, tmp_path):
    """The new folder of a restore that did not finish is never reused: two runs never mix in it. The start stops
    before the download and before the placeholder server, and says to remove the folder."""
    left = app / "storage" / "v0" / "gcdata.restoring" / "gcdata"
    left.mkdir(parents=True)
    (left / "index.bin").write_text("half\n")
    first = start(app, "a", PATH=fake_busybox(app), GC_MAINTENANCE="restore", GC_RESTORE_URL=archive_link(tmp_path))
    errors = finished(first)
    assert first.returncode == 1, errors
    assert "an earlier restore that did not finish left" in errors and "Remove it" in errors
    assert launches(app) == []
    assert_nothing_in_place(app)
    assert (left / "index.bin").read_text() == "half\n"


@pytest.mark.parametrize("maintenance", [None, "defrag"])
def test_a_folder_left_by_an_unfinished_restore_stops_a_start_that_would_serve(app, maintenance):
    """After a failed restore on a volume that has not served yet (no `initialised`),
    the storage is empty: a normal start would serve it as a new database, and /ready answer 200. While the new folder
    is there, no start serves, before anything listens on the port. This also covers a stop between the removal of the
    empty storage folder and the rename."""
    left = app / "storage" / "v0" / "gcdata.restoring" / "gcdata"
    left.mkdir(parents=True)
    first = start(app, "a", PATH=fake_busybox(app), GC_MAINTENANCE=maintenance)
    errors = finished(first)
    assert first.returncode == 1, errors
    assert "was left by a restore that did not finish: GreyCat is not started" in errors
    assert launches(app) == []
    assert not (app / "webroot" / "ready").exists()


def test_a_storage_folder_with_a_trailing_slash_keeps_the_new_folder_beside_the_storage(app, tmp_path):
    """With a trailing slash kept on the storage, the new folder would be named `.restoring`, inside the storage:
    the storage would no longer be empty, and the next start would pass the check. Trailing slashes are dropped, and
    the new folder is named from the resolved storage folder."""
    first = start(app, "a", GC_STORE_DIR="storage/v0//", GC_MAINTENANCE="restore",
                  GC_RESTORE_URL=archive_link(tmp_path))
    errors = finished(first)
    assert first.returncode == 0, errors
    assert (app / "storage" / "v0" / "gcdata" / "index.bin").read_text() == "test archive"
    assert sorted(path.name for path in (app / "storage" / "v0" / "gcdata").iterdir()) == ["index.bin", "program"]


@pytest.mark.parametrize("value", ["/", "storage/..", "."])
def test_a_storage_folder_that_is_not_a_folder_of_its_own_stops_the_start(app, value):
    errors = refused_at_start(app, GC_STORE_DIR=value)
    assert "GC_STORE_DIR must name a storage folder of its own" in errors


def shadowed(app, name, script):
    """A PATH in which the command `name` is replaced by `script` (bash), for the launcher alone."""
    folder = app / "shadow"
    folder.mkdir(exist_ok=True)
    (folder / name).write_text("#!/usr/bin/env bash\n" + script)
    (folder / name).chmod(0o755)
    return f"{folder}:{os.environ['PATH']}"


def test_a_rename_that_fails_puts_nothing_in_place(app, tmp_path):
    path = shadowed(app, "mv", 'case "$*" in *restoring/gcdata*) exit 1 ;; esac\nexec /bin/mv "$@"\n')
    first = start(app, "a", PATH=path, GC_MAINTENANCE="restore", GC_RESTORE_URL=archive_link(tmp_path))
    errors = finished(first)
    assert first.returncode == 1, errors
    assert "the restored database could not be renamed" in errors
    assert not (app / "storage" / "v0" / "initialised").exists()
    assert (app / "storage" / "v0" / "gcdata.restoring" / "gcdata" / "index.bin").exists()
    # the next normal start refuses: the storage folder is gone and the new folder is there
    second = start(app, "a")
    errors = finished(second)
    assert second.returncode == 1 and "was left by a restore that did not finish" in errors, errors


@pytest.mark.parametrize("around", ["lock lost during the rename", "keeper lost during the rename",
                                    "database folder back before the rename"])
def test_a_restore_that_loses_the_lock_around_the_rename_does_not_finish(app, tmp_path, around):
    """A launcher frozen past the lock's expiry, between its last check of the lock and the rename: another one takes
    the lock and creates the database folder. `mv` would put the restored database in gcdata/gcdata, and the log say
    "restore: finished". A database folder present at the rename stops the restore before it; the lock is read again
    after the rename, and a lost lock leaves the new folder in place, so that no start serves. A `mv` that hands the
    lock to another instance, or an `rmdir` after which the folder is there again, stands in for the other launcher.
    A lock still in this launch's name counts as lost once its keeper is dead (`lock_held`): a `mv` that only kills
    the keeper stands for that case."""
    lock = app / "storage" / "v0" / "instance.lock"
    keeper = f"lock.sh keep {os.path.realpath(app)}/storage/v0/instance.lock"
    taken = app / "takeover.done"
    if around == "lock lost during the rename":
        # the other instance creates the next entry of the lease, and this launch's keeper, killed, does not answer
        takeover = lease_command(f'"{lock}"', "b", 90)
        path = shadowed(app, "mv", f'/bin/mv "$@" || exit 1\ncase "$*" in *restoring/gcdata*)\n'
                                   f'  pkill -KILL -f "{keeper}"\n  {takeover}\n  : > "{taken}" ;;\nesac\nexit 0\n')
    elif around == "keeper lost during the rename":
        # the lease stays this launch's: only the keeper is gone
        path = shadowed(app, "mv", f'/bin/mv "$@" || exit 1\ncase "$*" in *restoring/gcdata*)\n'
                                   f'  pkill -KILL -f "{keeper}" ;;\nesac\nexit 0\n')
    else:
        path = shadowed(app, "rmdir", '/bin/rmdir "$@" || exit 1\ncase "$1" in */gcdata) mkdir "$1" ;; esac\nexit 0\n')
    first = start(app, "a", PATH=path, GC_MAINTENANCE="restore", GC_RESTORE_URL=archive_link(tmp_path))
    errors = finished(first)
    assert first.returncode == 1, errors
    assert "restore: finished" not in errors
    assert not (app / "storage" / "v0" / "initialised").exists()
    assert not (app / "storage" / "v0" / "gcdata" / "gcdata").exists()
    if around != "database folder back before the rename":
        assert "the lock no longer belongs to this instance after the rename" in errors, errors
        assert (app / "storage" / "v0" / "gcdata" / "index.bin").exists()
        assert (app / "storage" / "v0" / "gcdata.restoring").is_dir()
    if around == "lock lost during the rename":
        assert taken.exists()
        assert holder(lock) == "b"
    elif around == "database folder back before the rename":
        assert "appeared again before the rename" in errors and "Nothing has been put in place" in errors, errors
        assert (app / "storage" / "v0" / "gcdata.restoring" / "gcdata" / "index.bin").exists()


def test_a_storage_written_during_the_restore_gets_nothing_put_in_place(app, tmp_path):
    """The storage is read again just before the rename: if something wrote to it during the restore, the restored
    folder is not put over it. The writer is simulated by the fake `greycat restore`, which also writes beside
    itself."""
    fake_greycat(app, 'if [ "$1" = "restore" ]; then echo intruder > ../gcdata/intruder; fi')
    first = start(app, "a", GC_MAINTENANCE="restore", GC_RESTORE_URL=archive_link(tmp_path))
    errors = finished(first)
    assert first.returncode == 1, errors
    assert f"the database {(app / 'storage' / 'v0' / 'gcdata').resolve()} is no longer empty" in errors
    assert [path.name for path in (app / "storage" / "v0" / "gcdata").iterdir()] == ["intruder"]
    assert (app / "storage" / "v0" / "gcdata.restoring" / "gcdata" / "index.bin").exists()
@pytest.mark.parametrize("proof", ["file", "link that leads nowhere"])
@pytest.mark.parametrize("maintenance", [None, "defrag"])
def test_an_empty_storage_on_a_volume_that_has_served_is_never_served(app, maintenance, proof):
    """A storage moved aside, lost or cleared, after the volume has served a database,
    is not replaced by an empty one. The start stops before the port is opened (the fake busybox proves that the
    placeholder server never started), and says what to do. The proof of service counts by its name in the listing of
    the storage folder: a link that leads nowhere stops the start as a file does."""
    (app / "storage" / "v0" / "gcdata").mkdir(parents=True)
    if proof == "file":
        (app / "storage" / "v0" / "initialised").write_text("2026-11-20T05:20:00Z\n")
    else:
        (app / "storage" / "v0" / "initialised").symlink_to(app / "nowhere" / "initialised")
    first = start(app, "a", PATH=fake_busybox(app), GC_MAINTENANCE=maintenance)
    errors = finished(first)
    assert first.returncode == 1, errors
    assert "is empty, but" in errors and "has been served from this volume" in errors
    assert "restore it (GC_MAINTENANCE=restore)" in errors and "remove" in errors
    assert launches(app) == []
    assert released(app / "storage" / "v0" / "instance.lock")


def test_a_cold_start_serves_an_empty_storage_then_records_that_it_has_served(app):
    """A new installation starts from an empty storage with no setting. Once every account is set up, the proof of
    service is written next to the storage, outside it."""
    proof = app / "storage" / "v0" / "initialised"
    first = start(app, "a")
    try:
        wait_or_fail(proof.exists, first, 20)
        assert any(line.startswith("serve") for line in launches(app))
    finally:
        stop(first)
    assert not (app / "storage" / "v0" / "gcdata" / "initialised").exists()


def test_a_proof_of_service_that_cannot_be_written_yet_stops_nothing_and_is_tried_again(app):
    """A short outage of the volume stops nothing else (see lock.sh): while the proof cannot be written, GreyCat keeps
    serving, the log says so once, and the proof is written as soon as the volume takes it. The outage is simulated by a
    link to a folder that does not exist yet, beside a database that holds data: beside an empty one, the name
    `initialised` stops the start, even as a link that leads nowhere (the launcher reads the folder's listing)."""
    target = app / "outage" / "initialised"
    filled_storage(app)
    (app / "storage" / "v0" / "initialised").symlink_to(target)
    first = start(app, "a")
    try:
        # the launcher writes this line just after its first attempt at the proof (the test's timeout bounds the read)
        assert any("GreyCat is ready" in line for line in first.stdout), first.stderr.read()
        assert first.poll() is None
        assert not target.exists()
        target.parent.mkdir()
        assert wait_for(target.exists, 10)
        assert first.poll() is None
    finally:
        stop(first)
    errors = first.stderr.read()
    assert errors.count("could not be written (the volume refuses writes)") == 1, errors
    assert "already in the storage folder (a link that leads nowhere?): an empty database is still refused" in errors, errors


@pytest.mark.parametrize("setting", ["GC_ADMIN_PASSWORD", "GC_AUTOMATE_PASSWORD", "GC_READER_PASSWORD", "GC_WRITER_PASSWORD"])
def test_a_short_password_stops_the_start(app, setting):
    """Logging in to GreyCat 8.4.666 has no throttle. A password shorter than 32 characters stops the start, before
    the lock and GreyCat. The message names the setting and says how to generate one, without the value."""
    with_token(app)
    short = "short-" + "y" * 25  # 31 characters
    others = {name: LONG(name.lower()) for name in ("GC_ADMIN_PASSWORD", "GC_AUTOMATE_PASSWORD", "GC_READER_PASSWORD", "GC_WRITER_PASSWORD")}
    first = start(app, "a", PATH=fake_curl(app), **{**others, setting: short})
    try:
        assert first.wait(timeout=20) == 1
    finally:
        stop(first)
    errors = first.stderr.read()
    assert setting in errors and "32 characters" in errors and "openssl rand -hex 32" in errors
    assert short not in errors and "yyyy" not in errors
    # no lock, no GreyCat, no account
    assert launches(app) == [] and bodies(app) == []
    assert lease(app / "storage" / "v0" / "instance.lock") is None


def test_a_password_of_32_characters_is_taken(app):
    with_token(app)
    exact = "zyxwvuts" * 4
    first = start(app, "a", PATH=fake_curl(app), GC_READER_PASSWORD=exact)
    try:
        assert wait_for(lambda: ["reader", exact] in [json.loads(body) for body in bodies(app)])
    finally:
        stop(first)


def test_no_password_is_in_the_environment_of_greycat(app):
    """The four passwords do not stay in the environment of `greycat serve` for its whole life (ps eww). They leave the
    environment before the first launch: the fake GreyCat records its own.
    The accounts are still set up, with their passwords."""
    secrets = {"GC_AUTOMATE_PASSWORD": LONG("env-automate"), "GC_READER_PASSWORD": LONG("env-reader"),
               "GC_WRITER_PASSWORD": LONG("env-writer"), "GC_ADMIN_PASSWORD": LONG("env-admin"),
               "GC_WARM_UP_PASSWORD": LONG("env-warm-up")}
    with_token(app)
    first = start(app, "a", PATH=fake_curl(app), **secrets)
    try:
        wait_or_fail(lambda: len(bodies(app)) >= 4, first, ACCOUNTS_WAIT)
        assert wait_for(lambda: (app / "server_env.txt").exists())
    finally:
        stop(first)
    seen = (app / "server_env.txt").read_text()
    # the reading really is that of the server started by run.sh
    assert "GREYCAT_PORT=" in seen
    assert "PASSWORD" not in seen
    for value in secrets.values():
        assert value not in seen
    assert sorted(json.loads(body)[0] for body in bodies(app)) == ["admin", "automate", "reader", "writer"]
    assert ["writer", LONG("env-writer")] in [json.loads(body) for body in bodies(app)]


def test_the_warm_up_reads_the_password_of_the_reader_without_it_in_the_environment(app, tmp_path):
    """The warm-up runs in a subprocess of the script,
    which hands it the password through a variable that is not exported: it logs in, and the fake curl that
    receives the login has no password in its environment."""
    with_token(app)
    shutil.copy(HERE / "warmup.sh", app / "scripts" / "warmup.sh")
    (app / "queries.txt").write_text("ASK { ?s ?p ?o }\n")
    folder = app / "fake"
    folder.mkdir(exist_ok=True)
    # fake curl: the warm-up login (without -K) records its body and its environment, and returns a session
    (folder / "curl").write_text("""#!/usr/bin/env bash
dir="$(dirname "$0")/.."
case " $* " in
  *" -K "*) cat /dev/fd/3 > /dev/null; { cat; echo "--end--"; } >> "$dir/curl_bodies.txt" ;;
  *"runtime::Identity::login"*) env >> "$dir/curl_env.txt"; cat >> "$dir/login.txt"; printf '"session"' ;;
  *) printf '200 0.1' ;;
esac
exit 0
""")
    (folder / "curl").chmod(0o755)
    first = start(app, "a", PATH=f"{folder}:{os.environ['PATH']}", GC_WARM_UP="1", GC_WARM_UP_FILE="queries.txt",
                  GC_READER_PASSWORD=LONG("warm"))
    try:
        # the fake curl records its environment before the login: the test, which stops everything as soon as the
        # login has been read, could otherwise read the environment before it is written
        assert wait_for(lambda: (app / "login.txt").exists() and LONG("warm") in (app / "login.txt").read_text())
        assert (app / "curl_env.txt").exists()
    finally:
        stop(first)
    assert json.loads((app / "login.txt").read_text()) == ["reader", LONG("warm")]
    assert LONG("warm") not in (app / "curl_env.txt").read_text()


# --- Port taken before GreyCat: the root token never goes elsewhere -----------------------------------------------------

def thief_on_a_port():
    """Another program that holds a port before GreyCat: it answers 200 to everything, and keeps every request it
    receives."""
    received = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def answer(self):
            size = int(self.headers.get("Content-Length") or 0)
            received.append(str(self.headers) + self.rfile.read(size).decode(errors="replace"))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        do_GET = do_POST = answer

        def log_message(self, *args):
            pass

    thief = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=thief.serve_forever, daemon=True).start()
    return thief, received


@pytest.mark.parametrize("warm_up", [False, True], ids=["accounts", "warm-up only"])
def test_the_root_token_and_the_passwords_never_go_to_a_program_that_took_the_port_first(app, warm_up):
    """run.sh sets the account passwords through HTTP calls to the GreyCat it has just started, with
    the storage's root token. Another program may already hold the port (GreyCat could not take it): the start wait
    sees its answer, and the root token, then every password, would be sent to it. run.sh checks that the port is held
    by the GreyCat started here alone, before every call that carries a secret; otherwise it stops without sending
    anything. The real curl is used: whatever it would send reaches the fake server."""
    with_token(app)
    thief, received = thief_on_a_port()
    settings = {"GC_START_TIMEOUT_SECONDS": "5"}
    if warm_up:
        shutil.copy(HERE / "warmup.sh", app / "scripts" / "warmup.sh")
        (app / "queries.txt").write_text("ASK { ?s ?p ?o }\n")
        # the warm-up's own password belongs to no account: the warm-up is the only call with a secret
        settings.update(GC_WARM_UP="1", GC_WARM_UP_FILE="queries.txt",
                        GC_WARM_UP_PASSWORD=LONG("stolen-warm-up"))
    else:
        settings.update(GC_ADMIN_PASSWORD=LONG("stolen-admin"), GC_AUTOMATE_PASSWORD=LONG("stolen-automate"))
    first = start(app, "a", GC_PORT=str(thief.server_address[1]), **settings)
    try:
        # without the check, run.sh does not stop: it serves the fake GreyCat, and the test reads what the other
        # one received
        code = first.wait(timeout=30)
    except subprocess.TimeoutExpired:
        code = None
    finally:
        stop(first)
        thief.shutdown()
    errors = first.stderr.read()
    seen = "\n".join(received)
    assert "test-root-token" not in seen and "stolen-" not in seen, seen
    if not warm_up:
        assert not any(line.startswith("call") for line in launches(app)), launches(app)
    # the other program's answer does not count: GreyCat never answered on a port of its own
    assert code == 1 and "GreyCat did not answer within 5 s" in errors, errors
    # the stop is an orderly stop: GreyCat stopped, lock released
    assert released(app / "storage" / "v0" / "instance.lock")


def test_the_accounts_are_set_when_greycat_holds_its_port(app):
    """The fake GreyCat holds its port, the check passes, and the account is set up
    (the fake curl records the call body)."""
    with_token(app)
    first = start(app, "a", PATH=fake_curl(app), GC_AUTOMATE_PASSWORD=LONG("right-port"))
    try:
        wait_or_fail(lambda: any(json.loads(body)[0] == "automate" for body in bodies(app)), first, ACCOUNTS_WAIT)
    finally:
        stop(first)
    errors = first.stderr.read()
    assert "is not held by" not in errors, errors


@pytest.mark.parametrize("listening, expected", [
    (["12345"], 0),
    (["12345", "777"], 1),
    ([], 1),
    (["777"], 1),
], ids=["only GreyCat listens", "another also listens", "nobody listens", "only another listens"])
def test_the_port_check_reads_proc_under_linux(tmp_path, listening, expected):
    """On Linux (Clever Cloud, the pod), `ours` reads /proc: the sockets listening on the port (/proc/net/tcp and tcp6,
    state 0A) must all be held by the GreyCat process (/proc/PID/fd). This test machine has no /proc: the function is
    run as written in run.sh, on a fake /proc."""
    text = (HERE / "run.sh").read_text()
    body = text[text.index("ours() {"):]
    body = body[:body.index("\n}\n") + 3]
    proc = tmp_path / "proc"
    (proc / "net").mkdir(parents=True)
    header = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
    rows = [f"   {n}: 00000000:1F90 00000000:0000 0A 00000000:00000000 00:00000000 00000000  1000        0 {inode} 1 0 100 0 0 10 0\n"
            for n, inode in enumerate(listening)]
    # an established connection on the same port (state 01) and a listener on another port do not count
    rows.append("   8: 0100007F:1F90 0100007F:D431 01 00000000:00000000 00:00000000 00000000  1000        0 999 1 0 20 4 30 10 -1\n")
    rows.append("   9: 00000000:1F91 00000000:0000 0A 00000000:00000000 00:00000000 00000000  1000        0 888 1 0 100 0 0 10 0\n")
    (proc / "net" / "tcp").write_text(header + "".join(rows[:1]) + "".join(rows[2:]) if len(listening) > 1 else header + "".join(rows))
    tcp6 = header
    if len(listening) > 1:
        tcp6 += ("   0: 00000000000000000000000000000000:1F90 00000000000000000000000000000000:0000 0A 00000000:00000000 "
                 f"00:00000000 00000000  1000        0 {listening[1]} 1 0 100 0 0 10 0\n")
    (proc / "net" / "tcp6").write_text(tcp6)
    fd = proc / "4242" / "fd"
    fd.mkdir(parents=True)
    os.symlink("socket:[12345]", fd / "3")
    os.symlink("/dev/null", fd / "0")
    script = body.replace("/proc/", f"{proc}/") + "\nPORT=8080\nours 4242\n"
    done = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert done.returncode == expected, done.stderr


def busy_proc(root, closing, descriptors):
    """A fake /proc of a Linux machine where GreyCat (process 4242) listens on port 8080 on every IPv6 address (inode
    12345). `closing` other sockets wait to close (TIME_WAIT, state 06), half of them on that port, as the connections
    of the tests leave them; GreyCat holds `descriptors` files of its storage open beside its socket."""
    proc = root / "proc"
    (proc / "net").mkdir(parents=True)
    header = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
    rows = [f"{n:4d}: 0100007F:{0x1F90 if n % 2 else 0x4E20 + n % 1000:04X} 0100007F:{0xC000 + n % 16000:04X} 06 "
            "00000000:00000000 03:00001234 00000000     0        0 0 3 0000000000000000\n" for n in range(closing)]
    (proc / "net" / "tcp").write_text(header + "".join(rows))
    (proc / "net" / "tcp6").write_text(header + "   0: 00000000000000000000000000000000:1F90 00000000000000000000000000000000:0000 "
                                       "0A 00000000:00000000 00:00000000 00000000  1000        0 12345 1 0 100 0 0 10 0\n")
    fd = proc / "4242" / "fd"
    fd.mkdir(parents=True)
    os.symlink("socket:[12345]", fd / "3")
    for n in range(descriptors):
        os.symlink(f"/storage/gcdata/data_{n}.bin", fd / str(n + 4))
    return proc


def ours_function():
    """The `ours` function of run.sh, as written."""
    text = (HERE / "run.sh").read_text()
    start = text.index("\nours() {\n")
    return text[start:text.index("\n}\n", start) + 3]


def test_the_work_of_the_port_check_does_not_grow_with_the_sockets_and_descriptors_of_the_machine(tmp_path):
    """On Linux, `ours` runs the same commands, few of them, whether the machine holds 10 sockets and GreyCat 2 open
    files, or 20,000 sockets waiting to close and 90 open files: counted in the trace of bash, line by line. It finds
    the port held by GreyCat either way."""
    function = ours_function()

    def commands(closing, descriptors):
        proc = busy_proc(tmp_path / f"{closing}-{descriptors}", closing, descriptors)
        script = function.replace("/proc/", f"{proc}/") + "\nPORT=8080\nset -x\nours 4242\n"
        done = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60,
                              env={**os.environ, "PS4": "+ "})
        assert done.returncode == 0, done.stderr[-2000:]
        return sum(1 for line in done.stderr.splitlines() if line.startswith("+"))

    quiet = commands(10, 2)
    assert 0 < quiet <= 40, quiet
    assert commands(20000, 90) == quiet


@pytest.mark.parametrize("said, expected", [
    ("find: unrecognized: -lname", "stopped"),
    ("find: 'PROC/4242/fd/9': No such file or directory", "free"),
], ids=["find without -lname", "a descriptor closed during the search"])
def test_a_find_that_cannot_search_the_descriptors_stops_the_start_with_its_message(tmp_path, said, expected):
    """A find that cannot run its search (BusyBox's knows no -lname) stops the start and says why, instead of reading
    as a port held by another program. A descriptor that closes while find reads them is ordinary: the answer is no,
    and nothing is said."""
    proc = busy_proc(tmp_path, 0, 2)
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "find").write_text(f"#!/bin/sh\necho \"{said.replace('PROC', str(proc))}\" >&2\nexit 1\n")
    (tools / "find").chmod(0o755)
    script = ours_function().replace("/proc/", f"{proc}/") + "\nPORT=8080\nif ours 4242; then echo held; else echo free; fi\n"
    done = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60,
                          env={**os.environ, "PATH": f"{tools}:{os.environ['PATH']}"})
    if expected == "stopped":
        assert done.returncode == 1 and done.stdout == "", (done.stdout, done.stderr)
        assert "find: unrecognized: -lname" in done.stderr and "-lname (GNU or BSD find): stopping" in done.stderr
    else:
        assert (done.returncode, done.stdout.strip(), done.stderr) == (0, "free", "")


def test_the_port_of_a_test_is_outside_the_ephemeral_ports():
    """The test ports are drawn outside the macOS and Linux ephemeral port ranges (see `free_port`)."""
    ports = [free_port() for _ in range(200)]
    assert all(20000 <= port < 32768 for port in ports)


def test_a_port_is_not_handed_out_twice_while_its_server_may_be_starting():
    """Two instances started one after the other must not get the same port before the first one listens (see
    `free_port`). Without the list of recent ports, 64 draws in a slice of 798 repeat a port nine times out of ten."""
    ports = [free_port() for _ in range(300)]
    for start in range(len(ports) - 63):
        window = ports[start:start + 64]
        assert len(set(window)) == 64, window


def test_a_slice_without_any_free_port_fails_at_once(monkeypatch):
    """`free_port` never loops for ever when no port of its slice comes free. Every draw here gives a port held by
    this test, and the list of recent ports is emptied: each draw reaches the probe, which cannot bind the port.
    `free_port` gives up after its draws, and names the slice."""
    held = socket.socket()
    held.bind(("0.0.0.0", free_port()))
    try:
        monkeypatch.setattr(sys.modules[__name__], "RECENT_PORTS", collections.deque(maxlen=64))
        monkeypatch.setattr(random, "randrange", lambda *_: held.getsockname()[1])
        started = time.time()
        with pytest.raises(RuntimeError, match="no free port between"):
            free_port()
        assert time.time() - started < 10
    finally:
        held.close()

def test_the_check_of_the_port_stays_fast_with_thousands_of_closing_sockets(tmp_path):
    """`ours` does not read /proc/net/tcp and tcp6 line by line: the kernel rebuilds the table on every read, and with
    6,500 sockets waiting to close (TIME_WAIT), one call that way outlasts the tests' timeout on a Linux platform
    machine. Here, run.sh's function, as it is, after 4,000 closed connections:
    it says the port is held by this process, in under 3 seconds. On macOS, it goes through lsof."""
    text = (HERE / "run.sh").read_text()
    start = text.index("\nours() {\n")
    function = text[start:text.index("\n}\n", start) + 3]
    server = socket.socket(socket.AF_INET6 if socket.has_ipv6 else socket.AF_INET)
    server.bind(("::1" if socket.has_ipv6 else "127.0.0.1", 0))
    server.listen(512)
    port = server.getsockname()[1]
    with server:
        def accept():
            while True:
                try:
                    client, _ = server.accept()
                except OSError:
                    return
                client.close()
        threading.Thread(target=accept, daemon=True).start()
        for _ in range(4000):
            with socket.create_connection(server.getsockname()[:2]) as client:
                client.recv(1)
        script = tmp_path / "ours.sh"
        script.write_text(f"set -euo pipefail\nPORT={port}{function}\nif ours {os.getpid()}; then echo held; else echo free; fi\n")
        started = time.monotonic()
        done = subprocess.run(["bash", str(script)], capture_output=True, text=True, timeout=60)
        took = time.monotonic() - started
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "held"
    assert took < 3, f"{took:.1f} s to find out who holds the port"


# --- accepted GREYCAT_ settings, call address, silent GreyCat ---------------------------------------------------------

REFUSED = ["GREYCAT_USER", "GREYCAT_URL", "GREYCAT_TOKEN", "GREYCAT_UNSECURE", "GREYCAT_STORE_PATHS", "GREYCAT_KEY",
           "GREYCAT_KEYSAFE", "GREYCAT_WEBROOT", "GREYCAT_MODE", "GREYCAT_PASSWORD", "GREYCAT_WRITE_USER",
           "GREYCAT_WRITE_PASSWORD", "GREYCAT_PORT", "GREYCAT_CACHE", "GREYCAT_CA_PATH", "GREYCAT_WORLD", "GREYCAT_UNKNOWN"]


@pytest.mark.parametrize("name", REFUSED)
def test_a_greycat_setting_outside_the_list_stops_before_anything_starts(app, name):
    """run.sh also controls the GREYCAT_ settings, not just GC_ and TRIPLESTORE_. GREYCAT_USER, the setting for the
    bridge's GreyCat account, would have GreyCat serve every unauthenticated request under that account; GREYCAT_URL
    would send the root token elsewhere. Any GREYCAT_ setting outside the accepted list stops the start, with its name
    and never its value, before the lock is acquired and before GreyCat."""
    value = "secret-test-value"
    first = start(app, "a", **{name: value})
    try:
        code = first.wait(timeout=30)
    finally:
        stop(first)
    errors = first.stderr.read()
    assert code == 1 and f"{name}:" in errors and "nothing is started" in errors, errors
    assert value not in errors
    assert launches(app) == []
    assert lease(app / "storage" / "v0" / "instance.lock") is None


def test_the_bridge_and_impersonation_settings_say_why(app):
    for name, why in (("GREYCAT_USER", "unauthenticated"), ("GREYCAT_URL", "root token"), ("GREYCAT_PASSWORD", "bridge"),
                      ("GREYCAT_UNSECURE", "with no authentication at all"), ("GREYCAT_PORT", "GC_PORT")):
        done = subprocess.run(["bash", str(app / "scripts" / "run.sh")], env={"PATH": os.environ["PATH"], name: "x"}, cwd=app,
                              capture_output=True, text=True, timeout=30)
        assert done.returncode == 1 and why in done.stderr, (name, done.stderr)


def test_the_admitted_greycat_settings_reach_greycat(app):
    """The GreyCat settings the repository sets (workers, cache, timeout, metrics, session, log) and the installation
    ones get through, and GreyCat receives them."""
    admitted = {"GREYCAT_REQUEST_TTL": "300s", "GREYCAT_WORKERS": "3", "GREYCAT_WORKERS_SMALL": "1", "GREYCAT_WORKERS_LARGE": "1",
                "GREYCAT_CACHE_RATIO_SMALL": "1", "GREYCAT_CACHE_RATIO_LARGE": "40", "GREYCAT_METRICS": "host,task,http",
                "GREYCAT_VALIDITY": "1day", "GREYCAT_LOG": "info", "GREYCAT_VERSION": "8.4.666-stable",
                "GREYCAT_EXPLORER_VERSION": "8.4.133-stable", "GREYCAT_ARCH": "x64-linux", "GREYCAT_TEST_ALLOW_UNLISTED_CHECKSUM": "0"}
    first = start(app, "a", **admitted)
    try:
        assert wait_for(lambda: (app / "server_env.txt").exists() and "GREYCAT_LOG=" in (app / "server_env.txt").read_text())
        assert first.poll() is None
        seen = (app / "server_env.txt").read_text().splitlines()
        for name, value in admitted.items():
            assert f"{name}={value}" in seen
    finally:
        stop(first)


def test_the_list_is_written_where_the_settings_of_run_sh_are_documented():
    text = (HERE / "run.sh").read_text()
    listed = text.split('GREYCAT_SETTINGS=" ', 1)[1].split('"', 1)[0].split()
    docs = (HERE / "README.md").read_text()
    for name in listed:
        assert f"`{name}`" in docs, name


def test_every_call_names_the_local_greycat(app):
    """`greycat call` takes its address from GREYCAT_URL. Every call from run.sh gives the address itself, on the
    command line (`--url=` takes precedence over GREYCAT_URL, measured on GreyCat 8.4.666): that of the GreyCat started
    here."""
    with_token(app)
    port = free_port()
    first = start(app, "a", PATH=fake_curl(app), GC_PORT=str(port), GC_ADMIN_PASSWORD=LONG("address-admin"),
                  GC_AUTOMATE_PASSWORD=LONG("address-automate"))
    try:
        wait_or_fail(lambda: len(bodies(app)) >= 2, first, ACCOUNTS_WAIT)
        made = [line for line in launches(app) if line.startswith("call")]
        assert len(made) == 2 and all(line.startswith(f"call --url=http://127.0.0.1:{port} runtime::Identity::create ") for line in made), made
    finally:
        stop(first)


SILENT = """#!/usr/bin/env bash
# fake GreyCat that takes its port and never answers: a GreyCat frozen during start-up
echo "$@" >> "$(dirname "$0")/../launches.txt"
if [ "$1" = "serve" ]; then exec python3 -c 'import socket, sys, time
s = socket.socket(); s.bind(("0.0.0.0", int(sys.argv[1].split("=", 1)[1]))); s.listen(); time.sleep(300)' "$2"; fi
"""


@pytest.mark.parametrize("passwords", [False, True], ids=["without a password", "with a password"])
def test_a_greycat_that_never_answers_stops_the_start(app, passwords):
    """A GreyCat that does not answer within GC_START_TIMEOUT_SECONDS stops the start with a failure, giving the reason,
    without sending anything: run.sh does not carry on with a GreyCat that has never answered, and does not send the
    root token to `greycat call`."""
    (app / "bin" / "greycat").write_text(SILENT)
    with_token(app)
    extra = {"GC_ADMIN_PASSWORD": LONG("silent-admin")} if passwords else {}
    started = time.time()
    first = start(app, "a", GC_START_TIMEOUT_SECONDS="4", **extra)
    try:
        code = first.wait(timeout=60)
    finally:
        stop(first)
    errors = first.stderr.read()
    assert code == 1 and "GreyCat did not answer within 4 s (GC_START_TIMEOUT_SECONDS)" in errors, errors
    assert time.time() - started < 45
    assert not any(line.startswith("call") for line in launches(app)), launches(app)
    assert released(app / "storage" / "v0" / "instance.lock")


# --- .env file in the server folder ------------------------------------------------------------------------------------

@pytest.mark.parametrize("form", ["file", "link", "broken link"])
def test_a_dotenv_file_in_the_server_folder_stops_before_anything_starts(app, tmp_path, form):
    """GreyCat 8.4.666 reads the .env file in its current folder, the server folder (symbolic link followed).
    GREYCAT_USER=root there would have every anonymous request served as an administrator, outside the list of
    accepted GREYCAT_ settings. A .env, whatever it is, stops the start before the lock and GreyCat."""
    dotenv = app / ".env"
    if form == "file":
        dotenv.write_text("GREYCAT_USER=root\n")
    else:
        target = tmp_path / "elsewhere.env"
        if form == "link":
            target.write_text("GREYCAT_USER=root\n")
        dotenv.symlink_to(target)
    errors = refused_at_start(app)
    assert ".env: GreyCat would read GREYCAT_ settings" in errors and "Remove this file" in errors, errors
    assert "root" not in errors.replace(str(app), "")


# --- The readiness file (GET /ready) -------------------------------------------------------------------------------------

# When the accounts cannot be set up after GreyCat has started, the launcher exits with code 1, and a health check on
# `/` that has already been answered would leave the deployment "OK". GreyCat serves
# webroot/ready without an account (GET /ready), and the launcher writes it only once every account is set up. A health
# check on /ready never passes before that.

# The fake GreyCat records, when it is started, whether webroot/ exists (GreyCat 8.4.666 serves it only if it exists at
# start) and whether a readiness file is already there.
AT_SERVE = ('if [ "$1" = "serve" ]; then { [ -d webroot ] && echo folder; [ -e webroot/ready ] && echo ready; } '
            '> "$(dirname "$0")/../at_serve.txt"; fi\nif [ "$1" = "serve" ]')


def stale_ready(app):
    """A readiness file left by an earlier launch killed outright."""
    (app / "webroot").mkdir()
    (app / "webroot" / "ready").write_text("ready\n")


def test_greycat_is_ready_only_once_every_account_is_set_up(app):
    (app / "bin" / "greycat").write_text(FAKE.replace('if [ "$1" = "serve" ]', AT_SERVE, 1))
    stale_ready(app)
    with_token(app)
    accounts = {"GC_ADMIN_PASSWORD": LONG("ready-admin"), "GC_AUTOMATE_PASSWORD": LONG("ready-automate"),
                "GC_READER_PASSWORD": LONG("ready-reader"), "GC_WRITER_PASSWORD": LONG("ready-writer")}
    ready = app / "webroot" / "ready"
    first = start(app, "a", PATH=fake_curl(app), **accounts)
    try:
        wait_or_fail(lambda: (app / "at_serve.txt").exists(), first)
        # the folder is there before GreyCat starts, and the stale file is gone
        assert (app / "at_serve.txt").read_text() == "folder\n"
        until_ready(app, first)
        # every password was set before the file appeared
        assert sorted(json.loads(body)[0] for body in bodies(app)) == ["admin", "automate", "reader", "writer"]
        # it says "ready" and nothing else: nothing about the storage or the accounts
        assert ready.read_text() == "ready\n"
    finally:
        stop(first)
    assert first.returncode == 0
    assert "GreyCat is ready: accounts set up, GET /ready answers 200" in first.stdout.read()
    # not ready any more once stopped
    assert not ready.exists()


def test_a_start_that_fails_after_greycat_answers_is_never_ready(app):
    fake = FAKE.replace('if [ "$1" = "serve" ]', 'if [ "$1" = "call" ] && [ "$3" = "runtime::Identity::create" ]; then exit 3; fi\n'
                        'if [ "$1" = "serve" ]', 1)
    (app / "bin" / "greycat").write_text(fake)
    stale_ready(app)
    with_token(app)
    first = start(app, "a", PATH=fake_curl(app), GC_AUTOMATE_PASSWORD=LONG("never-ready"))
    try:
        code = first.wait(timeout=60)
    finally:
        stop(first)
    errors = first.stderr.read()
    assert code == 1 and "runtime::Identity::create failed (code 3)" in errors, errors
    assert any(line.startswith("serve") for line in launches(app))
    assert not (app / "webroot" / "ready").exists()


def test_a_launch_waiting_for_the_lock_leaves_the_readiness_file_alone(app):
    """A second launch on the same storage, from the same folder, waits for the lock and gives up: the first one stays
    ready. The file is removed only by the launch that holds the lock, and on exit only by the launch that wrote it."""
    with_token(app)
    ready = app / "webroot" / "ready"
    first = start(app, "a", PATH=fake_curl(app), GC_AUTOMATE_PASSWORD=LONG("first-ready"))
    try:
        until_ready(app, first)
        second = start(app, "b", PATH=fake_curl(app), GC_AUTOMATE_PASSWORD=LONG("second-ready"), GC_LOCK_EXPIRY_SECONDS="6", **RETRY)
        assert second.wait(timeout=30) == 1
        assert "another instance holds this storage" in second.stderr.read()
        assert ready.read_text() == "ready\n"
    finally:
        stop(first)
    assert not ready.exists()


def test_a_webroot_that_is_not_a_folder_stops_before_greycat(app):
    (app / "webroot").write_text("not a folder")
    first = start(app, "a")
    try:
        code = first.wait(timeout=30)
    finally:
        stop(first)
    errors = first.stderr.read()
    assert code == 1 and "webroot exists and is not a folder" in errors, errors
    assert not any(line.startswith("serve") for line in launches(app))


# GreyCat 8.4.666 serves webroot/ without an account and follows symbolic links: a link webroot/ready to
# ../gcdata/security/token serves the root token, and a link to a folder serves the whole folder, hidden files and
# subfolders included.
@pytest.mark.parametrize("where", ["webroot itself", "deep in webroot"])
def test_a_symbolic_link_in_webroot_stops_before_anything_starts(app, where):
    with_token(app)
    if where == "webroot itself":
        (app / "elsewhere").mkdir()
        (app / "webroot").symlink_to("elsewhere")
        said = "webroot is a symbolic link"
    else:
        (app / "webroot" / "sub").mkdir(parents=True)
        (app / "webroot" / "sub" / ".hidden").symlink_to("../../storage/v0/gcdata/security/token")
        said = "webroot/sub/.hidden is a symbolic link"
    errors = refused_at_start(app)
    assert said in errors and "without an account" in errors and "nothing is started" in errors, errors
    assert launches(app) == []
    assert lease(app / "storage" / "v0" / "instance.lock") is None
    # the link is left where it was: the operator removes it
    assert (app / "webroot").is_symlink() or (app / "webroot" / "sub" / ".hidden").is_symlink()


def test_a_symbolic_link_put_in_webroot_while_the_lock_is_awaited_stops_before_greycat(app):
    """A link put under webroot/ while the launch waits for the lock would reach GreyCat, which serves it
    without an account: links are looked for at the beginning, and again once the lock is held. The lock is held
    here by an instance that has just died: its lease expires in 6 s."""
    with_token(app)
    (app / "webroot").mkdir(exist_ok=True)
    lock = app / "storage" / "v0" / "instance.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    put_lease(lock, "dead", expiry=6)
    first = start(app, "a", GC_LOCK_EXPIRY_SECONDS="6", **RETRY)
    try:
        # the checks of the beginning are behind it once the launch has announced itself
        wait_or_fail(lambda: list(app.glob("gcdata.launcher.*")), first, 20)
        assert first.poll() is None and launches(app) == []
        (app / "webroot" / "leak").symlink_to("../storage/v0/gcdata/security/token")
        first.wait(timeout=30)
    finally:
        stop(first)
    errors = first.stderr.read()
    assert first.returncode == 1, errors
    assert "webroot/leak became a symbolic link while the lock was being acquired" in errors, errors
    assert not any(line.startswith("serve") for line in launches(app))


def test_a_readiness_file_that_is_a_folder_stops_with_a_message(app):
    (app / "webroot" / "ready").mkdir(parents=True)
    errors = refused_at_start(app)
    assert "webroot/ready exists and is not a plain file" in errors and "Remove it" in errors, errors
    assert launches(app) == []


def errors_once_stopped(process):
    """The error output of a launcher, read once it and its process group have been stopped. Read from a launcher still
    running, or while a process of its group still holds the pipe, it would only end with them: a test whose wait has
    failed would hang past its own time limit instead of failing. TERM first, KILL `STOP_GRACE` s later, then KILL
    again for whatever of the group outlived the launcher."""
    def group(signum):
        try:
            os.killpg(process.pid, signum)
        except (ProcessLookupError, PermissionError):
            pass
    group(signal.SIGTERM)
    try:
        process.wait(timeout=STOP_GRACE)
    except subprocess.TimeoutExpired:
        group(signal.SIGKILL)
        process.wait(timeout=STOP_GRACE)
    group(signal.SIGKILL)
    return process.stderr.read()


def wait_or_fail(condition, process, seconds=WAIT_MOST):
    """Waits for `condition`, at most `seconds` (no more than `WAIT_MOST`) and never past the test's deadline
    (`bounded`), and gives up as soon as the launcher `process` has ended without it being met. Fails with the
    launcher's errors, read once it has been stopped."""
    assert seconds <= WAIT_MOST, f"a wait of {seconds} s would end with the test's time limit, not with its errors"
    met = []

    def done():
        if condition():
            met.append(True)
            return True
        return process.poll() is not None
    wait_for(done, seconds)
    if met:
        return
    # the launcher has ended: it may have met the condition between the last reading and its end
    if process.poll() is not None and condition():
        return
    raise AssertionError(errors_once_stopped(process) or "nothing on the launcher's error output")


def until_ready(app, process, seconds=ACCOUNTS_WAIT):
    """Waits for the readiness file (see `wait_or_fail`)."""
    wait_or_fail((app / "webroot" / "ready").exists, process, seconds)


def ready_launch(app, instance="a"):
    """A launch that has written its readiness file; returns it with the process ID of its fake GreyCat."""
    with_token(app)
    first = start(app, instance, PATH=fake_curl(app), GC_AUTOMATE_PASSWORD=LONG("ready-" + instance))
    until_ready(app, first)
    pids = protected_pids(app)
    assert len(pids) == 1, pids
    return first, pids[0]


def test_a_readiness_file_that_cannot_be_removed_does_not_cut_the_stop_short(app):
    """`release` runs under `set -e`. A failed removal of webroot/ready does not end the stop there, which would leave
    GreyCat running and the lock held. TERM goes to the launcher alone, not to its process group, so that only the
    launcher can stop GreyCat."""
    first, server = ready_launch(app)
    try:
        ready = app / "webroot" / "ready"
        ready.unlink()
        ready.mkdir()
        (ready / "inside").write_text("keeps rm -f from removing the folder")
        os.kill(first.pid, signal.SIGTERM)
        assert first.wait(timeout=30) == 0, first.stderr.read()
        assert not alive_pid(server)
        assert wait_for(lambda: released(app / "storage" / "v0" / "instance.lock"), 5)
    finally:
        stop(first)


def test_a_launch_that_lost_the_lock_leaves_the_readiness_file_alone(app):
    """A launch that has lost the lock may stop after the launch that took the lock, from
    the same folder, has written its own readiness file. On exit, it leaves that file in place."""
    first, _ = ready_launch(app)
    try:
        lock = app / "storage" / "v0" / "instance.lock"
        assert taken_by_another(lock, "b", lambda: first.poll() is not None, 30, expiry=20)
        assert "lock lost" in first.stderr.read()
    finally:
        stop(first)
    assert (app / "webroot" / "ready").read_text() == "ready\n"


def test_greycat_stopping_on_its_own_after_it_is_ready_removes_the_readiness_file(app):
    first, server = ready_launch(app)
    try:
        os.kill(server, signal.SIGKILL)
        assert first.wait(timeout=30) != 0
    finally:
        stop(first)
    assert "GreyCat stopped with code" in first.stderr.read()
    assert not (app / "webroot" / "ready").exists()


# A fake busybox that really serves its folder (`busybox httpd -f -p 0.0.0.0:PORT -h FOLDER`), and records whether a
# readiness file was there when it started. It serves on a port of its own (bin/placeholder_port), not on GreyCat's:
# the connections of the test, closed by the server, leave that port in TIME_WAIT, and the fake GreyCat, which binds it
# without SO_REUSEADDR, could then not take it.
SERVING_BUSYBOX = """#!/usr/bin/env bash
{ [ -e webroot/ready ] && echo ready; echo placeholder; } >> "$(dirname "$0")/../at_placeholder.txt"
exec python3 -m http.server --bind 127.0.0.1 "$(cat "$(dirname "$0")/placeholder_port")" --directory "$6"
"""
# a compaction that waits for the test's go-ahead, bounded
DEFRAG_WAITS_FOR_THE_TEST = ('if [ "$1" = "defrag" ]; then for _ in $(seq 1 250); do [ -e "$(dirname "$0")/../go" ] && exit 0; '
                'sleep 0.1; done; exit 3; fi\nif [ "$1" = "serve" ]')


def status_of(port, path):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=2) as answer:
            return answer.status
    except urllib.error.HTTPError as error:
        return error.code
    except OSError:
        return None


def maintenance_launch(app, port, greycat_port, **extra):
    """A compaction start whose placeholder serves on `port` and whose GreyCat serves on `greycat_port`, with a stale
    readiness file. Returns the launch once the placeholder answers on `/`; the compaction then waits for `go`."""
    (app / "bin" / "greycat").write_text(FAKE.replace('if [ "$1" = "serve" ]', DEFRAG_WAITS_FOR_THE_TEST, 1))
    (app / "bin" / "busybox").write_text(SERVING_BUSYBOX)
    (app / "bin" / "busybox").chmod(0o755)
    stale_ready(app)
    with_token(app)
    (app / "bin" / "placeholder_port").write_text(str(port))
    path = f"{app / 'bin'}:{fake_curl(app)}"
    first = start(app, "a", PATH=path, GC_PORT=str(greycat_port), GC_MAINTENANCE="defrag",
                  GC_AUTOMATE_PASSWORD=LONG("maintenance"), **extra)
    wait_or_fail(lambda: status_of(port, "/") == 200, first, 20)
    return first


def test_a_maintenance_start_is_not_ready_until_greycat_is(app):
    """A readiness file left by an earlier launch is removed before the placeholder server starts, and that server
    answers 404 on /ready: a health check on /ready never passes during maintenance."""
    port = free_port()
    # GreyCat's port differs from the placeholder's: `free_port` never hands out one of its recent ports again
    # (`RECENT_PORTS`). Its probe cannot see the placeholder's port, which is not bound yet, and would draw it again
    # one time in 798. GreyCat could then find it in TIME_WAIT (see SERVING_BUSYBOX) and never listen: the start would
    # stop without a readiness file (see the next test), and the test would wait past its time limit.
    greycat_port = free_port()
    # a GreyCat that never answers stops the start after 10 s, so that this test fails on the launcher's message
    first = maintenance_launch(app, port, greycat_port, GC_START_TIMEOUT_SECONDS="10")
    try:
        assert (app / "at_placeholder.txt").read_text() == "placeholder\n"
        assert status_of(port, "/ready") == 404
        (app / "go").write_text("")
        until_ready(app, first)
    finally:
        stop(first)


def test_a_greycat_that_cannot_take_its_port_after_maintenance_is_never_ready_and_the_wait_ends_with_the_launcher(app):
    """GreyCat's port is taken once the compaction has finished (a socket bound without listening, as a port in
    TIME_WAIT would be), and the fake GreyCat never listens. The launcher stops at GC_START_TIMEOUT_SECONDS without a
    readiness file, and the wait for it ends with the launcher, with its errors, well within the test's time limit."""
    port = free_port()
    # a port of its own: `free_port` never hands out one of its recent ports again (`RECENT_PORTS`)
    greycat_port = free_port()
    with socket.socket() as taken:
        taken.bind(("0.0.0.0", greycat_port))
        first = maintenance_launch(app, port, greycat_port, GC_START_TIMEOUT_SECONDS="3")
        try:
            began = time.monotonic()
            (app / "go").write_text("")
            with pytest.raises(AssertionError) as failure:
                until_ready(app, first)
            # the launcher gives up after 3 s: well before the end of the wait itself (`ACCOUNTS_WAIT`)
            assert time.monotonic() - began < 15, failure.value
            assert "GreyCat did not answer within 3 s" in str(failure.value), failure.value
            assert first.returncode == 1
            assert not (app / "webroot" / "ready").exists()
        finally:
            stop(first)


def stand_in(script):
    """A stand-in for a launcher: `bash -c SCRIPT` in a process group of its own, its error output in a pipe. It
    blocks by reading its standard input, a pipe the test never writes to (`read -r _`), and never on a pause."""
    return subprocess.Popen(["bash", "-c", script], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE, text=True, start_new_session=True)


def test_a_wait_met_once_is_met_even_if_the_condition_no_longer_holds():
    """The condition is read once per round: a condition met, then no longer, does not fail the wait, and the
    launcher, still running, is left alone."""
    launcher = stand_in("read -r _")
    readings = iter([False, True])
    try:
        wait_or_fail(lambda: next(readings, False), launcher, 5)
        assert launcher.poll() is None
    finally:
        stop(launcher)
        launcher.stdin.close()


# The time a stand-in takes to start, be killed and close its error pipe, on top of the waits a test asks for: a
# fraction of a second at rest. Two seconds leave room under load, and still tell an orderly read from one left blocked.
STAND_IN_MARGIN = 2


def failure_within(seconds, call):
    """The AssertionError that `call` raises, read in a thread of its own: the test fails after `seconds` if the call
    has not ended by then (a read of the error pipe left blocked), rather than at pytest's time limit."""
    outcome = []

    def run():
        try:
            call()
            outcome.append(None)
        except AssertionError as error:
            outcome.append(error)
    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(seconds)
    assert outcome, f"still waiting after {seconds} s: the read of the error pipe is blocked"
    assert outcome[0] is not None, "the wait did not fail"
    return outcome[0]


def test_the_errors_of_a_launcher_that_ignores_term_are_read_within_the_stop_grace(monkeypatch):
    """A launcher that ignores TERM, and a child of its group that holds the error pipe: both are killed after
    `STOP_GRACE` s, and the errors are read, rather than the read waiting for them."""
    monkeypatch.setattr(sys.modules[__name__], "STOP_GRACE", 0.5)
    launcher = stand_in("trap '' TERM; echo 'the start failed' >&2; read -r _ <&0 & read -r _")
    try:
        # half a second for the stand-in to write its error, then the stop grace
        failure = failure_within(0.5 + STOP_GRACE + STAND_IN_MARGIN, lambda: wait_or_fail(lambda: False, launcher, 0.5))
        assert "the start failed" in str(failure)
        assert launcher.poll() is not None
    finally:
        launcher.stdin.close()


def test_the_errors_are_read_when_a_child_of_an_ended_launcher_ignores_term_and_holds_the_pipe():
    """The launcher has ended, but a child of its group ignores TERM and keeps the error pipe open: the last KILL of
    the group ends it, and the errors are read at once."""
    launcher = stand_in("echo 'the start failed' >&2; (trap '' TERM; read -r _) <&0 & exit 1")
    try:
        failure = failure_within(STAND_IN_MARGIN, lambda: wait_or_fail(lambda: False, launcher, 5))
        assert "the start failed" in str(failure)
    finally:
        launcher.stdin.close()


def test_a_wait_longer_than_the_most_is_refused_before_it_starts():
    with pytest.raises(AssertionError, match="would end with the test's time limit"):
        wait_or_fail(lambda: True, None, WAIT_MOST + 1)
