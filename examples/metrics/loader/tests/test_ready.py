"""The wait of the tools for GreyCat to be ready (common.wait_ready, common.target), with a fake GreyCat.

The loader application is deployed with GreyCat, by the same apply: it starts while GreyCat still builds, when a login
would be refused. It waits for GET /ready, with the rule of the automation application of the triple store
(extensions/sparql/tools/common.py).
"""
import json
import socket
import threading
import urllib.error
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

import common


class Clock:
    """The clock of a wait: each sleep moves it on at once, and is recorded. `then(n)` runs after the n-th sleep."""

    def __init__(self, then=None):
        self.now, self.sleeps, self.then = 0.0, [], then

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds
        if self.then:
            self.then(len(self.sleeps))


class FakeGreyCat(BaseHTTPRequestHandler):
    ready, seen = [], []

    def do_GET(self):
        FakeGreyCat.seen.append(f"GET {self.path}")
        self.answer(FakeGreyCat.ready.pop(0) if FakeGreyCat.ready else 200)

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        FakeGreyCat.seen.append(f"POST {self.path}")
        self.answer(200, "session")

    def answer(self, status, value=None):
        data = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


def serve(port=0):
    server = HTTPServer(("127.0.0.1", port), FakeGreyCat)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.fixture
def greycat():
    FakeGreyCat.ready, FakeGreyCat.seen = [], []
    server = serve()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


@pytest.fixture
def closed_port():
    """A port where nothing listens: a connection there is refused, as while GreyCat builds."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_greycat_is_waited_for_while_it_refuses_connections_then_ready(closed_port):
    servers = []

    def start(sleeps):
        if sleeps == 3:  # GreyCat starts after three refused attempts
            FakeGreyCat.ready = []
            servers.append(serve(closed_port))

    clock, said = Clock(then=start), []
    try:
        common.wait_ready(f"http://127.0.0.1:{closed_port}", 3600, clock.sleep, clock, said.append)
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()
    assert clock.sleeps == [1, 2, 4]
    # said once, on the first answer that is not ready
    assert len(said) == 1 and isinstance(said[0], urllib.error.URLError)


def test_a_greycat_that_answers_404_then_5xx_while_it_starts_is_waited_for(greycat):
    FakeGreyCat.ready = [404, 503]
    clock = Clock()
    common.wait_ready(greycat, 3600, clock.sleep, clock)
    assert clock.sleeps == [1, 2] and FakeGreyCat.seen == ["GET /ready"] * 3


def test_past_the_bound_the_tool_stops_and_says_why(closed_port):
    clock = Clock()
    with pytest.raises(common.NotReady, match=r"not ready after 100 s \(READY_WAIT_SECONDS\)"):
        common.wait_ready(f"http://127.0.0.1:{closed_port}", 100, clock.sleep, clock)
    # 1, 2, 4, 8, 16, then 30 s at most between two attempts, the last wait cut at the bound
    assert clock.sleeps == [1, 2, 4, 8, 16, 30, 30, 9]


def test_an_answer_other_than_not_ready_stops_at_once(greycat):
    FakeGreyCat.ready = [403]
    clock = Clock()
    with pytest.raises(urllib.error.HTTPError, match="403"):
        common.wait_ready(greycat, 3600, clock.sleep, clock)
    assert clock.sleeps == []


def test_the_session_on_the_target_opens_once_greycat_is_ready(greycat, monkeypatch, capsys):
    monkeypatch.setenv("TARGET_URL", greycat)
    monkeypatch.setenv("GC_AUTOMATE_PASSWORD", "test-automate-password-0123456789abcd")
    FakeGreyCat.ready = [404, 404]
    clock = Clock()
    gc = common.target(sleep=clock.sleep, clock=clock)
    assert gc.token == "session" and clock.sleeps == [1, 2]
    assert FakeGreyCat.seen == ["GET /ready"] * 3 + ["POST /runtime::Identity::login"]
    out = capsys.readouterr().out
    assert out.count("GreyCat is not ready yet") == 1 and "READY_WAIT_SECONDS" in out
