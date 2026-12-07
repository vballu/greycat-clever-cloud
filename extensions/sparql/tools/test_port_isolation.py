"""Tests of the test launchers: a test server never talks to another test's server.

A port that is picked and then released can be taken by another process in the meantime (other suites running on
the machine), and the test would talk to that server instead: with the same test password everywhere, it could
write into somebody else's GreyCat. These tests replay the race every time,
without GreyCat or the bridge: a fake GreyCat listens like the real one (every address, over IPv6), and a thief holds
the port on 127.0.0.1.
"""
import json
import os
import signal
import socket
import subprocess
import sys
import textwrap
import threading
import time

import pytest

import test_integration_loading as loading

# A fake GreyCat: it listens on every address over IPv6, like `greycat serve`, and accepts without answering.
FAKE_GREYCAT = textwrap.dedent("""
    import socket, sys
    s = socket.socket(socket.AF_INET6)
    s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("::", int(sys.argv[1])))
    s.listen()
    while True:
        s.accept()
""")


def fake_greycat(port):
    # in its own process group, like a test launcher (`loading.launch`)
    return subprocess.Popen([sys.executable, "-c", FAKE_GREYCAT, str(port)], start_new_session=True)


def stopped(server):
    server.kill()
    server.wait()


def stopped_group(server):
    """Kills the launcher and whatever is left of its group."""
    try:
        os.killpg(server.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    server.wait()


def test_a_greycat_whose_port_another_process_took_is_not_taken_for_ours():
    """The race that sends tests to somebody else's server: the released port is taken on 127.0.0.1 before the start.
    GreyCat starts all the same (it listens over IPv6 on every address), and 127.0.0.1 leads to the thief. An answer on
    that port is therefore not enough: the launcher sees that the port does not belong to its server alone, stops it,
    and tries another one."""
    port = loading.free_port()
    thief = socket.socket()
    thief.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    thief.bind(("127.0.0.1", port))
    thief.listen()
    server = fake_greycat(port)
    try:
        # what an answer alone shows: something answers on the port, and it is the thief
        with socket.create_connection(("127.0.0.1", port), timeout=5):
            thief.settimeout(5)
            thief.accept()[0].close()
        assert not loading.owned_port(server, port, wait=10)
    finally:
        stopped(server)
        thief.close()
    # without a thief, the port belongs to the fake GreyCat alone
    server = fake_greycat(port)
    try:
        assert loading.owned_port(server, port, wait=10)
    finally:
        stopped(server)


def test_a_launcher_whose_port_was_taken_tries_another_one():
    """`launch_owned` stops the server whose port is not its own, and starts again on another port. The first port is
    stolen every time: the thief takes it before the start."""
    thieves, tried, stops = [], [], []

    def start(port):
        if not tried:
            thief = socket.socket()
            thief.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            thief.bind(("127.0.0.1", port))
            thief.listen()
            thieves.append(thief)
        tried.append(port)
        return fake_greycat(port)

    def stop(server):
        stops.append(server.pid)
        stopped(server)

    server, port = loading.launch_owned(start, stop)
    try:
        # Another process may draw the next port too between its release and the start (two processes can be handed
        # the same port within a few seconds when many copies of this file run at once): that start is refused as
        # well, rightly, and the launcher tries one more.
        assert tried[0] != port == tried[-1] and len(stops) == len(tried) - 1
        assert loading.listeners(port) == {server.pid}
    finally:
        stopped(server)
        for thief in thieves:
            thief.close()


# A fake maintenance placeholder (run.sh's `busybox httpd` during GC_MAINTENANCE=defrag): it listens like GreyCat and
# answers every connection until the file `stop` exists. It is started as `busybox httpd …` (`defrag_start`), the
# command line by which the check knows the placeholder (`loading.placeholder`).
PLACEHOLDER = textwrap.dedent("""
    import os, socket, sys
    s = socket.socket(socket.AF_INET6)
    s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("::", int(sys.argv[1])))
    s.listen()
    s.settimeout(0.05)
    while not os.path.exists(sys.argv[2]):
        try:
            s.accept()[0].close()
        except TimeoutError:
            pass
""")
# A fake launcher started with GC_MAINTENANCE=defrag: the placeholder first, a child in its group, then, once the file
# `go` exists, the fake GreyCat (same process, same group).
DEFRAG_START = textwrap.dedent("""
    import json, os, subprocess, sys, time
    placeholder, go, greycat, port = json.loads(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4]
    subprocess.run(placeholder, check=True)
    while not os.path.exists(go):
        time.sleep(0.05)
    os.execv(sys.executable, [sys.executable, "-c", greycat, port])
""")


def defrag_start(port, folder):
    """The fake launcher; its placeholder stops once `folder/stop` exists, its GreyCat starts once `folder/go` does."""
    busybox, httpd = folder / "busybox", folder / "httpd"
    busybox.symlink_to(sys.executable)
    httpd.write_text(PLACEHOLDER)
    placeholder = [str(busybox), str(httpd), str(port), str(folder / "stop")]
    return subprocess.Popen([sys.executable, "-c", DEFRAG_START, json.dumps(placeholder), str(folder / "go"), FAKE_GREYCAT,
                             str(port)], start_new_session=True)


def until_answered(port, wait=30):
    """Waits until something answers on `port`, `wait` seconds at most."""
    deadline = time.time() + wait
    while True:
        with socket.socket() as probe:
            if probe.connect_ex(("127.0.0.1", port)) == 0:
                return
        assert time.time() < deadline, f"nothing answers on port {port} after {wait} s"
        time.sleep(0.05)


def in_thread(work):
    """Runs `work` beside the check; its failure is kept and raised by `done()`."""
    failed = []

    def run():
        try:
            work()
        except BaseException as e:  # noqa: BLE001, raised again in the test
            failed.append(e)
    thread = threading.Thread(target=run, daemon=True)
    thread.start()

    def done():
        thread.join(30)
        if failed:
            raise failed[0]
    return done


def test_a_greycat_restarted_with_compaction_is_taken_for_ours_once_it_listens_itself(tmp_path):
    """A GreyCat restarted with GC_MAINTENANCE=defrag is first replaced on its port by the launcher's maintenance
    placeholder, which answers, then stops before its listeners are read. The check takes neither the placeholder nor
    its end for an answer: it reads again until GreyCat itself listens, and so does not report "the test GreyCat did
    not get its own port" while GreyCat of the right group listens. Here the placeholder serves for
    a second, then the fake GreyCat starts once it has stopped. A longer empty port would only invite the tests run in
    parallel to draw it, which the check then refuses, rightly."""
    port = loading.free_port()
    server = defrag_start(port, tmp_path)

    def hand_over():
        until_answered(port)
        time.sleep(1)
        (tmp_path / "stop").touch()
        (tmp_path / "go").touch()

    done = in_thread(hand_over)
    try:
        assert loading.owned_port(server, port, wait=30)
        assert loading.listeners(port) == {server.pid}, "the check answered on the placeholder, not on GreyCat"
        done()
    finally:
        (tmp_path / "stop").touch()
        stopped_group(server)


def test_a_port_taken_during_the_placeholder_hand_over_is_not_taken_for_ours(tmp_path):
    """The same restart, with the port taken on 127.0.0.1 by another process between the end of the placeholder and
    the start of GreyCat: refused, while the launcher is still alive (its GreyCat not started yet). Taking the
    placeholder for GreyCat would have left that window unwatched."""
    port = loading.free_port()
    server = defrag_start(port, tmp_path)
    thief = socket.socket()
    thief.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)

    def steal():
        until_answered(port)
        time.sleep(1)
        (tmp_path / "stop").touch()
        deadline = time.time() + 30
        while True:
            try:
                thief.bind(("127.0.0.1", port))
                break
            except OSError:
                # the placeholder lets the port go within its next 0.05 s
                assert time.time() < deadline, "the port was never free after the placeholder"
                time.sleep(0.05)
        thief.listen()

    done = in_thread(steal)
    try:
        assert not loading.owned_port(server, port, wait=30)
        assert server.poll() is None
        done()
    finally:
        (tmp_path / "stop").touch()
        stopped_group(server)
        thief.close()


