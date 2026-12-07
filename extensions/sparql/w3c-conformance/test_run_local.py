"""Tests of the local runner of the conformance suite (run_local.sh), with a fake GreyCat, a fake bridge and a fake
cargo.

Every step stops at the first error: a misspelt argument ("--federaton") is refused rather than ignored, which would
run the suite without federation, and a GreyCat or a bridge that does not start stops the suite rather than letting
it run against nothing.

The arguments given to run_local.sh and the texts asserted on its output are those of the script itself: they change
with it.
"""
import http.server
import os
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest

HERE = Path(__file__).parent


@pytest.fixture
def tree(tmp_path):
    """A fake repository: w3c-conformance (the script and empty suites), server (a fake run.sh), oxigraph-bridge (a
    fake binary), and a PATH where cargo does nothing."""
    suite = tmp_path / "w3c-conformance"
    (suite / "data" / "rdf-tests" / "sparql").mkdir(parents=True)
    shutil.copy(HERE / "run_local.sh", suite / "run_local.sh")
    server = tmp_path / "server"
    for folder in ("scripts", "bin", "lib", "src"):
        (server / folder).mkdir(parents=True)
    (server / "project.gcl").write_text("")
    bridge = tmp_path / "bridge" / "target" / "release"
    bridge.mkdir(parents=True)
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "cargo").write_text("#!/bin/sh\nexit 0\n")
    (tools / "cargo").chmod(0o755)
    return tmp_path


def fake(path, text):
    path.write_text(f"#!/usr/bin/env bash\n{text}\n")
    path.chmod(0o755)


def run_suite(tree, *args, **settings):
    env = {"PATH": f"{tree / 'tools'}:{os.environ['PATH']}", "CONFORMANCE_WAIT_SECONDS": "2", **settings}
    started = time.time()
    done = subprocess.run(["bash", str(tree / "w3c-conformance" / "run_local.sh"), *args], env=env, capture_output=True,
                          text=True, timeout=120)
    return done, time.time() - started


@pytest.mark.parametrize("args", [["brigde"], ["bridge", "--federaton"], ["greycat", "--accounts"], ["bridge", "--federation", "--account"],
                                  ["bridge", "--federation", "--accounts", "extra"]],
                         ids=["misspelt architecture", "misspelt federation", "accounts without federation",
                              "misspelt accounts", "extra argument"])
def test_a_wrong_argument_stops_before_anything(tree, args):
    done, _ = run_suite(tree, *args)
    assert done.returncode == 2 and "usage" in done.stderr


def test_missing_suites_stop_before_anything(tree):
    shutil.rmtree(tree / "w3c-conformance" / "data")
    done, _ = run_suite(tree, "bridge")
    assert done.returncode == 1 and "the W3C test suites are missing" in done.stderr


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(state) and not state.startswith("Z")


def test_a_greycat_that_never_answers_stops_the_suite_and_is_stopped(tree):
    pid_file = tree / "greycat.pid"
    fake(tree / "server" / "scripts" / "run.sh", f'echo $$ > "{pid_file}"\necho "log of the fake GreyCat"\nexec sleep 300')
    done, seconds = run_suite(tree, "bridge")
    assert done.returncode == 1 and "the target's GreyCat does not answer" in done.stderr
    assert "log of the fake GreyCat" in done.stderr
    assert seconds < 60
    pid = int(pid_file.read_text())
    deadline = time.time() + 10
    while alive(pid) and time.time() < deadline:
        time.sleep(0.1)
    assert not alive(pid)


# A fake GreyCat: it answers everything, and accepts the accounts' logins FAKE_ACCOUNTS_AFTER_SECONDS seconds after it starts
# (0 by default), like a real one whose run.sh sets the passwords after its first answer. It writes to FAKE_LOGIN_LOG
# the time of the first accepted login.
FAKE_GREYCAT = """import http.server, os, sys, time
born = time.time()
after = float(os.environ.get("FAKE_ACCOUNTS_AFTER_SECONDS", "0"))
login_log = os.environ.get("FAKE_LOGIN_LOG", "")
class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.reply(200)
    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if "login" in self.path and time.time() - born < after:
            self.reply(400)
            return
        if "login" in self.path and login_log and not os.path.exists(login_log):
            with open(login_log, "w") as handle:
                handle.write(str(time.time()))
        self.reply(200)
    def reply(self, code):
        self.send_response(code)
        self.send_header("Content-Length", "9")
        self.end_headers()
        self.wfile.write(b'"session"')
    def log_message(self, *args):
        pass
http.server.ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), Handler).serve_forever()
"""


