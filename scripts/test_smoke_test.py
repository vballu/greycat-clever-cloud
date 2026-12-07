"""Tests of the deployment smoke test (scripts/smoke_test.sh), against a local stack.

The stack is the same as in the integration tests: a test GreyCat started by scripts/run.sh on a throwaway storage, and
the optimised bridge in front of it, with a read account and a write account. A second bridge serves as a federated
source for the first one, with its own account. No real data, nothing outside the machine.

Run from the root of the repository: uv run --with pytest pytest -q scripts/test_smoke_test.py
The bridge must be built (cargo build --release in extensions/sparql/bridge) and GreyCat installed in
extensions/sparql/server: without them, the tests fail, they are not skipped.
"""
import os
import shutil
import signal
import socket
import subprocess
import threading
import time
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "smoke_test.sh"
SERVER = ROOT / "extensions" / "sparql" / "server"
BRIDGE = ROOT / "extensions" / "sparql" / "bridge" / "target" / "release" / "oxigraph-bridge"
# test passwords, drawn at each run: the output of the smoke test must show none of them
# 32 characters at least: run.sh refuses a shorter account password
SECRETS = {name: f"test-{name}-{os.getpid()}-{time.time_ns() % 100000}-longer-than-thirty-two-chars" for name in ("gc", "gc_reader", "gc_writer", "reader", "writer", "source")}
# The first line of the bridge, which gives the port it obtained
LISTENING = "SPARQL bridge listening on 127.0.0.1:{port},"