def test_a_listener_gone_before_its_group_is_read_is_read_again(monkeypatch):
    """The listener read first ends before its group is read (`group_of` gives None): the check reads the listeners
    again instead of refusing, and finds GreyCat of the right group."""
    port = loading.free_port()
    server = fake_greycat(port)
    gone, reads, real_listeners, real_group = -1, [], loading.listeners, loading.group_of
    monkeypatch.setattr(loading, "listeners", lambda p: reads.append(p) or ({gone} if len(reads) == 1 else real_listeners(p)))
    monkeypatch.setattr(loading, "group_of", lambda pid: None if pid == gone else real_group(pid))
    try:
        assert loading.owned_port(server, port, wait=10)
        assert len(reads) >= 2
    finally:
        stopped(server)


def test_a_port_that_answers_with_no_listener_seen_is_not_taken_for_ours(monkeypatch):
    """A listener the check cannot see on 127.0.0.1 (another user's process, which lsof does not show to a non-root
    user on macOS): the connection succeeds twice in a row and nobody is seen. Refused, instead of waiting for GreyCat
    to listen beside it on every address and taking the port for ours."""
    port = loading.free_port()
    thief = socket.socket()
    thief.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    thief.bind(("127.0.0.1", port))
    thief.listen()
    monkeypatch.setattr(loading, "listeners", lambda _: set())
    # a launcher whose GreyCat has not started yet
    server = subprocess.Popen([sys.executable, "-c", "import signal; signal.pause()"], start_new_session=True)
    try:
        assert not loading.owned_port(server, port, wait=10)
        assert server.poll() is None
    finally:
        stopped_group(server)
        thief.close()