def fake_greycat(tree):
    (tree / "fake_greycat.py").write_text(FAKE_GREYCAT)
    fake(tree / "server" / "scripts" / "run.sh", f'exec python3 "{tree / "fake_greycat.py"}" "$GC_PORT"')


def test_a_bridge_that_dies_stops_the_suite(tree):
    """GreyCat answers (a small HTTP server that accepts the accounts), the bridge stops at once: the suite stops
    without running."""
    fake_greycat(tree)
    fake(tree / "bridge" / "target" / "release" / "oxigraph-bridge", 'echo "the bridge rejects its settings" >&2\nexit 2')
    # 20 s, not 2: under load, the fake bridge can still be starting after 2 s, and the suite would then stop with an
    # empty log. The bridge stops at once: the suite stops as soon as it is gone, not after the 20 s.
    done, seconds = run_suite(tree, "bridge", CONFORMANCE_WAIT_SECONDS="20")
    assert done.returncode == 1 and "the target's bridge does not answer" in done.stderr
    assert "the bridge rejects its settings" in done.stderr
    assert "uv run" not in done.stdout
    assert seconds < 60


def test_the_bridge_starts_only_once_the_greycat_accounts_can_log_in(tree):
    """The bridge starts only once the accounts can log in, not after a fixed wait from GreyCat's first answer: under
    load, run.sh may not have set the accounts' passwords yet, the bridge would be refused the reader or writer
    account, and its queries would return 502. Here the
    accounts can only log in 8 s after the first answer: the bridge must start only after that."""
    fake_greycat(tree)
    ready_at = tree / "accounts_ready.txt"
    started_at = tree / "bridge_started.txt"
    fake(tree / "bridge" / "target" / "release" / "oxigraph-bridge",
         f'python3 -c "import time; print(time.time())" > "{started_at}"\nexit 2')
    done, _ = run_suite(tree, "bridge", CONFORMANCE_WAIT_SECONDS="30", FAKE_ACCOUNTS_AFTER_SECONDS="8", FAKE_LOGIN_LOG=str(ready_at))
    assert done.returncode == 1 and "the target's bridge does not answer" in done.stderr, done.stderr
    assert ready_at.exists() and started_at.exists(), done.stderr
    assert float(started_at.read_text()) >= float(ready_at.read_text())


def test_accounts_that_never_log_in_stop_the_suite_before_the_bridge(tree):
    """The accounts never log in (passwords not set): the suite stops after CONFORMANCE_WAIT_SECONDS seconds, says why, and does
    not start the bridge."""
    fake_greycat(tree)
    started_at = tree / "bridge_started.txt"
    fake(tree / "bridge" / "target" / "release" / "oxigraph-bridge", f'touch "{started_at}"\nexec sleep 300')
    done, seconds = run_suite(tree, "bridge", CONFORMANCE_WAIT_SECONDS="3", FAKE_ACCOUNTS_AFTER_SECONDS="3600")
    assert done.returncode == 1 and "the reader and writer accounts still cannot log in" in done.stderr, done.stderr
    assert not started_at.exists()
    assert seconds < 60


