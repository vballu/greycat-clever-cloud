"""Settings shared by the launcher tests.

A suite started in the background by a non-interactive shell (`pytest … &`, or the verification script scripts/verify.sh
itself started that way) inherits INT and QUIT as ignored, and so does everything it starts: bash cannot trap a signal
that was ignored on entry. A test's `run.sh` would then see neither INT nor QUIT, and the tests that send them would
fail with no fault in the code.
INT and QUIT get their ordinary handling back here, and the processes started by the tests inherit it. pytest-xdist
changes nothing: its processes receive the handlers of the process that starts them.
The tools suite does the same for INT (extensions/sparql/tools/conftest.py).

Each test also has one deadline, its pytest time limit, counted from its setup. It is read as pytest-timeout reads
it: the test's own timeout mark, else `--timeout`, else the PYTEST_TIMEOUT variable, else the `timeout` setting of
the configuration file. Every wait of a test ends before it, whatever its own bound and however many waits come one
after the other:
- a wait for a condition (`wait_for`, `wait_or_fail`, `taken_by_another`, and the loops that read `bounded`) ends
  `MARGIN` seconds before the deadline, which leaves the time to stop the launcher and read its errors;
- a wait for a process with a timeout (`Popen.wait`, `Popen.communicate`, and `subprocess.run` through them) ends
  `PROCESS_MARGIN` seconds before it, and raises `TimeoutExpired`, with a note that gives the bound the test wrote;
  only a wait that starts past that point (the stop in a `finally`, after a wait that ran out) gets `PROCESS_FLOOR`.
A wait that runs out thus fails with its own errors, never with pytest's limit and the stack of wherever it stood.
A wait shorter than what is left keeps its own bound, and a wait without a timeout stays without one.
"""
import collections
import hashlib
import os
import re
import shlex
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

if signal.getsignal(signal.SIGINT) is signal.SIG_IGN:
    signal.signal(signal.SIGINT, signal.default_int_handler)
if signal.getsignal(signal.SIGQUIT) is signal.SIG_IGN:
    signal.signal(signal.SIGQUIT, signal.SIG_DFL)

# The time a stopped launcher gets to finish, after TERM to its group and again after KILL (test_run.py).
STOP_GRACE = 3
# Twice `STOP_GRACE` (TERM to the launcher's group, then KILL), and two seconds to read its errors.
MARGIN = 2 * STOP_GRACE + 2
# A wait for a process ends early enough for the stop in a `finally` that follows it: `PROCESS_FLOOR`, and a second
# to spare. That is room for one stop: a `finally` that stops two slow launchers can still reach pytest's limit.
PROCESS_MARGIN = STOP_GRACE + 1
# A wait for a process that starts less than `PROCESS_MARGIN` seconds before the deadline, or past it, gets this (or
# its own bound, if shorter): after a wait that ran out, the stop in a `finally` still has the time to collect the
# launcher.
PROCESS_FLOOR = STOP_GRACE
deadline = None

# The launcher folder, deploy/launcher, whose scripts the tests copy or run.
LAUNCHER = Path(__file__).resolve().parents[1]

# The program of these tests: the declarations of the SPARQL server (extensions/sparql/server), a program that uses
# every declaration, given as deploy/linux and deploy/cke give them (PROGRAM_*), then read by the adapter
# deploy/launcher/project.sh, which hands them to the launcher. A test that needs other declarations appends them to
# its scripts/project.sh, or writes its own.
TEST_PROGRAM = """PROGRAM_PREFIXES="TRIPLESTORE_"
PROGRAM_CEILINGS="TRIPLESTORE_QUERY_TIMEOUT_SECONDS TRIPLESTORE_SOLUTIONS_MAX TRIPLESTORE_VALUE_MAX_KIB TRIPLESTORE_QUERY_MEMORY_MAX_MIB TRIPLESTORE_READ_WEIGHT_PERCENT TRIPLESTORE_QUERY_TEXT_MAX_KIB TRIPLESTORE_RESPONSE_MAX_MIB TRIPLESTORE_WORD_SEARCH_SUBJECTS_MAX TRIPLESTORE_WORDS_PER_LITERAL_MAX TRIPLESTORE_WORD_INDEX_TURN_MILLISECONDS TRIPLESTORE_PAGE_MAX TRIPLESTORE_IRI_MAX_BYTES TRIPLESTORE_GRAPHS_MAX TRIPLESTORE_GRAPH_CREATIONS_PER_MINUTE"
PROGRAM_RANGES="TRIPLESTORE_IRI_MAX_BYTES:256:16384 TRIPLESTORE_GRAPHS_MAX:1:1000000 TRIPLESTORE_GRAPH_CREATIONS_PER_MINUTE:1:1000000"
PROGRAM_START_CHECK="load_api::missing_registrations"
PROGRAM_ACCOUNTS="automate:GC_AUTOMATE_PASSWORD reader:GC_READER_PASSWORD writer:GC_WRITER_PASSWORD"
PROGRAM_ADMIN_ROLE="viewer"
PROGRAM_WARM_UP_FUNCTION="sparql_api::query"
PROGRAM_WARM_UP_ARGUMENTS="true,null,null"
PROGRAM_WARM_UP_ACCOUNT="reader"
PROGRAM_WARM_UP_PASSWORD="GC_READER_PASSWORD"
PROGRAM_WARM_UP_FILE="scripts/warmup.txt"
PROGRAM_BUILD_HOOK="scripts/generate_tests.sh"
"""


