"""End-to-end tests of the bulk load: the real loader, against a real GreyCat started locally.

They cover, without touching the service, the faults a bulk load must survive:
- a loader cut in the middle of a pass, then started again;
- two loaders writing to the same graph at the same time (each incoming link must be written once, not twice);
- a new graph that must not be taken for a finished load;
- a loader started again on a graph already finished.

They need the GreyCat program installed in ../server/bin. The test GreyCat listens on a free port chosen by the
system (GC_PORT), never on 8080.
No real data: a set of a few triples.

This module is also the shared harness of the integration tests: it starts, watches and stops the test servers
(`running_greycat`, `launch`, `end_server`, `start_bridge`), and conftest.py reads its records (STARTED, STOPS, SLOW,
LIVE).
"""
import contextlib
import gzip
import io
import os
import shutil
import signal
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

import bulk_load
import common
import bulk_sort

SERVER = Path(__file__).resolve().parent.parent / "server"
NT = b"""<e:Nantes> <e:label> "Nantes"@fr .
<e:Nantes> <e:label> "Naoned"@br .
<e:Nantes> <e:country> <e:France> .
<e:Nantes> <e:type> <e:City> .
<e:Paris> <e:label> "Paris"@fr .
<e:Paris> <e:country> <e:France> .
<e:Paris> <e:type> <e:City> .
<e:Lyon> <e:label> "Lyon"@fr .
<e:Lyon> <e:country> <e:France> .
<e:Lyon> <e:type> <e:City> .
<e:France> <e:capital> <e:Paris> .
<e:France> <e:type> <e:Country> .
<e:France> <e:label> "France"@fr .
"""


def port_is_free(port):
    with socket.socket() as probe:
        return probe.connect_ex(("127.0.0.1", port)) != 0


def free_port():
    """A free port chosen by the system: never 8080, where a real GreyCat may run on the machine.
    It is released on return: another process on the machine may take it before the server it is given to.
    Only the start of a GreyCat uses it, and then checks that the port is really its own (`launch_owned`). The bridge
    picks its port itself (`start_bridge`)."""
    while True:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        if port != 8080:
            return port