def test_a_port_taken_by_another_process_stops_the_suite(tree):
    """The port drawn for the suite's GreyCat is taken by another process before the start (here an HTTP server of
    this test holds it). An answer on that port does not mean it is the suite's GreyCat: the suite
    would start its bridges against someone else's server. The suite stops, and says why."""
    thief = http.server.ThreadingHTTPServer(("127.0.0.1", 0), http.server.SimpleHTTPRequestHandler)
    threading.Thread(target=thief.serve_forever, daemon=True).start()
    try:
        fake(tree / "server" / "scripts" / "run.sh", "exec sleep 300")
        fake(tree / "bridge" / "target" / "release" / "oxigraph-bridge", "exec sleep 300")
        done, seconds = run_suite(tree, "bridge", GC_PORT=str(thief.server_address[1]))
        assert done.returncode == 1 and "is held by a process outside the suite" in done.stderr, done.stderr
        assert "uv run" not in done.stdout
        assert seconds < 60
    finally:
        thief.shutdown()


def test_a_port_held_by_another_server_of_the_suite_stops_the_suite(tree):
    """Two servers of the suite on the same port: the second one cannot listen, and the first one answers in its
    place. An answer from one of the suite's own processes does not mean it is the server just started: the suite would
    run against the wrong one (a remote bridge on the port of a GreyCat runs part of the federated suite without any
    stop). Here the fake GreyCat also listens on the bridge's port, and
    the fake bridge stops at once as the real one does. The suite stops and says why, as soon as the port answers
    from the other server, whether the bridge has already stopped or not."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        bridge_port = probe.getsockname()[1]
    (tree / "fake_greycat.py").write_text(FAKE_GREYCAT)
    # both servers are children of the fake run.sh, stopped with it and waited for: the suite stops run.sh by its
    # process ID only, and nothing may outlive it
    fake(tree / "server" / "scripts" / "run.sh",
         'intruder="" greycat=""\n'
         'trap \'kill -TERM $intruder $greycat 2>/dev/null; wait; exit 0\' TERM\n'
         f'python3 "{tree / "fake_greycat.py"}" "$CONFORMANCE_BRIDGE_PORT" & intruder=$!\n'
         f'python3 "{tree / "fake_greycat.py"}" "$GC_PORT" & greycat=$!\n'
         'wait')
    fake(tree / "bridge" / "target" / "release" / "oxigraph-bridge",
         'echo "cannot listen on 127.0.0.1:$PORT: Address already in use (os error 98)" >&2\nexit 1')
    done, seconds = run_suite(tree, "bridge", CONFORMANCE_BRIDGE_PORT=str(bridge_port), CONFORMANCE_WAIT_SECONDS="20")
    assert done.returncode == 1, done.stderr
    assert "the target's bridge: port" in done.stderr and "from another server of the suite" in done.stderr, done.stderr
    assert "uv run" not in done.stdout
    assert seconds < 60


@pytest.mark.parametrize("missing", ["curl", "lsof", "ps"])
def test_a_missing_tool_of_the_port_checks_stops_before_anything(tree, missing):
    """Without lsof, every port would look held by another program, and the suite would ask to be started again. A
    PATH that holds everything the script needs but one of these tools: the script names it and stops before starting
    anything."""
    launched = tree / "launched.txt"
    fake(tree / "server" / "scripts" / "run.sh", f'echo launched > "{launched}"')
    reduced = tree / "reduced"
    reduced.mkdir()
    for tool in ("bash", "dirname", "curl", "lsof", "ps"):
        if tool != missing:
            (reduced / tool).symlink_to(shutil.which(tool))
    done, _ = run_suite(tree, "bridge", PATH=f"{tree / 'tools'}:{reduced}")
    assert done.returncode == 2 and f"{missing} is missing" in done.stderr, done.stderr
    assert not launched.exists()


def draw_section(tmp_path, name, before, after=""):
    """A script made of the suite's own port draws, from `drawn=" "` to the draw of the GreyCat port, with `before`
    ahead of them and `after` behind."""
    text = (HERE / "run_local.sh").read_text()
    start = text.index('\ndrawn=" "\n')
    end = text.index('then gc_port="$GC_PORT"; else free_port gc_port; fi\n', start)
    script = tmp_path / name
    script.write_text(f"set -euo pipefail\n{before}{text[start:text.index(chr(10), end) + 1]}{after}")
    return script


@pytest.mark.parametrize("given", ["CONFORMANCE_BRIDGE_PORT", "GC_PORT"])
def test_a_port_given_in_the_settings_is_never_drawn_again(tmp_path, given):
    """The port of a setting counts as drawn before any draw. Here every draw gives that very port (`RANDOM` made an
    ordinary variable, nothing listens on it): the draw of the other port must give up, never return it."""
    script = draw_section(tmp_path, "given.sh", "unset RANDOM\nRANDOM=4680\n", 'echo "port $port gc_port $gc_port"\n')
    done = subprocess.run(["bash", str(script)], env={"PATH": os.environ["PATH"], given: "24680"}, capture_output=True,
                          text=True, timeout=60)
    assert done.returncode != 0 and "no free port found" in done.stderr, done.stdout + done.stderr
    assert "port" not in done.stdout


@pytest.mark.parametrize("listening", [True, False], ids=["port held", "port free"])
def test_a_port_is_drawn_only_when_nothing_listens_on_it_even_without_nc(tmp_path, listening):
    """A port counts as free only if curl's connection is refused: a machine without nc must not see every port free,
    even one where a server listens. Here every draw of the bridge's port gives the same port, GreyCat's port is given
    (one draw only), and the PATH has curl but no nc. A port where this test listens is never drawn; a port where
    nothing listens is."""
    class Held(http.server.ThreadingHTTPServer):
        # far more places than the hundred attempts of free_port: no attempt waits for a place in the queue
        request_queue_size = 1024

    server = None
    for port in range(24680, 24780):
        try:
            server = Held(("127.0.0.1", port), http.server.SimpleHTTPRequestHandler)
            break
        except OSError:
            continue
    else:
        pytest.fail("no port between 24680 and 24779 to hold")
    if listening:
        threading.Thread(target=server.serve_forever, daemon=True).start()
    else:
        server.server_close()
    try:
        bare = tmp_path / "bare"
        bare.mkdir()
        (bare / "curl").symlink_to(shutil.which("curl"))
        script = draw_section(tmp_path, "draw.sh", f"unset RANDOM\nRANDOM={port - 20000}\n", 'echo "port $port"\n')
        # under the test's 30 s: a draw that waited would fail here, with its output, before the test's own deadline
        done = subprocess.run([shutil.which("bash"), str(script)], env={"PATH": str(bare), "GC_PORT": "20001"},
                              capture_output=True, text=True, timeout=20)
        if listening:
            assert done.returncode != 0 and "no free port found" in done.stderr, done.stdout + done.stderr
            assert "port" not in done.stdout
        else:
            assert done.returncode == 0 and done.stdout == f"port {port}\n", done.stdout + done.stderr
    finally:
        if listening:
            server.shutdown()
        server.server_close()


def test_a_port_that_accepts_but_never_answers_counts_as_held(tmp_path):
    """A listener whose program never accepts: the system completes the connection, and curl waits for an answer until
    its deadline (code 28). Only a refused connection (code 7) means free: this port must count as held. The suite's own
    `listened`, called once."""
    silent = socket.socket()
    silent.bind(("127.0.0.1", 0))
    silent.listen(16)
    try:
        text = (HERE / "run_local.sh").read_text()
        start = text.index("\nlistened() {\n")
        function = text[start:text.index("\n}\n", start) + 3]
        script = tmp_path / "silent.sh"
        script.write_text(f"set -euo pipefail{function}"
                          f'if listened {silent.getsockname()[1]}; then echo held; else echo free; fi\n')
        started = time.time()
        done = subprocess.run(["bash", str(script)], capture_output=True, text=True, timeout=20)
        assert done.returncode == 0 and done.stdout == "held\n", done.stdout + done.stderr
        assert time.time() - started < 10
    finally:
        silent.close()


def test_the_same_port_for_the_bridge_and_greycat_stops_before_anything(tree):
    launched = tree / "launched.txt"
    fake(tree / "server" / "scripts" / "run.sh", f'echo launched > "{launched}"')
    done, _ = run_suite(tree, "bridge", CONFORMANCE_BRIDGE_PORT="24680", GC_PORT="24680")
    assert done.returncode == 2 and "CONFORMANCE_BRIDGE_PORT and GC_PORT name the same port" in done.stderr, done.stderr
    assert not launched.exists()


@pytest.mark.parametrize("left", ["gcdata", "files"])
def test_a_gcdata_or_files_found_on_arrival_stops_the_suite_and_is_kept(tree, left):
    """A extensions/sparql/server/gcdata or files found at the start (left by a GreyCat started by hand) is real: the
    suite's clean-up would delete it. The suite refuses to start, and touches nothing."""
    folder = tree / "server" / left
    folder.mkdir()
    (folder / "store.bin").write_text("precious data")
    launched = tree / "launched.txt"
    fake(tree / "server" / "scripts" / "run.sh", f'echo launched > "{launched}"\nexec sleep 300')
    done, _ = run_suite(tree, "bridge")
    assert done.returncode == 1 and f"extensions/sparql/server/{left} already exists" in done.stderr
    assert (folder / "store.bin").read_text() == "precious data"
    assert not launched.exists()