def free_port():
    """A free port, released on return: another process of the machine can take it before the server it is given to.
    Each start therefore checks afterwards that the port does belong to its server (`owned`, `bridge`)."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def owned(process, port):
    """True if every process listening on this port belongs to the group of `process`. GreyCat listens over IPv6 on
    every address: it starts even when another process has taken the port on 127.0.0.1, and 127.0.0.1 then leads to
    the other one. Once GreyCat holds the port, the system gives it to no one else: the check holds."""
    found = subprocess.run(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"], capture_output=True, text=True).stdout.split()

    def group(pid):
        try:
            return os.getpgid(int(pid))
        except ProcessLookupError:
            return None

    return bool(found) and all(group(pid) == process.pid for pid in found)


def answers(url, seconds):
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            urllib.request.urlopen(url, timeout=1)
            return True
        except urllib.error.HTTPError:
            return True
        except OSError:
            time.sleep(0.2)
    return False


def healthy(url):
    try:
        return urllib.request.urlopen(url, timeout=2).status == 200
    except OSError:
        return False


def stop(process):
    if process.poll() is None:
        process.send_signal(signal.SIGTERM)
        try:
            process.wait(timeout=60)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def bridge(gc_port, user, password, writer=None, federation=None, log=None):
    """Starts a test bridge and returns (process, port). The bridge knows its own address (BRIDGE_PUBLIC_URL): its port
    is chosen before the start, and kept only if the bridge itself says, on its "listening" line, that it listens on
    that port. Otherwise another process took it in the meantime: another port is tried. A successful `GET /` would
    prove nothing: it could come from another server."""
    for _ in range(5):
        port = free_port()
        # the GreyCat accounts of the bridge are those of its role: at start-up the bridge refuses an account that can
        # do more than its job, such as automate
        env = {"PATH": os.environ["PATH"], "PORT": str(port), "GREYCAT_URL": f"http://127.0.0.1:{gc_port}",
               "GREYCAT_USER": "reader", "GREYCAT_PASSWORD": SECRETS["gc_reader"], "BRIDGE_PUBLIC_URL": f"http://127.0.0.1:{port}/sparql",
               "SPARQL_USER": user, "SPARQL_PASSWORD": password}
        if writer:
            env.update({"GREYCAT_WRITE_USER": "writer", "GREYCAT_WRITE_PASSWORD": SECRETS["gc_writer"],
                        "SPARQL_WRITE_USER": writer[0], "SPARQL_WRITE_PASSWORD": writer[1]})
        if federation:
            env.update({"BRIDGE_FEDERATION": "1", "BRIDGE_FEDERATION_INSTANCES": federation})
        process = subprocess.Popen([str(BRIDGE)], env=env, stdout=subprocess.PIPE, stderr=log)
        first = process.stdout.readline().decode(errors="replace")
        # the rest of its output goes to the log of the stack, read to the end: the bridge never waits on a full pipe
        if log:
            log.write(first)
            log.flush()
        threading.Thread(target=shutil.copyfileobj, args=(process.stdout, log.buffer if log else open(os.devnull, "wb")), daemon=True).start()
        if first.startswith(LISTENING.format(port=port)):
            if not answers(f"http://127.0.0.1:{port}/", 30):
                stop(process)
                pytest.fail(f"the test bridge does not answer on port {port}")
            return process, port
        stop(process)
    pytest.fail("the test bridge could never listen on the port chosen for it: taken by another process")


@pytest.fixture(scope="module")
def stack(tmp_path_factory):
    """GreyCat, the bridge under test (read account, write account, federation to the source) and the source."""
    if not BRIDGE.exists():
        pytest.fail("the bridge is not built: cargo build --release in extensions/sparql/bridge")
    if not (SERVER / "bin" / "greycat").exists():
        pytest.fail("GreyCat is not installed in extensions/sparql/server/bin")
    if (SERVER / "gcdata").exists() or (SERVER / "gcdata").is_symlink():
        pytest.fail("extensions/sparql/server/gcdata already exists: another local GreyCat is running, or a test left its storage behind")
    folder = tmp_path_factory.mktemp("stack")
    gc_port = free_port()
    # without the GREYCAT_ settings of the terminal: run.sh refuses those that are not in its list
    env = {**{k: v for k, v in os.environ.items() if not k.startswith("GREYCAT_")}, "GC_STORE_DIR": str(folder), "GC_CACHE": "1GB", "GC_STORE_SIZE": "2GB",
           "GC_AUTOMATE_PASSWORD": SECRETS["gc"], "GC_READER_PASSWORD": SECRETS["gc_reader"],
           "GC_WRITER_PASSWORD": SECRETS["gc_writer"], "GC_START_TIMEOUT_SECONDS": "60", "GC_PORT": str(gc_port),
           # 10 workers, as on a 10-core workstation, whatever the number of cores (see TEST_SERVER_WORKERS in
           # extensions/sparql/tools/test_integration_loading.py)
           "GREYCAT_WORKERS": "10"}
    log = open(folder / "stack.log", "w")
    greycat = subprocess.Popen(["bash", str(SERVER / "scripts" / "run.sh")], env=env, cwd=SERVER, stdout=log,
                               stderr=subprocess.STDOUT, start_new_session=True)
    started = []
    try:
        if not answers(f"http://127.0.0.1:{gc_port}/", 90):
            pytest.fail(f"the test GreyCat does not answer: see {folder / 'stack.log'}")
        # the GreyCat port was drawn then released: what answers must be GreyCat, and GreyCat alone
        if not owned(greycat, gc_port):
            pytest.fail(f"port {gc_port} of the test GreyCat is also held by another process: the stack would talk to that server")
        # GreyCat answers before it has created its accounts: the stack is ready when the bridge says it can reach it
        source_bridge, source_port = bridge(gc_port, "source", SECRETS["source"], log=log)
        started.append(source_bridge)
        source = f"http://127.0.0.1:{source_port}/sparql"
        tried, port = bridge(gc_port, "reader", SECRETS["reader"], writer=("writer", SECRETS["writer"]),
                             federation=source, log=log)
        started.append(tried)
        deadline = time.time() + 60
        while not healthy(f"http://127.0.0.1:{port}/health") and time.time() < deadline:
            time.sleep(0.5)
        if not healthy(f"http://127.0.0.1:{port}/health"):
            pytest.fail(f"the bridge under test cannot reach GreyCat: see {folder / 'stack.log'}")
        yield {"url": f"http://127.0.0.1:{port}", "source": source, "gc_port": gc_port, "folder": folder}
    finally:
        for process in started:
            stop(process)
        os.killpg(greycat.pid, signal.SIGTERM)
        greycat.wait(timeout=60)
        log.close()
        # run.sh leaves the gcdata link in the server folder, and GreyCat its files folder: removed once all is stopped
        for left in (SERVER / "gcdata", SERVER / "files"):
            if left.is_symlink() or left.is_file():
                left.unlink()
            elif left.exists():
                shutil.rmtree(left)


def smoke_test(url, **settings):
    env = {"PATH": os.environ["PATH"], "HOME": os.environ.get("HOME", "/tmp"), **settings}
    return subprocess.run(["bash", str(SCRIPT), url], env=env, capture_output=True, text=True, timeout=120)


def reader():
    return {"SMOKE_TEST_READER_USER": "reader", "SMOKE_TEST_READER_PASSWORD": SECRETS["reader"]}


def writer():
    return {"SMOKE_TEST_WRITER_USER": "writer", "SMOKE_TEST_WRITER_PASSWORD": SECRETS["writer"]}


def federation(stack):
    return {"SMOKE_TEST_SOURCE_URL": stack["source"], "SMOKE_TEST_SOURCE_USER": "source", "SMOKE_TEST_SOURCE_PASSWORD": SECRETS["source"]}


def no_secret_in(done):
    for value in SECRETS.values():
        assert value not in done.stdout and value not in done.stderr


def count_test_graphs(stack):
    """The test graphs left in GreyCat, read through the bridge with the write account."""
    import base64
    import json
    query = "SELECT (COUNT(DISTINCT ?g) AS ?n) WHERE { GRAPH ?g { ?s ?p ?o } FILTER(STRSTARTS(STR(?g), 'urn:smoke-test:')) }"
    request = urllib.request.Request(f"{stack['url']}/sparql", data=urllib.parse.urlencode({"query": query}).encode(),
                                     headers={"Accept": "application/sparql-results+json", "Authorization": "Basic " +
                                              base64.b64encode(f"writer:{SECRETS['writer']}".encode()).decode()})
    with urllib.request.urlopen(request, timeout=30) as answer:
        return int(json.loads(answer.read())["results"]["bindings"][0]["n"]["value"])


def test_every_step_passes_and_nothing_is_left(stack):
    done = smoke_test(stack["url"], **reader(), **writer(), **federation(stack))
    assert done.returncode == 0, done.stdout + done.stderr
    for step in ("[1/6]", "[2/6]", "[3/6]", "[4/6]", "[5/6] write, read back", "[6/6] federated query", "smoke test passed"):
        assert step in done.stdout
    no_secret_in(done)
    assert count_test_graphs(stack) == 0


def test_the_steps_without_their_accounts_are_said_skipped(stack):
    done = smoke_test(stack["url"], **reader())
    assert done.returncode == 0, done.stdout + done.stderr
    assert "no write account given" in done.stdout and "no source given" in done.stdout


def test_a_wrong_password_stops_at_the_read(stack):
    done = smoke_test(stack["url"], SMOKE_TEST_READER_USER="reader", SMOKE_TEST_READER_PASSWORD="wrong")
    assert done.returncode == 1
    assert "FAILED: read through /sparql" in done.stderr and "status 401" in done.stderr
    assert "[3/6]" not in done.stdout


def test_a_read_account_that_can_write_stops_the_smoke_test(stack):
    """The write account given as the read account: the empty write passes, and that is a failure."""
    done = smoke_test(stack["url"], SMOKE_TEST_READER_USER="writer", SMOKE_TEST_READER_PASSWORD=SECRETS["writer"])
    assert done.returncode == 1 and "write with the read account" in done.stderr
    no_secret_in(done)


def test_a_test_graph_already_filled_is_left_untouched(stack):
    graph = f"urn:smoke-test:already-filled-{os.getpid()}"
    import base64
    update = f"INSERT DATA {{ GRAPH <{graph}> {{ <urn:a> <urn:b> <urn:c> }} }}"
    auth = "Basic " + base64.b64encode(f"writer:{SECRETS['writer']}".encode()).decode()
    request = urllib.request.Request(f"{stack['url']}/sparql", data=urllib.parse.urlencode({"update": update}).encode(),
                                     headers={"Authorization": auth})
    urllib.request.urlopen(request, timeout=30).read()
    try:
        done = smoke_test(stack["url"], **reader(), **writer(), SMOKE_TEST_GRAPH=graph)
        assert done.returncode == 1 and "is not empty" in done.stderr
        assert count_test_graphs(stack) == 1
    finally:
        drop = urllib.request.Request(f"{stack['url']}/sparql", data=urllib.parse.urlencode({"update": f"DROP GRAPH <{graph}>"}).encode(),
                                      headers={"Authorization": auth})
        urllib.request.urlopen(drop, timeout=30).read()
    assert count_test_graphs(stack) == 0


def test_a_wrong_source_identity_stops_the_federated_step(stack):
    done = smoke_test(stack["url"], **reader(), SMOKE_TEST_SOURCE_URL=stack["source"], SMOKE_TEST_SOURCE_USER="source",
                      SMOKE_TEST_SOURCE_PASSWORD="wrong")
    assert done.returncode == 1 and "federated query" in done.stderr


def test_a_bridge_that_does_not_answer_stops_within_the_timeout():
    # a privileged port where nothing listens: no test process can take it. A port drawn then released could be taken
    # in the meantime, and the smoke test would then send its passwords to that server.
    start = time.time()
    done = smoke_test("http://127.0.0.1:9", **reader(), SMOKE_TEST_TIMEOUT_SECONDS="2")
    assert done.returncode == 1 and "did not answer" in done.stderr
    assert time.time() - start < 15


@pytest.mark.parametrize("settings, said", [
    ({"SMOKE_TEST_WRTER_USER": "x"}, "SMOKE_TEST_WRTER_USER: unknown setting"),
    ({"SMOKE_TEST_WRITER_USER": "writer"}, "SMOKE_TEST_WRITER_USER is set without SMOKE_TEST_WRITER_PASSWORD"),
    ({"SMOKE_TEST_TIMEOUT_SECONDS": "0x10"}, "SMOKE_TEST_TIMEOUT_SECONDS must be a whole number"),
    ({"SMOKE_TEST_SOURCE_URL": "http://127.0.0.1:1/sparql"}, "SMOKE_TEST_SOURCE_URL is set without SMOKE_TEST_SOURCE_USER"),
    ({"SMOKE_TEST_GRAPH": "http://example.org/graph"}, "SMOKE_TEST_GRAPH must start"),
], ids=["misspelt name", "half-set account", "malformed timeout", "source without identity", "graph outside the test namespace"])
def test_a_bad_setting_stops_before_any_request(settings, said):
    done = smoke_test("http://127.0.0.1:1", **reader(), **settings)
    assert done.returncode == 2 and said in done.stderr
    assert "[1/6]" not in done.stdout


def test_reader_account_is_required_and_plain_http_outside_the_machine_is_refused():
    assert smoke_test("http://127.0.0.1:1").returncode == 2
    done = smoke_test("http://sparql.example.org", **reader())
    assert done.returncode == 2 and "would be sent unencrypted over http" in done.stderr


def test_no_secret_is_on_a_command_line():
    """The accounts go in the curl configuration, read from a descriptor: none in the arguments."""
    text = SCRIPT.read_text()
    assert "-u " not in text and "--user" not in text
    assert "-K /dev/fd/3" in text


@pytest.mark.parametrize("url", ["http://127.0.0.1:1@127.0.0.1:9", "http://localhost:1@other.example.org:8080", "http://[::1]:1@other.example.org",
                                 "https://account:secret@sparql.example.org", "http://127.0.0.1:1 other"],
                         ids=["at sign to the machine", "at sign to another host", "at sign after ::1", "account in https", "space"])
def test_an_address_with_an_at_sign_is_refused_before_any_request(url):
    """"http://127.0.0.1:1@other-host" does not pass the "plain http to the machine itself only" check: curl reads what
    comes before "@" as an account, and the accounts would be sent unencrypted to the host after it. Such an address is
    refused before any request (exit code 2), without showing the accounts."""
    done = smoke_test(url, **reader())
    assert done.returncode == 2, done.stdout + done.stderr
    assert "[1/6]" not in done.stdout
    no_secret_in(done)


def test_the_local_host_is_compared_whole():
    for url in ("http://127.0.0.1.example.org", "http://localhost.example.org", "http://127.0.0.10:8080"):
        done = smoke_test(url, **reader())
        assert done.returncode == 2 and "would be sent unencrypted over http" in done.stderr, url


class Recorder:
    """A local HTTP server that records the requests it receives and answers 200: a fake bridge, or a fake proxy."""

    def __init__(self):
        import http.server
        self.seen = []
        seen = self.seen

        class Handler(http.server.BaseHTTPRequestHandler):
            def answer(self):
                size = int(self.headers.get("Content-Length") or 0)
                if size:
                    self.rfile.read(size)
                seen.append((self.command, self.path, self.headers.get("Authorization")))
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")
            do_GET = do_POST = do_CONNECT = answer

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def test_a_local_bridge_is_reached_without_the_proxy_nor_the_curlrc(tmp_path):
    """To http://127.0.0.1 (a `kubectl port-forward` tunnel, for example), curl follows neither `http_proxy` nor
    `ALL_PROXY`, and does not read ~/.curlrc: otherwise the accounts would go as Basic, unencrypted, to the proxy. The
    proxy receives nothing, no trace is written, and the fake bridge receives the requests."""
    proxy, bridge = Recorder(), Recorder()
    try:
        trace = tmp_path / "trace.txt"
        (tmp_path / ".curlrc").write_text(f'proxy = "{proxy.url}"\ntrace-ascii = "{trace}"\n')
        smoke_test(bridge.url, **reader(), HOME=str(tmp_path), http_proxy=proxy.url, HTTP_PROXY=proxy.url, ALL_PROXY=proxy.url,
                   all_proxy=proxy.url, SMOKE_TEST_TIMEOUT_SECONDS="3")
    finally:
        proxy.close()
        bridge.close()
    assert proxy.seen == []
    assert not trace.exists()
    assert ("GET", "/health", None) in bridge.seen