def test_a_start_that_the_launcher_refused_fails_at_once_with_its_refusal_first(tmp_path):
    """A test GreyCat whose settings run.sh refuses never takes its port. The launcher fails at the first attempt,
    with the launcher's refusal first, rather than reporting a port taken by another process and trying the other
    ports; an earlier start of the same log is not read."""
    log = tmp_path / "greycat.log"
    log.write_text("--- start 00:00:00 ---\nGC_OLD: an earlier refusal: start-up stopped, nothing is started\n")
    refusal = "GC_STORE_DIR: the storage folder holds the code folder: start-up stopped, nothing is started"
    tried, stops = [], []

    def start(port):
        tried.append(port)
        command = ["bash", "-c", f'echo "{refusal}" >&2; exit 1']
        return loading.launch(command, dict(os.environ), tmp_path, log, "greycat")

    def stop(server):
        # as the tests' own stops do: a server stopped by its test is no longer watched (LIVE)
        stops.append(server.pid)
        loading.LIVE.pop(server.pid, None)
        stopped(server)

    with pytest.raises(pytest.fail.Exception) as failed:
        loading.launch_owned(start, stop)
    message = str(failed.value)
    assert message.startswith(f"run.sh refused to start the test GreyCat:\n{refusal}\n"), message
    assert "GC_OLD" not in message.split("\nLog:\n")[0], message
    assert len(tried) == 1 and len(stops) == 1


def test_a_bridge_is_kept_only_on_the_port_it_says_it_obtained(tmp_path):
    """The bridge prints the address it obtained on its first line: `start_bridge` reads the port there, and rejects
    a bridge that does not print the port it was given (it could not open it). A fake bridge prints the real bridge's
    line."""
    fake = tmp_path / "bridge.py"
    fake.write_text(textwrap.dedent(f"""
        import http.server, os, sys
        server = http.server.HTTPServer(("127.0.0.1", int(os.environ["PORT"])), http.server.SimpleHTTPRequestHandler)
        print({loading.BRIDGE_LISTENING!r} + f"127.0.0.1:{{server.server_address[1]}}, GreyCat at x, access open, read-only", flush=True)
        print("settings: test", flush=True)
        server.serve_forever()
    """))
    environment = {"PATH": os.environ["PATH"]}
    bridge, port = loading.start_bridge([sys.executable, str(fake)], environment)
    try:
        assert port and port != 0
        assert loading.listeners(port) == {bridge.pid}
    finally:
        stopped(bridge)
    # a port the bridge was given but did not obtain: rejected, whatever answers elsewhere
    taken = socket.socket()
    taken.bind(("127.0.0.1", 0))
    taken.listen()
    try:
        bridge, port = loading.start_bridge([sys.executable, str(fake)], environment, port=taken.getsockname()[1])
        bridge.wait(timeout=30)
        assert port is None
    finally:
        taken.close()


def test_stop_bridge_waits_for_the_copy_of_the_output_and_fails_when_a_child_keeps_it(tmp_path):
    """`stop_bridge` returns once the bridge's output is copied to its journal, to the last line. A child that keeps
    that output open holds the copy: the stop then fails at its bound, instead of the journal closing under the copy."""
    fake = tmp_path / "bridge.py"
    child = tmp_path / "child.pid"
    fake.write_text(textwrap.dedent(f"""
        import http.server, os, subprocess, sys
        server = http.server.HTTPServer(("127.0.0.1", int(os.environ["PORT"])), http.server.SimpleHTTPRequestHandler)
        print({loading.BRIDGE_LISTENING!r} + f"127.0.0.1:{{server.server_address[1]}}, GreyCat at x", flush=True)
        if os.environ.get("KEEP"):
            # a child that inherits the output and outlives the bridge, until the test kills it
            kept = subprocess.Popen([sys.executable, "-c", "import signal; signal.pause()"], start_new_session=True)
            open(os.environ["KEEP"], "w").write(str(kept.pid))
        print("last line", flush=True)
        server.serve_forever()
    """))
    environment = {"PATH": os.environ["PATH"]}
    journal_path = tmp_path / "bridge.log"
    with journal_path.open("ab") as journal:
        bridge, port = loading.start_bridge([sys.executable, str(fake)], environment, journal=journal)
        assert port
        loading.stop_bridge(bridge, wait=5)
    assert "last line" in journal_path.read_text()
    with (tmp_path / "kept.log").open("ab") as journal:
        keeping = {**environment, "KEEP": str(child)}
        bridge, port = loading.start_bridge([sys.executable, str(fake)], keeping, journal=journal)
        try:
            assert port
            with pytest.raises(AssertionError, match="still being copied 1 s after its stop"):
                loading.stop_bridge(bridge, wait=1)
        finally:
            if child.exists():
                os.kill(int(child.read_text()), 9)
            stopped(bridge)
            bridge.copier.join(5)
        assert not bridge.copier.is_alive()