def test_the_clean_up_removes_only_what_the_suite_created(tree):
    """The gcdata link set by the suite's GreyCat (to its throwaway storage) and the files folder that appeared
    during the run are removed at the end; a link to another storage is not. Like run.sh, the fake writes the link to
    the storage's real folder, and the temporary folder is reached through a link, as TMPDIR and /tmp are on macOS."""
    fake(tree / "server" / "scripts" / "run.sh",
         'mkdir -p "$GC_STORE_DIR/gcdata"\nln -s "$(cd "$GC_STORE_DIR/gcdata" && pwd -P)" gcdata\nmkdir -p files\n'
         'exec sleep 300')
    real_temporary = tree / "real-temporary"
    real_temporary.mkdir()
    (tree / "temporary").symlink_to(real_temporary)
    done, _ = run_suite(tree, "bridge", TMPDIR=str(tree / "temporary"))
    assert done.returncode == 1
    assert not (tree / "server" / "gcdata").is_symlink() and not (tree / "server" / "files").exists()
    fake(tree / "server" / "scripts" / "run.sh", 'ln -s /some/other/storage gcdata\nexec sleep 300')
    done, _ = run_suite(tree, "bridge")
    assert done.returncode == 1
    assert os.readlink(tree / "server" / "gcdata") == "/some/other/storage"