def project_text():
    """The scripts/project.sh of the test program: its declarations, then the adapter of the launcher."""
    return TEST_PROGRAM + (LAUNCHER / "project.sh").read_text()


def install_project(path):
    """Writes the scripts/project.sh of the test program at `path`."""
    Path(path).write_text(project_text())


def time_limit(item):
    """The pytest time limit of a test, in seconds, or None without one."""
    marker = item.get_closest_marker("timeout")
    if marker is not None:
        value = marker.args[0] if marker.args else marker.kwargs.get("timeout")
    else:
        value = item.config.getoption("timeout", None)
        if value is None:
            value = os.environ.get("PYTEST_TIMEOUT")
        if value is None:
            try:
                value = item.config.getini("timeout")
            except ValueError:
                value = None
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item):
    global deadline
    limit = time_limit(item)
    deadline = None if limit is None else time.monotonic() + limit


# The storage lock as the tests see it. The tests write, read and wait on the lock through these helpers, not through
# the entries of the lock folder: the format of the lock then lives here, and in the bench of the lease
# (test_lock_lease.py), whose fake commands look at the entries themselves.
# The lease is the last entry of the folder `instance.lock/`: a symbolic link `<n>` whose target is
# `v1;<held|free>;<expiry>;<mark>;<name>`, dated by the volume at its creation (see lock.sh). Exactly that, nothing
# looser: `<n>` a decimal number with no leading zero; the expiry a whole number of seconds from 1 to 86,400 (lock.sh
# refuses any other); the mark 32 lowercase hexadecimal digits; the name 1 to 200 characters without a line break
# (lock.sh replaces them and cuts the name). Besides the entries, lock.sh only ever leaves clock probes in the folder
# (`clock.` and 8 characters, from mktemp). Anything else fails the test that reads it: a reader that let it through
# would weaken every assertion made on the lease.
Lease = collections.namedtuple("Lease", "name time expiry mark released")
ENTRY = re.compile(r"[1-9][0-9]{0,11}")
PROBE = re.compile(r"clock\.[A-Za-z0-9]{8}")
TARGET = re.compile(r"v1;(held|free);([1-9][0-9]{0,4});([0-9a-f]{32});([^\n\r]{1,200})")


def mark_of(name):
    """The launch mark given here to an instance `name` that the test writes by hand: 32 hexadecimal digits, the same
    for the same name."""
    return hashlib.md5(name.encode()).hexdigest()


def entries(marker):
    """The numbers of the entries of the storage lock `marker`, in increasing order ([] without a folder). A name that
    is neither an entry nor a clock probe (a padded number, a stray file) fails the test."""
    try:
        names = os.listdir(marker)
    except (FileNotFoundError, NotADirectoryError):
        return []
    strays = [name for name in names if not ENTRY.fullmatch(name) and not PROBE.fullmatch(name)]
    assert not strays, f"{marker}: names that lock.sh never writes: {sorted(strays)}"
    return sorted(int(name) for name in names if ENTRY.fullmatch(name))


def lease(marker):
    """The lease held in the storage lock `marker`: its last entry, as lock.sh wrote it, or None when there is none.
    `time` is the entry's date (the last heartbeat), in whole seconds. Strict: a last entry that is not a symbolic link
    of the format above fails the test, as does any name `entries` refuses."""
    numbers = entries(marker)
    if not numbers:
        return None
    entry = marker / str(numbers[-1])
    assert entry.is_symlink(), f"{entry}: not a symbolic link, as every entry of lock.sh is"
    target = os.readlink(entry)
    found = TARGET.fullmatch(target)
    assert found and int(found.group(2)) <= 86400, f"{entry}: not an entry of lock.sh: {target!r}"
    state, expiry, mark, name = found.groups()
    return Lease(name, int(os.lstat(entry).st_mtime), int(expiry), mark, state == "free")


def holder(marker):
    """The name of the instance that holds the storage lock `marker`, or None when there is no lease."""
    found = lease(marker)
    return None if found is None else found.name


def lease_age(marker):
    """Seconds since the last heartbeat of the lease in the storage lock `marker`, or None without a lease."""
    found = lease(marker)
    return None if found is None else int(time.time()) - found.time


def put_lease(marker, name, at=None, expiry=90, mark=None, released=False):
    """Writes a lease into the storage lock `marker`, as another instance (or a dead one) would: the entry after the
    last one, of instance `name`, dated `at` (seconds, now by default), with its expiry and its mark (`mark_of(name)`
    by default), released or not. A number taken meanwhile by a heartbeat is passed over."""
    marker.mkdir(parents=True, exist_ok=True)
    target = f"v1;{'free' if released else 'held'};{expiry};{mark or mark_of(name)};{name}"
    while True:
        entry = marker / str((entries(marker) or [0])[-1] + 1)
        try:
            os.symlink(target, entry)
            break
        except FileExistsError:
            continue
    if at is not None:
        os.utime(entry, (at, at), follow_symlinks=False)