def listeners(port):
    """The process numbers listening on this TCP port, on every address of the machine."""
    done = subprocess.run(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"], capture_output=True, text=True)
    return {int(pid) for pid in done.stdout.split()}


def group_of(pid):
    try:
        return os.getpgid(pid)
    except ProcessLookupError:
        return None


def placeholder(pid):
    """True for run.sh's maintenance placeholder, `busybox httpd` (`placeholder_up`), read from its command line; also
    true for a process that is ending or has ended: gone, a zombie not yet collected by its parent, or exiting, its
    command line already released (`ps` then shows its name in brackets). That is the placeholder stopping, as likely
    as not, and never GreyCat serving."""
    # two -o options: BSD ps (macOS) reads `stat=,command=` as one column whose header is ",command="
    read = subprocess.run(["ps", "-o", "stat=", "-o", "command=", "-p", str(pid)], capture_output=True, text=True).stdout.split()
    return (len(read) < 2 or read[0][0] in "ZX" or read[1].startswith("[")
            or [Path(word).name for word in read[1:3]] == ["busybox", "httpd"])


def owned_port(server, port, wait=90):
    """Waits for a server to answer on `port`, and says whether it is ours: every process listening on that port
    belongs to the group of the launcher `server`, and none of them is the launcher's maintenance placeholder. False as
    soon as a listener of another group is seen, or if the launcher stops first (GreyCat exits when the port is taken
    everywhere).

    GreyCat does not say which port it listens on, and `run.sh` does not accept port 0: the port is drawn, released,
    then handed over. Another process could take it meanwhile on 127.0.0.1: GreyCat, which listens on every IPv6
    address, would still start, and the tests would talk to the other process's server (same test password
    everywhere: they could write to someone else's GreyCat). Once GreyCat holds the port, the system gives it to
    nobody else (`bind` on port 0) until it stops.

    A start with GC_MAINTENANCE=defrag first serves the port with the maintenance placeholder (`busybox httpd`, where
    busybox exists), then stops it before GreyCat opens the port. The placeholder is not taken for GreyCat: the check
    goes on reading until GreyCat itself listens, and refuses a listener of another group met in between. Listeners
    are also read again when one has ended before its group is read, or when none is seen once: read just as the
    placeholder stops, the check would otherwise answer "not ours" while GreyCat, of the right group, listens by the
    time the failure is written. A connection that succeeds twice in a row with no listener seen is refused: a listener
    the check cannot see (another user's process, which lsof does not show to a non-root user on macOS) is not taken
    for ours. The placeholder's hand-over leaves a refused connection or GreyCat itself between two readings."""
    deadline, unseen = time.time() + wait, 0
    while True:
        with socket.socket() as probe:
            probe.settimeout(1)
            answered = probe.connect_ex(("127.0.0.1", port)) == 0
        if answered:
            found = listeners(port)
            unseen = 0 if found else unseen + 1
            if unseen >= 2:
                return False
            # None: a listener that ended before its group was read
            groups = {group_of(pid) for pid in found}
            if groups - {server.pid, None}:
                return False
            if groups == {server.pid} and not any(placeholder(pid) for pid in found):
                return True
        else:
            unseen = 0
        if server.poll() is not None:
            return False
        if time.time() > deadline:
            raise TimeoutError(f"GreyCat of the group of launcher {server.pid} does not listen on port {port} after {wait} s")
        time.sleep(0.3)


def launch_owned(start, stop, port=None, attempts=3):
    """Starts a test GreyCat through `start(port)` (which returns its launcher, recorded in LIVE), and returns
    (launcher, port) once the port is checked to be its own (`owned_port`). Otherwise it is stopped through
    `stop(launcher)`, and another port is tried. `port`: a fixed port (a restart on the same port), tried only once.
    Fails plainly when the attempts run out. A start that `run.sh` refused (its settings, its storage folder) fails at
    once, with the launcher's refusal first: another port would be refused the same way."""
    tail = ""
    for _ in range(1 if port else attempts):
        tried = port or free_port()
        server = start(tried)
        try:
            owned = owned_port(server, tried)
        except BaseException:
            stop(server)
            raise
        if owned:
            return server, tried
        log = LIVE.get(server.pid, (None, None, None))[1]
        tail = f"port {tried}: listeners {sorted(listeners(tried))}, launcher group {server.pid}\n" + (log_tail(log) if log else "")
        stop(server)
        refused = launcher_refusal(log) if log else []
        if refused:
            pytest.fail("run.sh refused to start the test GreyCat:\n" + "\n".join(refused) + f"\nLog:\n{tail}")
    pytest.fail(f"the test GreyCat did not get its own port: another process took it, or GreyCat did not start. Last attempt:\n{tail}")


# The end of every refusal of run.sh before anything is started (`stop_on`).
RUN_SH_REFUSAL = ": start-up stopped, nothing is started"


def launcher_refusal(log):
    """The lines of a test server's log in which run.sh refused its last start (`RUN_SH_REFUSAL`), if any: the log
    holds every start of that server, each after a `--- start` line (`launch`). Only the refusals of `stop_on` end
    this way: a refusal that run.sh writes otherwise (a compaction or a restore refused) keeps the general message."""
    try:
        lines = Path(log).read_text(errors="replace").splitlines()
    except OSError:
        return []
    starts = [i for i, line in enumerate(lines) if line.startswith("--- start ")]
    return [line for line in lines[starts[-1] if starts else 0:] if line.endswith(RUN_SH_REFUSAL)]


# The first line the bridge writes to its standard output (a bridge string, matched as is).
BRIDGE_LISTENING = "SPARQL bridge listening on "


def start_bridge(command, env, port=0, journal=None, wait=30, refusal=False):
    """Starts the bridge and returns (process, port) once it answers 200 on `/`, or after `wait` seconds (the test
    says itself what is wrong). `refusal`: an error answer is enough too. `port`: 0 (the default), the system
    chooses; otherwise this fixed port, which another process may have taken: (process, None) if the bridge could
    not open it.

    The port is read from the "listening" line of its standard output (`BRIDGE_LISTENING`), which gives the address
    obtained. The rest of its output goes to `journal` (a file opened for binary append), or nowhere: it is read to
    the end, so that the bridge never waits on a full pipe. Its standard error, where it writes its warnings (a
    failed call to GreyCat), also goes to `journal`."""
    server = subprocess.Popen(command, env={**env, "PORT": str(port)}, stdout=subprocess.PIPE, stderr=journal or subprocess.DEVNULL)
    first = server.stdout.readline().decode(errors="replace")
    sink = journal or open(os.devnull, "wb")
    # kept on the process, so that `stop_bridge` waits for the copy to finish before the journal is closed
    server.copier = threading.Thread(target=shutil.copyfileobj, args=(server.stdout, sink), daemon=True)
    server.copier.start()
    obtained = first.removeprefix(BRIDGE_LISTENING).split(",")[0].rpartition(":")[2] if first.startswith(BRIDGE_LISTENING) else ""
    if not obtained.isdigit() or (port and int(obtained) != port):
        return server, None
    deadline = time.time() + wait
    while True:
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{obtained}/", timeout=1)
            return server, int(obtained)
        except urllib.error.HTTPError:
            if refusal:
                return server, int(obtained)
        except OSError:
            pass
        if time.time() > deadline:
            return server, int(obtained)
        time.sleep(0.05)


def stop_bridge(server, wait=10):
    """Stops a bridge started by `start_bridge`, then waits for the copy of its output to reach the end (its pipe
    closes with it). Its journal can then be closed: closed earlier, the copy would write to a closed file. A copy
    still running after `wait` seconds fails the test."""
    server.kill()
    server.wait()
    server.copier.join(wait)
    assert not server.copier.is_alive(), f"the output of the bridge (process {server.pid}) is still being copied {wait} s after its stop"


class Fast(common.GreyCat):
    """The tools' client, which reads a task's state back without waiting five seconds."""

    def call_task(self, fn, args=(), task_class="large", **_):
        return super().call_task(fn, args, task_class, timeout=120, poll=0.1)


# the servers started by the suite: (process group number, storage). Read back at the end of the session (conftest.py).
STARTED = []
# how each one stopped: (group number, seconds between the stop order and the end of the group, killed or not)
STOPS = []
# what was still running in the group of a server that did not finish in time
SLOW = []
# The running test servers: group number -> (launcher process, log, name). A server a test stops itself is removed
# from it first. The check in conftest.py reads it before and after every test: a shared server that died in the
# middle of a module is reported plainly, with the end of its log, instead of a cascade of "Connection refused".
LIVE = {}


def log_tail(log, lines=25):
    """The last lines of a test server's log."""
    try:
        return "\n".join(Path(log).read_text(errors="replace").splitlines()[-lines:]) or "(empty log)"
    except OSError as e:
        return f"(unreadable log: {e})"


def launch(command, env, cwd, log, name):
    """Starts a test server in its own process group, its output in a log, and records it in LIVE."""
    Path(log).parent.mkdir(parents=True, exist_ok=True)
    with open(log, "ab") as out:
        out.write(f"--- start {time.strftime('%H:%M:%S')} ---\n".encode())
        out.flush()
        server = subprocess.Popen(command, env=env, cwd=cwd, stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
    LIVE[server.pid] = (server, str(log), name)
    return server


def group_lives(pgid):
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def end_server(server, home, grace=60):
    """Stops the test server, checks that it is gone, and removes the storage from its folder (`home`, the folder of
    its own that `own_home` made for it).
    A server that is already dead does not make the stop fail: otherwise the `gcdata` link would stay, and every
    following module would be skipped without failing. The link is removed only once the whole process group is
    gone (launcher, lock holder, monitoring, GreyCat). A server that does not finish in time is killed, with its
    group: it never stays alive as an orphan."""
    asked, killed = time.time(), False
    LIVE.pop(server.pid, None)
    try:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(server.pid, signal.SIGTERM)
        try:
            server.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            # what is still running in the group, to report it at the end of the suite
            listing = subprocess.run(["ps", "-axwwo", "pgid=,pid=,stat=,command="], capture_output=True, text=True).stdout
            left = [line.split(None, 3)[3][:70] for line in listing.splitlines() if line.split(None, 1)[:1] == [str(server.pid)]]
            SLOW.append((server.pid, left))
        deadline = time.time() + 10
        while group_lives(server.pid) and time.time() < deadline:
            time.sleep(0.2)
        if group_lives(server.pid):
            killed = True
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(server.pid, signal.SIGKILL)
            # the launcher's exit is collected first: until it is, its group still exists
            with contextlib.suppress(subprocess.TimeoutExpired):
                server.wait(timeout=30)
            deadline = time.time() + 30
            while group_lives(server.pid) and time.time() < deadline:
                time.sleep(0.2)
        with contextlib.suppress(subprocess.TimeoutExpired):
            server.wait(timeout=30)
        STOPS.append((server.pid, round(time.time() - asked, 1), killed))
        assert not group_lives(server.pid), f"the test server of group {server.pid} is still alive after the stop order and KILL"
    finally:
        (Path(home) / "gcdata").unlink(missing_ok=True)
        shutil.rmtree(Path(home) / "files", ignore_errors=True)


def own_home(root):
    """A server folder of its own for a test GreyCat: the program, its libraries and its sources linked to the
    repository's (read only), the scripts copied. `run.sh` puts its `gcdata` link there, GreyCat writes `files` there.
    Started from ../server, which has a single `gcdata` link, the test servers would run one at a time, and the
    suite could not run in parallel (pytest -n)."""
    home = Path(root) / "server"
    home.mkdir(parents=True)
    for name in ("bin", "lib", "src", "project.gcl"):
        (home / name).symlink_to(SERVER / name)
    shutil.copytree(SERVER / "scripts", home / "scripts", ignore=shutil.ignore_patterns("test_*", "__pycache__"))
    return home


# The workers of each test GreyCat. By default GreyCat starts one per core, and shares its cache between them: 1 GB
# for 10 workers on a 10-core workstation, but 16 on a 16-core machine, where a worker's share (16 MB) does not hold a
# query of the write tests ("worker ran out of cache space"). Set to 10: the tests do not depend on the machine.
# Given to GreyCat only: the bridge refuses this setting.
TEST_SERVER_WORKERS = {"GREYCAT_WORKERS": "10"}


def server_environment():
    """The starting environment of a test GreyCat: the tests' own, without its GREYCAT_ settings. run.sh refuses any
    GREYCAT_ setting outside its list, and the tests carry some that are not GreyCat's
    (RECOVERY_WAIT_SECONDS, set by conftest.py for the loader)."""
    return {name: value for name, value in os.environ.items() if not name.startswith("GREYCAT_")}

# The passwords of the bridge's GreyCat accounts on the test servers: the ones the role tests give too.
BRIDGE_PASSWORDS = {"reader": "reader-local-more-than-thirty-two-chars", "writer": "writer-local-more-than-thirty-two-chars"}


def bridge_accounts_ready(port, extra, deadline, log=None):
    """Waits until the requested accounts of the test GreyCat on this port (admin if it has a password, reader,
    writer) can open a session.

    run.sh sets the account passwords one after the other (admin, automate, reader, writer), while GreyCat is
    already serving. A server handed back as soon as automate logs in may still refuse writer to a bridge started
    straight away (400, "login rejected"): its first write would return 502 under load (token tests, role tests under
    pytest -n 8). `extra`: the server settings, passwords included if they differ from those of `BRIDGE_PASSWORDS`.
    `log`: the server log, whose end comes with the failure (run.sh says there why an account was not set; no
    password is ever written there)."""
    settings = {"GC_READER_PASSWORD": BRIDGE_PASSWORDS["reader"], "GC_WRITER_PASSWORD": BRIDGE_PASSWORDS["writer"], **(extra or {})}
    for user, setting in (("admin", "GC_ADMIN_PASSWORD"), ("reader", "GC_READER_PASSWORD"), ("writer", "GC_WRITER_PASSWORD")):
        while settings.get(setting):
            try:
                common.GreyCat(f"http://127.0.0.1:{port}", user=user, password=settings[setting])
                break
            except OSError as refused:
                if time.time() > deadline:
                    tail = "\n".join(Path(log).read_text(errors="replace").splitlines()[-30:]) if log and Path(log).exists() else ""
                    pytest.fail(f"the {user} account of the test server cannot log in within its start-up time: {refused}"
                                + (f"\nend of the server log:\n{tail}" if tail else ""))
                time.sleep(0.2)


def volume(folder):
    """The storage folder (GC_STORE_DIR) of a test GreyCat whose test folder is `folder`: `folder/volume`, beside its
    server folder (`folder/server`), which the launcher refuses inside the storage folder. The database is
    `folder/volume/gcdata`, and the lock, `initialised` and the backups lie beside it."""
    return Path(folder) / "volume"


def server_settings(store, port, extra=None):
    """The settings of a test GreyCat on the test folder `store` (its storage folder is `volume(store)`) and this
    port. The bridge accounts (reader, writer) exist on every test server: at start-up the bridge refuses a GreyCat
    account that holds more than its job needs, such as automate."""
    return {**server_environment(), "GC_STORE_DIR": str(volume(store)), "GC_CACHE": "1GB", "GC_STORE_SIZE": "2GB",
            "GC_AUTOMATE_PASSWORD": "local-test-password-over-32-chars", "GC_READER_PASSWORD": BRIDGE_PASSWORDS["reader"],
            "GC_WRITER_PASSWORD": BRIDGE_PASSWORDS["writer"], "GC_START_TIMEOUT_SECONDS": "60", "GC_PORT": str(port), **TEST_SERVER_WORKERS,
            **(extra or {})}


def running_greycat(tmp_path_factory, extra=None, client_class=None, store=None):
    """A local GreyCat on a free port, for a test module: the generator of a pytest fixture.
    Every integration module goes through here. `extra`: other server settings; `client_class`: the client to
    return (by default the one that reads a task's state back quickly); `store`: a storage folder to start on again
    (its `server` folder kept), instead of a new one for each attempt."""
    if not (SERVER / "bin" / "greycat").exists():
        pytest.fail("GreyCat is not installed in ../server/bin: a test that does not run is a failure, not a skip. In ../server: ./scripts/install_greycat.sh (on a Mac: GREYCAT_ARCH=arm64-apple ./scripts/install_greycat.sh)")
    # the server must be able to receive the stop order: if a test left these signals blocked in this process,
    # every server started afterwards would inherit them and could only be killed
    blocked = signal.pthread_sigmask(signal.SIG_BLOCK, set()) & {signal.SIGTERM, signal.SIGHUP, signal.SIGINT}
    assert not blocked, f"stop signals blocked in the test process ({sorted(blocked)}): a test did not restore them"
    # each start's folder of its own (`own_home`), by launcher number
    homes = {}

    def start(port):
        # a new storage and folder for every port attempt: those of a stopped attempt keep their lock
        folder = Path(store) if store else tmp_path_factory.mktemp("store")
        home = folder / "server" if (folder / "server").exists() else own_home(folder)
        server = launch(["bash", str(home / "scripts" / "run.sh")], server_settings(folder, port, extra), home,
                        folder / "server.log", f"module server, storage {folder}")
        STARTED.append((server.pid, str(folder)))
        homes[server.pid] = home
        return server

    server, port = launch_owned(start, lambda stopped: end_server(stopped, homes[stopped.pid]))
    home = homes[server.pid]
    try:
        client, deadline = None, time.time() + 90
        while client is None:
            try:
                client = (client_class or Fast)(f"http://127.0.0.1:{port}", password="local-test-password-over-32-chars")
            except OSError:
                if time.time() > deadline:
                    raise
                time.sleep(0.5)
        bridge_accounts_ready(port, extra, deadline, home.parent / "server.log")
        # the server folder, for the tests that read its files (`files`, the root token in `gcdata`)
        client.home = home
        yield client
    finally:
        end_server(server, home)


@pytest.fixture(scope="module")
def greycat(tmp_path_factory):
    yield from running_greycat(tmp_path_factory)


@pytest.fixture(scope="module")
def sorted_files(tmp_path_factory):
    out, work = tmp_path_factory.mktemp("sorted"), tmp_path_factory.mktemp("work")
    manifest = bulk_sort.sort_all(bulk_sort.triples(io.BytesIO(NT)), out, work, log=lambda _: None)
    bulk_sort.words_into(manifest, out / "values.gz", out / "words.gz", work)
    return out, manifest


def opener(folder):
    @contextlib.contextmanager
    def open_file(name):
        yield folder / name
    return open_file


class CutAfter(Exception):
    """The loader is cut: the slice is written to GreyCat, but the loader dies before recording it."""


def load(greycat, graph, sorted_files, tmp_path, rows=None, words=False, size=4, cut_after=None, stamp=None, log=None, **more):
    """Runs the loader. `cut_after`: the number of slices after which it is cut dead."""
    out, _ = sorted_files
    rows = [] if rows is None else rows
    written = []

    def record(row):
        if cut_after is not None and len(written) >= cut_after:
            raise CutAfter
        written.append(row)
        rows.append({key: str(value) for key, value in row.items()})

    stats = bulk_load.load(greycat, graph, opener(out), rows, record, tmp_path, sorted_files[1], words=words, size=size,
                           log=log or (lambda _: None), stamp=stamp, **more)
    return stats, written


def fresh(greycat, graph):
    greycat.call("load_api::drop_graph", [graph])


def signed_client(greycat, graph, stamp, mark):
    """The client of a launch of the loader (`bulk_load.SignedClient`): the calls of a load that write go through it
    signed with the mark of the launch, as the loader sends them. It holds nothing by itself: see `holding`."""
    return bulk_load.SignedClient(greycat, bulk_load.Hold(greycat, graph, stamp, mark, lease=3600, log=lambda _: None))


def holding(greycat, graph, stamp, mark=1):
    """Holds `graph` for the sorted set `stamp` under the launch `mark`, as the loader holds it, and returns the client
    of that launch (`signed_client`). The graph is created if it does not exist. No heartbeat: the lease of an hour
    covers a test. The hold is released by `bulk_api::bulk_release`, or goes with the graph."""
    greycat.call("load_api::create_graph", [graph, 0, 256, None, None], 60)
    client = signed_client(greycat, graph, stamp, mark)
    client.hold.stop()
    assert client.hold.take() is True
    return client


def triples_of(greycat, graph):
    page = greycat.call("sparql_api::match", [graph, None, None, None, 0, 1000])
    return sorted((r["s"], r["p"], r["o"]) for r in page["rows"])


EXPECTED = sorted(tuple(part.decode() for part in line[:-2].split(b" ", 2)) for line in NT.splitlines())


def test_a_whole_load_gives_the_graph_of_the_source(greycat, sorted_files, tmp_path):
    fresh(greycat, "whole_load")
    stats, written = load(greycat, "whole_load", sorted_files, tmp_path)
    assert bulk_load.check(stats, sorted_files[1]) == []
    # every pass wrote as many lines as the manifest counts
    assert bulk_load.check_passes(greycat.call("bulk_api::bulk_progress", ["whole_load"]), sorted_files[1]) == []
    assert triples_of(greycat, "whole_load") == EXPECTED
    # several slices per pass: the split is really exercised
    assert len([r for r in written if r["pass"] == "links"]) > 1


def test_greycat_returns_every_field_the_tools_require(greycat, sorted_files, tmp_path):
    """Fail fast: the tools require every field of bulk_api::bulk_progress and load_api::stats, with its type
    (`bulk_load.PROGRESS_FIELDS`, `common.GRAPH_STATS`). What the real GreyCat returns must carry them all: for a
    missing graph, a new one, and a loaded one. The fake GreyCats of the tests return the same complete answer
    (`EMPTY_COUNTS`)."""
    import test_bulk_load
    fresh(greycat, "field_check")
    absent = bulk_load.progress_of(greycat, "field_check")
    assert set(absent) == set(bulk_load.PROGRESS_FIELDS) and absent == test_bulk_load.EMPTY_COUNTS
    with pytest.raises(bulk_load.Stop, match="load_api::stats returned None instead of its fields: check that the graph exists"):
        bulk_load.stats_of(greycat, "field_check")
    greycat.call("load_api::create_graph", ["field_check", 0, 256, None, None])
    assert set(bulk_load.progress_of(greycat, "field_check")) == set(bulk_load.PROGRESS_FIELDS)
    assert set(test_bulk_load.STATS) <= set(bulk_load.stats_of(greycat, "field_check"))
    load(greycat, "field_check", sorted_files, tmp_path)
    loaded = bulk_load.progress_of(greycat, "field_check")
    assert loaded["loaded"] is True and loaded["finished"] is True and loaded["counted"]
    assert bulk_load.stats_of(greycat, "field_check")["edited"] is False


def test_a_new_graph_is_loaded_not_taken_for_a_finished_load(greycat, sorted_files, tmp_path):
    """A new graph is not reported "finished": the loader sends it every pass."""
    fresh(greycat, "new_graph")
    greycat.call("load_api::create_graph", ["new_graph", 0, 256, None, None])
    progress = greycat.call("bulk_api::bulk_progress", ["new_graph"])
    assert progress["finished"] is False
    stats, written = load(greycat, "new_graph", sorted_files, tmp_path)
    assert written and bulk_load.check(stats, sorted_files[1]) == []


@pytest.mark.parametrize("cut_after", [1, 3, 5, 8, 11])
def test_a_loader_cut_anywhere_resumes_without_loss_or_duplicate(greycat, sorted_files, tmp_path, cut_after):
    """The loader dies after having a slice written and before recording it: its log lags behind GreyCat. The
    resumed load follows GreyCat."""
    graph = f"cut_{cut_after}"
    fresh(greycat, graph)
    rows = []
    with pytest.raises(CutAfter):
        load(greycat, graph, sorted_files, tmp_path, rows=rows, cut_after=cut_after)
    assert len(rows) == cut_after
    stats, _ = load(greycat, graph, sorted_files, tmp_path, rows=rows)
    assert bulk_load.check(stats, sorted_files[1]) == []
    assert triples_of(greycat, graph) == EXPECTED


def test_a_loader_started_again_on_a_finished_graph_sends_nothing(greycat, sorted_files, tmp_path):
    fresh(greycat, "finished")
    stats, _ = load(greycat, "finished", sorted_files, tmp_path)
    again, written = load(greycat, "finished", sorted_files, tmp_path)
    assert written == []
    assert again == stats and bulk_load.check(again, sorted_files[1]) == []
    # even with a lost log: GreyCat says how far it got
    again, written = load(greycat, "finished", sorted_files, tmp_path, rows=[])
    assert written == [] and bulk_load.check(again, sorted_files[1]) == []


def test_a_second_loader_on_the_same_graph_is_refused_and_writes_nothing(greycat, sorted_files, tmp_path):
    """Two loaders on one graph would write the incoming links twice. Here a second loader, holding the graph, sends
    again a slice the first one already wrote: GreyCat refuses it."""
    out, manifest = sorted_files
    stamp = bulk_load.stamp_of(manifest)
    fresh(greycat, "two_loaders")
    rows = []
    with pytest.raises(CutAfter):
        # ten slices recorded, eleven written: the eleventh is the first of the incoming links
        load(greycat, "two_loaders", sorted_files, tmp_path, rows=rows, cut_after=10)
    before = greycat.call("load_api::stats", ["two_loaders"])
    progress = greycat.call("bulk_api::bulk_progress", ["two_loaders"])
    # going by an old log, the second loader believes the incoming-link pass has not started
    assert progress["incoming"] == 4 and not any(r["pass"] == "incoming" for r in rows)
    second = holding(greycat, "two_loaders", stamp, 2)
    send = bulk_load.sender(second, "two_loaders", "incoming", "bulk_api::bulk_incoming", tmp_path, token="second", extra=(stamp,))
    first_slice = [line for line in gzip.open(out / "incoming.gz").read().splitlines()][:4]
    with pytest.raises(common.TaskError) as refused:
        send(0, iter(first_slice), 0)
    assert "incoming" in str(refused.value)
    assert greycat.call("load_api::stats", ["two_loaders"]) == {**before, "closed": stamp}
    assert greycat.call("bulk_api::bulk_release", ["two_loaders", stamp, 2]) is True
    # the first loader finishes: the graph is consistent
    stats, _ = load(greycat, "two_loaders", sorted_files, tmp_path, rows=rows)
    assert bulk_load.check(stats, manifest) == []
    assert triples_of(greycat, "two_loaders") == EXPECTED


def test_the_word_index_is_loaded_on_a_finished_graph_then_searched(greycat, sorted_files, tmp_path):
    fresh(greycat, "words")
    load(greycat, "words", sorted_files, tmp_path)
    assert greycat.call("load_api::stats", ["words"])["words_indexed"] is False
    stats, written = load(greycat, "words", sorted_files, tmp_path, words=True)
    assert {r["pass"] for r in written} == {"words"}
    assert bulk_load.check(stats, sorted_files[1], words=True) == []
    found = greycat.call("sparql_api::scan", ["words", None, "<urn:greycat:words>", '"nantes"', None, 10])
    assert [r["s"] for r in found["rows"]] == ["<e:Nantes>"]
    # started again: the word pass is finished, nothing is sent again
    assert load(greycat, "words", sorted_files, tmp_path, words=True)[1] == []


def test_two_slices_sent_at_the_same_instant_are_not_both_written(greycat, tmp_path):
    """A pass count is not a lock. GreyCat merges two transactions that write the same value: two slices of the
    same size, on different subjects, sent at the same instant, would both be written, and the pass would count only
    one slice. Each slice writes a number of its own under the same key: the second transaction is refused."""
    import threading

    half, graph = 100_000, "simultaneous"
    fresh(greycat, graph)
    client = holding(greycat, graph, 7)

    def put(name, content):
        local = tmp_path / name
        local.write_bytes(content)
        with open(local, "rb") as f:
            return greycat.put_file(f"import/simultaneous_{name}", f, size=local.stat().st_size)

    # resource 0 is the predicate, the following ones are the subjects
    terms = b"<e:p>\n" + b"".join(b"<e:s%07d>\n" % i for i in range(2 * half))
    client.call("bulk_api::bulk_stamp", [graph, 7], 60)
    assert client.call_task("bulk_api::bulk_terms", [graph, put("terms", terms), 0, 7])["lines"] == 2 * half + 1
    slices = [put(f"values_{k}", b"".join(b'%d\t0\t"v%d"\n' % (1 + k * half + i, i) for i in range(half))) for k in (0, 1)]
    outcomes = {}

    def send(path):
        # by a direct call, not a task: tasks of the large class run one at a time on a single worker, whereas
        # direct calls share several workers and really run together
        try:
            outcomes[path] = client.call("bulk_api::bulk_values", [graph, path, 0, 7], 120)["lines"]
        except OSError as e:
            outcomes[path] = e

    threads = [threading.Thread(target=send, args=(path,)) for path in slices]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    written = [o for o in outcomes.values() if o == half]
    refused = [o for o in outcomes.values() if isinstance(o, OSError)]
    assert (len(written), len(refused)) == (1, 1), outcomes
    # the pass counts one slice, and the graph holds only one
    assert greycat.call("bulk_api::bulk_progress", [graph])["values"] == half
    assert greycat.call("load_api::stats", [graph], 120)["values"] == half
    fresh(greycat, graph)


def test_an_update_that_fails_halfway_writes_nothing(greycat):
    """An update request in which one operation fails does not keep the earlier ones. Against a running server, the
    whole request is one call, and so one transaction: nothing must remain."""
    import urllib.error

    graph = "<urn:graph:atomic>"
    greycat.call("sparql_api::update", [f"DROP SILENT GRAPH {graph}", True, "m0", None, None])
    count = f"SELECT (COUNT(*) AS ?n) {{ GRAPH {graph} {{ ?s ?p ?o }} }}"

    def held():
        return greycat.call("sparql_api::query", [count, True, None, None])

    assert '"value":"0"' in held()
    with pytest.raises(urllib.error.HTTPError):
        greycat.call("sparql_api::update", [f"INSERT DATA {{ GRAPH {graph} {{ <e:a> <e:p> <e:b> }} }} ; DROP GRAPH <urn:graph:missing>",
                                            True, "m1", None, None])
    assert '"value":"0"' in held()
    # the same request without the failing operation does write
    greycat.call("sparql_api::update", [f"INSERT DATA {{ GRAPH {graph} {{ <e:a> <e:p> <e:b> }} }}", True, "m2", None, None])
    assert '"value":"1"' in held()
    greycat.call("sparql_api::update", [f"DROP GRAPH {graph}", True, "m3", None, None])


def test_a_load_resumed_from_another_sorted_set_is_refused(greycat, sorted_files, tmp_path, tmp_path_factory):
    """A sort done again between two runs numbers things differently: the resumed load does not mix the two. A
    graph bound to another set goes through the proof: what it already holds must be the start of the set presented.
    A sort of other data is refused there."""
    out, work = tmp_path_factory.mktemp("other_sort"), tmp_path_factory.mktemp("other_work")
    other = bulk_sort.sort_all(bulk_sort.triples(io.BytesIO(NT.replace(b"<e:Lyon>", b"<e:Brest>"))), out, work, log=lambda _: None)
    fresh(greycat, "resorted")
    with pytest.raises(CutAfter):
        load(greycat, "resorted", sorted_files, tmp_path, rows=[], cut_after=3)
    before = greycat.call("bulk_api::bulk_progress", ["resorted"])
    with pytest.raises(common.TaskError, match="not the sorted set it was loaded from"):
        load(greycat, "resorted", (out, other), tmp_path, rows=[])
    after = greycat.call("bulk_api::bulk_progress", ["resorted"])
    assert {k: after[k] for k in ("sort", "terms", "dictionary", "values", "links")} == {k: before[k] for k in ("sort", "terms", "dictionary", "values", "links")}
    # with the same sort, the resumed load goes to the end
    stats, _ = load(greycat, "resorted", sorted_files, tmp_path, rows=[])
    assert bulk_load.check(stats, sorted_files[1]) == []
    fresh(greycat, "resorted")


@pytest.mark.timeout(120)  # two starts and two stops of GreyCat: more than 30 s on a loaded CI runner
def test_two_test_servers_run_side_by_side_each_in_its_own_folder(tmp_path_factory):
    """Two test GreyCats at the same time, as under pytest -n: each in its own server folder, with its own port and
    storage, and neither touches the repository folder. Started from ../server and its single `gcdata` link, a
    second server would fail, and the suite could not run in parallel."""
    first = running_greycat(tmp_path_factory)
    a = next(first)
    second = running_greycat(tmp_path_factory)
    try:
        b = next(second)
        assert a.home != b.home and a.url != b.url
        assert (a.home / "gcdata").resolve() != (b.home / "gcdata").resolve()
        assert not (SERVER / "gcdata").exists() and not (SERVER / "gcdata").is_symlink()
        for client in (a, b):
            fresh(client, "side_by_side")
            assert bulk_load.progress_of(client, "side_by_side")["finished"] is False
    finally:
        second.close()
        first.close()