def test_the_ports_of_the_suite_are_drawn_below_the_ports_of_outgoing_connections(tmp_path):
    """On Linux, the system gives outgoing connections ports 32768 to 60999. A suite port drawn there could already be
    the local port of a test's connection, which a connection attempt does not see: the bridge could not listen. The
    suite's own function, as it is, drawn 300 times."""
    ports = drawn_ports(tmp_path, 300)
    assert len(ports) == 300
    assert all(20000 <= port < 32768 for port in ports), max(ports)


def test_a_port_is_never_drawn_twice_in_a_run(tmp_path):
    """The suite draws its ports before its bridges listen: a connection attempt cannot see a port it has already given
    away. Without the list of drawn ports, six draws among 12,000 ports would give the same port twice about once in
    800 runs, and the federated suite would run against the wrong server. Drawn 600 times in one run, the suite's own
    function never gives the same port twice."""
    ports = drawn_ports(tmp_path, 600)
    assert len(ports) == 600
    assert len(set(ports)) == 600


def drawn_ports(tmp_path, count):
    """`count` ports drawn in one run by the suite's own `free_port`, with its list of drawn ports."""
    text = (HERE / "run_local.sh").read_text()
    start = text.index('\ndrawn=" "\n')
    function = text[start:text.index("\n}\n", text.index("\nfree_port() {\n", start)) + 3]
    script = tmp_path / "ports.sh"
    # every port refused, at once (curl's code 7): these tests are about the draws, the probe has its own test, and a
    # real curl per draw would take most of the test's 30 s on a loaded machine
    script.write_text(f'set -euo pipefail\ncurl() {{ return 7; }}{function}'
                      f'for _ in $(seq 1 {count}); do free_port drawn_one; echo "$drawn_one"; done\n')
    done = subprocess.run(["bash", str(script)], capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    return [int(line) for line in done.stdout.split()]