def remove_lease(marker):
    """Removes the storage lock `marker` by hand, as an operator would: nothing holds it any more."""
    shutil.rmtree(marker, ignore_errors=True)


def lease_command(to, name, expiry=90, mark=None):
    """Shell code that writes a lease of `name` into the storage lock `to` (a shell word, such as '"$LOCK"'), dated
    when it runs: for fake programs that take the lock at a chosen moment. A number taken meanwhile is passed over."""
    target = shlex.quote(f"v1;held;{expiry};{mark or mark_of(name)};{name}")
    last = f"$(ls -A {to} 2>/dev/null | grep -E '^[1-9][0-9]*$' | sort -n | tail -n 1 || true)"
    return (f'mkdir -p {to}; for _ in 1 2 3 4 5 6 7 8 9 10; do n="{last}"; '
            f'ln -sn {target} {to}/$(( ${{n:-0}} + 1 )) 2>/dev/null && break; done')


def holder_command(of):
    """Shell code that prints the name of the instance that holds the storage lock `of` (a shell word)."""
    last = f"$(ls -A {of} 2>/dev/null | grep -E '^[1-9][0-9]*$' | sort -n | tail -n 1)"
    return f'readlink {of}/"{last}" 2>/dev/null | cut -d ";" -f 5-'


def released(marker):
    """The storage lock is free: there is no lease (never written), or its holder released it when it stopped
    (`lock.sh release`). A release never removes anything."""
    found = lease(marker)
    return found is None or found.released


def shown(marker):
    """The lease, for display only: "absent" when there is none."""
    found = lease(marker)
    return "absent" if found is None else found


def heartbeat_seen(marker, times=1, seconds=10):
    """Waits for `times` heartbeats on the storage lock `marker`, counted from now: each one creates a new entry.
    Returns false at the deadline."""
    for _ in range(times):
        before = entries(marker)[-1:]
        end = time.time() + bounded(seconds)
        while entries(marker)[-1:] in ([], before):
            if time.time() >= end:
                return False
            time.sleep(0.1)
    return True


def taken_by_another(marker, name, done, seconds, expiry=90, mark=None):
    """Another instance, `name`, takes the storage lock `marker` (with its expiry and mark), until `done()` is true or
    `seconds` have passed; returns `done()`. A real acquisition waits for a stale lease: the test puts its entry after
    a fresh one, which the holder's next heartbeat meets."""
    put_lease(marker, name, expiry=expiry, mark=mark)
    end = time.time() + bounded(seconds)
    while time.time() < end:
        if done():
            return True
        time.sleep(0.05)
    return done()


def protected(folder):
    """The process IDs recorded as writing in the protected processes files of the server folder `folder`
    (gcdata.protected.<mark>, on the machine's own disk): the first field of each line, the second being the process's
    start time."""
    pids = []
    for path in Path(folder).glob("gcdata.protected.*"):
        if path.name.endswith((".stop", ".new", ".said")):
            continue
        try:
            lines = path.read_text().splitlines()
        except FileNotFoundError:
            continue
        pids += [int(line.split()[0]) for line in lines if line.split() and line.split()[0].isdigit()]
    return pids


def bash_major():
    """The major version of the `bash` the tests run: 3 for /bin/bash on macOS, which lacks `$BASHPID`."""
    return int(subprocess.run(["bash", "-c", "echo ${BASH_VERSINFO[0]}"], capture_output=True, text=True).stdout)


def bounded(seconds, margin=MARGIN):
    """`seconds`, or less: what is left before the test's deadline, minus `margin` (never below zero)."""
    if deadline is None:
        return seconds
    return max(0.0, min(seconds, deadline - time.monotonic() - margin))


@pytest.fixture(autouse=True)
def waits_end_before_the_time_limit(monkeypatch):
    wait, communicate = subprocess.Popen.wait, subprocess.Popen.communicate

    def process_bound(timeout):
        if timeout is None:
            return None
        left = bounded(timeout, PROCESS_MARGIN)
        return left if left > 0 else min(timeout, PROCESS_FLOOR)

    def within_the_deadline(call, process, timeout, **arguments):
        bound = process_bound(timeout)
        try:
            return call(process, timeout=bound, **arguments)
        except subprocess.TimeoutExpired as error:
            if bound != timeout:
                error.add_note(f"The test wrote a bound of {timeout} s: it was shortened to {bound:.2f} s, to end"
                               " before the test's deadline (conftest.py).")
            raise

    def bounded_wait(self, timeout=None):
        return within_the_deadline(wait, self, timeout)

    def bounded_communicate(self, input=None, timeout=None):
        return within_the_deadline(communicate, self, timeout, input=input)
    monkeypatch.setattr(subprocess.Popen, "wait", bounded_wait)
    monkeypatch.setattr(subprocess.Popen, "communicate", bounded_communicate)
    yield
