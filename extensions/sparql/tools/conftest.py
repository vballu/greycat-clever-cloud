"""End-of-suite check: no test GreyCat server started by the suite may outlive it.

A module that stops its server with a signal and removes the `gcdata` link without checking that the server has gone
would leave the `run.sh` launcher, GreyCat and the monitoring alive, orphaned, and nothing would report them once the
link is gone.
At the end of the session, the suite fails if a process group started by `running_greycat` is still alive, or if a
`run.sh` of this server folder, absent at the start of the session, is still running."""
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

# The loader's waits are short during the tests, and set before the tools are imported. In production, the loader waits
# half an hour for GreyCat to come back, retries a read for fifteen minutes and holds a five-minute lease. With these
# waits, a fallen test server (disk full, port taken) would make every following test wait that long instead of
# failing. A test that wants another duration passes it to the loader itself.
os.environ.setdefault("RECOVERY_WAIT_SECONDS", "10")
os.environ.setdefault("RETRY_PATIENCE_SECONDS", "10")
os.environ.setdefault("HOLD_LEASE_SECONDS", "20")
# the lease floor is four times the heartbeat delay: a short delay goes with a short lease
os.environ.setdefault("HEARTBEAT_TIMEOUT_SECONDS", "5")
# the Cellar bucket has no default value (it is specific to the installation): the tests set a fake one
os.environ.setdefault("CELLAR_BUCKET", "test-bucket")

# A suite started in the background by a shell (`pytest … &`) inherits an ignored INT, and so does everything it
# starts: without the line below, the tests that send INT to a loader or to the start script would fail although the
# code is right. INT gets its ordinary handler back here, which the processes started by the tests inherit.
if signal.getsignal(signal.SIGINT) is signal.SIG_IGN:
    signal.signal(signal.SIGINT, signal.default_int_handler)

SERVER = Path(__file__).resolve().parent.parent / "server"


def launchers():
    """The process numbers of the running `run.sh` launchers of this server folder."""
    wanted = str(SERVER / "scripts" / "run.sh")
    listing = subprocess.run(["ps", "-axww", "-o", "pid=,command="], capture_output=True, text=True).stdout
    found = set()
    for line in listing.splitlines():
        pid, _, command = line.strip().partition(" ")
        if wanted in command and pid.isdigit():
            found.add(int(pid))
    return found


def group_lives(pgid):
    """True if a process of the group still exists."""
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


@pytest.fixture(scope="session", autouse=True)
def no_server_left_behind():
    before = launchers()
    yield
    started = getattr(sys.modules.get("test_integration_loading"), "STARTED", [])
    left = [f"group {pgid} (storage {store})" for pgid, store in started if group_lives(pgid)]
    left += [f"run.sh {pid}" for pid in sorted(launchers() - before)]
    assert not left, "test GreyCat servers started by the suite are still alive: " + " ; ".join(left)
    # a server that had to be killed did not receive or did not follow the stop order: the suite fails too
    stops = getattr(sys.modules.get("test_integration_loading"), "STOPS", [])
    killed = [f"group {pgid} ({seconds} s)" for pgid, seconds, was_killed in stops if was_killed]
    assert not killed, "test GreyCat servers did not follow the stop order and were killed: " + " ; ".join(killed)


@pytest.fixture
def quick(monkeypatch):
    """The reads retried by `common.patient` are retried without waiting, four times at most: the test does not
    sleep. For the tests of the `verify.py` probes, which are retried: faced with a failure that does not clear, each
    of them would otherwise wait for the suite's patience, in real time."""
    import common
    real = common.patient
    monkeypatch.setattr(common, "patient", lambda read, patience=4, **_: real(read, patience, sleep=lambda _: None,
                                                                              clock=iter(range(10**6)).__next__))


DIED = {}
# The machine sleeps seen during the suite: (seconds, current test). The wall clock moves on during a sleep, the
# monotonic clock does not: their difference is the length of the sleep. After a sleep longer than the lock's expiry,
# the lock holder of a test server reads that it has sent no heartbeat for too long, and stops GreyCat: that is what
# the lock must do with a frozen instance, and the tests that follow fail one after another. The suite reports it.
SLEEPS = []
CLOCKS = [time.time(), time.monotonic()]


def slept(wall, steady, last):
    """Seconds the machine has slept since the reading `last` (wall clock, monotonic clock)."""
    return max(0.0, (wall - last[0]) - (steady - last[1]))


def note_sleep(during, floor=3.0):
    wall, steady = time.time(), time.monotonic()
    seconds = slept(wall, steady, CLOCKS)
    CLOCKS[:] = [wall, steady]
    if seconds >= floor:
        SLEEPS.append((round(seconds), during))


def sleeps_said():
    if not SLEEPS:
        return ""
    return ("The machine slept during the suite: " + " ; ".join(f"{seconds} s during {during}" for seconds, during in SLEEPS)
            + ". A test server frozen for longer than the lifetime of its lock stops by itself when it wakes up: "
              "this is intended. Run the suite again with the machine awake (lid open, on mains power).")


@pytest.fixture(scope="session", autouse=True)
def machine_kept_awake():
    """Keeps the machine from going to standby for the length of the suite, where `caffeinate` exists (macOS). It
    does not prevent a closed lid: that case is reported by `note_sleep`."""
    keeper = None
    if shutil.which("caffeinate"):
        keeper = subprocess.Popen(["caffeinate", "-i", "-s", "-w", str(os.getpid())], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    yield
    if keeper is not None:
        keeper.terminate()
        keeper.wait(timeout=10)


def dead_servers(during):
    """The test servers recorded as running whose launcher has died. `during`: the current test, recorded the first
    time a server is seen dead. Returns the text to report, empty if they are all alive."""
    loading = sys.modules.get("test_integration_loading")
    said = []
    for pgid, (server, log, name) in list(getattr(loading, "LIVE", {}).items()):
        code = server.poll()
        if code is None:
            continue
        DIED.setdefault(pgid, during)
        said.append(f"the test GreyCat server of group {pgid} ({name}) died without a test stopping it: launcher exited "
                    f"with code {code}, seen dead during or just after test {DIED[pgid]}. End of its log ({log}):\n"
                    f"{loading.log_tail(log)}")
    if said and sleeps_said():
        said.append(sleeps_said())
    return "\n\n".join(said)


@pytest.fixture(autouse=True)
def shared_servers_alive(request):
    """Before and after each test: a dead test server is reported in plain words. The test during which it dies is
    put in error, and the following ones fail on that message, not on "Connection refused"."""
    note_sleep(f"the wait before {request.node.nodeid}")
    before = dead_servers(f"before {request.node.nodeid}")
    if before:
        pytest.fail(before, pytrace=False)
    yield
    note_sleep(request.node.nodeid)
    after = dead_servers(request.node.nodeid)
    if after:
        pytest.fail(after, pytrace=False)


def pytest_make_parametrize_id(config, val, argname):
    """A parameter written `bulk_api::bulk_stamp` gets the id `bulk_api.bulk_stamp`. pytest-xdist (--dist loadscope,
    scripts/verify.sh) cuts a test id at its last `::` to find its scope: with `::` inside its parameters, a test would
    leave its module and run apart from the GreyCat it shares (test_spread_classes.py)."""
    if isinstance(val, str) and "::" in val:
        return val.replace("::", ".")
    return None


# Under pytest -n (pytest-xdist), each process starts and stops its own servers: it hands back its records at the end,
# and the summary merges them. Without this, the summary of the main process would say "0 started".
FROM_WORKERS = {"stops": [], "slow": [], "sleeps": []}


def pytest_sessionfinish(session):
    out = getattr(session.config, "workeroutput", None)
    if out is not None:
        loading = sys.modules.get("test_integration_loading")
        out["servers"] = {"stops": [list(stop) for stop in getattr(loading, "STOPS", [])],
                          "slow": [[pgid, list(left)] for pgid, left in getattr(loading, "SLOW", [])],
                          "sleeps": [list(sleep) for sleep in SLEEPS]}


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node, error):
    for key, rows in getattr(node, "workeroutput", {}).get("servers", {}).items():
        FROM_WORKERS[key].extend(tuple(row) for row in rows)


def pytest_terminal_summary(terminalreporter):
    """Reports, at the end, the test servers that were slow to stop or had to be killed."""
    stops = getattr(sys.modules.get("test_integration_loading"), "STOPS", []) + FROM_WORKERS["stops"]
    slow = [f"group {pgid}: {seconds} s" + (", killed (KILL)" if killed else "") for pgid, seconds, killed in stops if killed or seconds > 20]
    SLEEPS.extend(FROM_WORKERS["sleeps"])
    if sleeps_said():
        terminalreporter.write_line(sleeps_said())
    for pgid, left in getattr(sys.modules.get("test_integration_loading"), "SLOW", []) + FROM_WORKERS["slow"]:
        terminalreporter.write_line(f"test server {pgid}, still there {60} s after the stop order: " + " | ".join(left))
    terminalreporter.write_line(f"test GreyCat servers: {len(stops)} started and stopped"
                                + ("; slow or killed: " + " ; ".join(slow) if slow else ", all in less than 20 s"))
