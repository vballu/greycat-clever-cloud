"""Tests of the password gate (clevercloud/gate.py), against a local fake Oxigraph. Passwords are fake test values."""

import http.client
import importlib.util
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("gate", ROOT / "clevercloud" / "gate.py")
gate_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate_module)


class Upstream(BaseHTTPRequestHandler):
    """A fake Oxigraph that answers with what it received: path, type, Authorization header, body."""

    def do_POST(self):
        if self.path == "/big":  # 3 MiB, with its length
            content = b"x" * (3 * 1024 * 1024)
            self.send_response(200)
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
            return
        if self.path == "/no-length":  # HTTP/1.0: no length, the end of the connection ends the body
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"y" * 200_000)
            return
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        content = f"{self.path}|{self.headers.get('Content-Type')}|{self.headers.get('Authorization')}|".encode() + body
        self.send_response(200)
        self.send_header("Content-Type", "text/csv")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    do_GET = do_POST

    def do_HEAD(self):  # the headers of the GET answer, without its body
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", "5")
        self.end_headers()

    def log_message(self, *args):
        pass


@pytest.fixture(params=[False, True], ids=["default", "query_page"])
def gate(request):
    upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    door = ThreadingHTTPServer(("127.0.0.1", 0), gate_module.handler(f"http://127.0.0.1:{upstream.server_port}",
                                                                     gate_module.expected("alice", "secret"),
                                                                     request.param))
    for server in (upstream, door):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    yield door.server_port
    door.shutdown()
    upstream.shutdown()


@pytest.fixture
def gate_without_oxigraph():
    door = ThreadingHTTPServer(("127.0.0.1", 0), gate_module.handler("http://127.0.0.1:9", gate_module.expected("alice", "secret")))
    threading.Thread(target=door.serve_forever, daemon=True).start()
    yield door.server_port
    door.shutdown()


def ask(port, method, path, headers=None, body=None):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    connection.request(method, path, body=body, headers=headers or {})
    response = connection.getresponse()
    return response.status, response.getheader("Content-Type"), response.read()


def test_the_gate_asks_for_the_password_then_relays(gate):
    assert ask(gate, "POST", "/query", {}, b"ASK {}")[0] == 401
    assert ask(gate, "POST", "/query", {"Authorization": "Basic wrong"}, b"ASK {}")[0] == 401
    assert ask(gate, "POST", "/query", {"Authorization": gate_module.expected("alice", "other")}, b"ASK {}")[0] == 401
    status, kind, content = ask(gate, "POST", "/query?x=1", {"Authorization": gate_module.expected("alice", "secret"),
                                                             "Content-Type": "application/sparql-query"}, b"ASK {}")
    # the request reaches Oxigraph unchanged, without the password
    assert (status, kind, content) == (200, "text/csv", b"/query?x=1|application/sparql-query|None|ASK {}")


def test_a_refusal_asks_for_basic_authentication(gate):
    connection = http.client.HTTPConnection("127.0.0.1", gate, timeout=10)
    connection.request("GET", "/query?query=ASK%7B%7D")
    response = connection.getresponse()
    assert response.status == 401 and response.getheader("WWW-Authenticate") == 'Basic realm="oxigraph"'


def test_a_refusal_closes_the_connection_so_its_body_is_never_a_request(gate):
    """The body of a refused request never stays in a kept-alive connection, to be read as the next request."""
    connection = http.client.HTTPConnection("127.0.0.1", gate, timeout=10)
    connection.request("POST", "/query", body=b"GET /query HTTP/1.1\r\n\r\n")
    response = connection.getresponse()
    response.read()
    assert response.status == 401 and response.getheader("Connection") == "close" and response.will_close


@pytest.mark.parametrize("gate", [False], ids=["default"], indirect=True)
def test_the_root_answers_without_a_password_for_the_health_check(gate):
    status, kind, content = ask(gate, "GET", "/")
    # answered by the gate, nothing relayed
    assert (status, kind, content) == (200, "text/plain; charset=utf-8", b"Oxigraph: /query\n")
    assert ask(gate, "GET", "/", {"Authorization": gate_module.expected("alice", "secret")})[2] == b"Oxigraph: /query\n"


@pytest.mark.parametrize("gate", [True], ids=["query_page"], indirect=True)
def test_with_the_query_page_the_root_asks_for_the_password_then_relays(gate):
    for headers in ({}, {"Authorization": "Basic wrong"}, {"Authorization": gate_module.expected("alice", "other")}):
        connection = http.client.HTTPConnection("127.0.0.1", gate, timeout=10)
        connection.request("GET", "/", headers=headers)
        response = connection.getresponse()
        assert response.status == 401 and response.getheader("WWW-Authenticate") == 'Basic realm="oxigraph"'
        assert b"|" not in response.read()  # nothing relayed
    for path in ("/", "/?x=1", "/yasgui.min.js"):
        status, _, content = ask(gate, "GET", path, {"Authorization": gate_module.expected("alice", "secret")})
        # the page reaches the browser from Oxigraph, which never sees the password
        assert (status, content) == (200, f"{path}|None|None|".encode())
    assert ask(gate, "HEAD", "/")[0] == 401
    assert ask(gate, "HEAD", "/", {"Authorization": gate_module.expected("alice", "secret")})[::2] == (200, b"")


@pytest.mark.parametrize("switch, status, content", [("1", 401, b"password required\n"), ("0", 200, b"Oxigraph: /query\n")])
def test_main_passes_the_query_page_to_the_handler(monkeypatch, switch, status, content):
    """settings() reads OXIGRAPH_QUERY_PAGE, and main() hands it to the handler that serves."""
    served = []

    class Captured:
        def __init__(self, address, handler_class):
            served.append(handler_class)

        def serve_forever(self):
            pass

    monkeypatch.setattr(gate_module, "Server", Captured)
    for name, value in {"OXIGRAPH_USER": "alice", "OXIGRAPH_PASSWORD": "secret", "PORT": "8080",
                        "OXIGRAPH_UPSTREAM": "http://127.0.0.1:9", "OXIGRAPH_QUERY_PAGE": switch}.items():
        monkeypatch.setenv(name, value)
    gate_module.main()
    door = ThreadingHTTPServer(("127.0.0.1", 0), served[0])
    threading.Thread(target=door.serve_forever, daemon=True).start()
    try:
        assert ask(door.server_port, "GET", "/")[::2] == (status, content)
    finally:
        door.shutdown()
        door.server_close()


def test_an_oxigraph_that_does_not_answer_gives_502(gate_without_oxigraph):
    status, _, content = ask(gate_without_oxigraph, "POST", "/query",
                             {"Authorization": gate_module.expected("alice", "secret")}, b"ASK {}")
    assert status == 502 and content.startswith(b"Oxigraph does not answer")


AUTHORIZED = {"Authorization": gate_module.expected("alice", "secret")}


def raw_request(port, head):
    """Sends a request head as it is, then reads the answer up to its end or 10 s."""
    import socket
    with socket.create_connection(("127.0.0.1", port), timeout=10) as connection:
        connection.sendall(head)
        answer = b""
        while chunk := connection.recv(65536):
            answer += chunk
    return answer


@pytest.mark.parametrize("header, status", [(b"Transfer-Encoding: chunked", b"411"), (b"Content-Length: -1", b"400"),
                                            (b"Content-Length: 99999999999", b"413")])
def test_a_body_of_unknown_or_too_large_length_is_refused_unread(gate, header, status):
    """A body whose length is unknown (chunked) or not bounded (a negative Content-Length would read to the end of the
    stream) is refused unread: otherwise one client with the password could fill the memory of the instance."""
    head = (b"POST /update HTTP/1.1\r\nHost: x\r\nAuthorization: " + AUTHORIZED["Authorization"].encode() + b"\r\n"
            + header + b"\r\n\r\n")
    answer = raw_request(gate, head)  # the gate closes the connection: recv ends without waiting for a body
    assert answer.startswith(b"HTTP/1.1 " + status) and b"Connection: close" in answer


def test_a_large_answer_is_relayed_whole(gate):
    status, _, content = ask(gate, "POST", "/big", AUTHORIZED, b"")
    assert status == 200 and content == b"x" * (3 * 1024 * 1024)


def test_an_answer_without_length_is_relayed_in_chunks(gate):
    connection = http.client.HTTPConnection("127.0.0.1", gate, timeout=10)
    connection.request("POST", "/no-length", body=b"", headers=AUTHORIZED)
    response = connection.getresponse()
    assert response.getheader("Transfer-Encoding") == "chunked" and response.read() == b"y" * 200_000


def test_the_gate_cuts_a_silent_client():
    """The handler has a timeout: a client that never ends its headers does not hold a thread of the gate for ever."""
    assert gate_module.handler("http://127.0.0.1:9", None).timeout == gate_module.READ_SECONDS == 30
    import socket
    handler = gate_module.handler("http://127.0.0.1:9", gate_module.expected("alice", "secret"))
    handler.timeout = 0.2  # instead of 30 s: the test never waits long
    door = gate_module.Server(("127.0.0.1", 0), handler)
    threading.Thread(target=door.serve_forever, daemon=True).start()
    try:
        with socket.create_connection(("127.0.0.1", door.server_port), timeout=5) as connection:
            connection.sendall(b"GET /query HTTP/1.1\r\nHost: x\r\n")  # headers never ended
            assert connection.recv(65536) == b""  # closed by the gate, well before the 5 s of the test
    finally:
        door.shutdown()
        door.server_close()


def test_the_gate_cuts_a_client_that_trickles_its_headers(capsys):
    """READ_SECONDS bounds each read only: without a deadline for the whole head, a client that sends one byte every
    20 s would keep its connection for ever, before any check of the password, and 64 of them would take every place
    of the gate."""
    assert gate_module.HEADERS_SECONDS == 10
    import socket
    import time
    handler = gate_module.handler("http://127.0.0.1:9", gate_module.expected("alice", "secret"))
    handler.headers_seconds = 0.5  # instead of 10 s: the test never waits long
    door = gate_module.Server(("127.0.0.1", 0), handler)
    threading.Thread(target=door.serve_forever, daemon=True).start()
    try:
        with socket.create_connection(("127.0.0.1", door.server_port), timeout=5) as connection:
            started = time.monotonic()
            answer = b""
            try:
                for byte in b"GET /query HTTP/1.1\r\nHost: x\r\nX-Slow: " + b"y" * 200:
                    connection.sendall(bytes([byte]))  # each byte well within the 30 s of READ_SECONDS
                    time.sleep(0.02)
                    if time.monotonic() - started > 3:
                        break
                answer = connection.recv(65536)
            except OSError:
                pass  # the gate shut the connection while bytes were still coming
            assert answer == b""  # never answered, not even 401: what was read is never taken for a request
            assert time.monotonic() - started < 3
        assert "no complete request from 127.0.0.1 within 0.5 s, connection closed" in capsys.readouterr().out
        # A request that arrives at once is still served on a new connection.
        status, _, content = ask(door.server_port, "GET", "/")
        assert status == 200 and content == b"Oxigraph: /query\n"
    finally:
        door.shutdown()
        door.server_close()


@pytest.mark.parametrize("gate", [False], ids=["default"], indirect=True)
def test_a_kept_alive_connection_gets_a_new_deadline_for_each_request(gate):
    """The deadline of the headers ends with them: a connection that serves several requests is never cut by it."""
    connection = http.client.HTTPConnection("127.0.0.1", gate, timeout=10)
    for _ in range(3):
        connection.request("GET", "/")
        response = connection.getresponse()
        assert response.status == 200 and response.read() == b"Oxigraph: /query\n"
    connection.request("POST", "/query", body=b"ASK {}", headers=AUTHORIZED)
    assert connection.getresponse().status == 200


def test_an_idle_kept_alive_connection_is_closed_without_a_false_alert(capsys):
    """The deadline of the headers starts at their first byte: a kept-alive connection left idle closes after
    READ_SECONDS, without a line "no complete request" in the log."""
    import socket
    import time
    handler = gate_module.handler("http://127.0.0.1:9", gate_module.expected("alice", "secret"))
    handler.headers_seconds = 0.2  # instead of 10 s: the test never waits long
    handler.timeout = 1  # instead of the 30 s of READ_SECONDS
    door = gate_module.Server(("127.0.0.1", 0), handler)
    threading.Thread(target=door.serve_forever, daemon=True).start()
    try:
        with socket.create_connection(("127.0.0.1", door.server_port), timeout=5) as connection:
            connection.sendall(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
            answer = b""
            while not answer.endswith(b"Oxigraph: /query\n"):
                piece = connection.recv(65536)
                assert piece, answer
                answer += piece
            started = time.monotonic()
            assert connection.recv(65536) == b""  # idle: closed by READ_SECONDS, not by the deadline of the headers
            assert 0.8 < time.monotonic() - started < 4
        assert "no complete request" not in capsys.readouterr().out
    finally:
        door.shutdown()
        door.server_close()


def test_the_gate_refuses_connections_beyond_its_cap(capsys):
    """The number of connections served at once is bounded: each one holds a thread."""
    import socket
    assert gate_module.CONNECTIONS_MAX == 64
    handler = gate_module.handler("http://127.0.0.1:9", gate_module.expected("alice", "secret"))
    door = gate_module.Server(("127.0.0.1", 0), handler, connections=1)
    threading.Thread(target=door.serve_forever, daemon=True).start()
    try:
        holder = socket.create_connection(("127.0.0.1", door.server_port), timeout=5)  # holds the one slot
        holder.sendall(b"GET /query HTTP/1.1\r\n")
        answer = raw_request(door.server_port, b"")  # answered at once, before it sends anything
        assert answer.startswith(b"HTTP/1.1 503") and b"Connection: close" in answer
        assert "1 connections at once, connection from 127.0.0.1 refused (503)" in capsys.readouterr().out
        holder.close()  # the gate ends that connection, and frees its slot
        assert door.slots.acquire(timeout=5)  # bounded: fails the test instead of waiting
        door.slots.release()
        status, _, content = ask(door.server_port, "GET", "/")
        assert status == 200 and content == b"Oxigraph: /query\n"
    finally:
        door.shutdown()
        door.server_close()


def test_no_password_set_means_no_expected_header():
    assert gate_module.expected("alice", "") is None
    assert gate_module.expected("alice", "secret").startswith("Basic ")
    assert not gate_module.allowed("Basic anything", None)


def test_the_gate_does_not_start_without_a_password():
    """Without OXIGRAPH_PASSWORD the gate would open the endpoint to anyone: it does not start. A badly written PORT
    stops it too, with its name."""
    full = {"OXIGRAPH_USER": "reader", "OXIGRAPH_PASSWORD": "secret", "OXIGRAPH_UPSTREAM": "http://127.0.0.1:7878",
            "PORT": "8080", "OXIGRAPH_QUERY_PAGE": "0"}
    authorization, upstream, port, query_page = gate_module.settings(full)
    assert authorization == gate_module.expected("reader", "secret") and upstream == "http://127.0.0.1:7878" and port == 8080
    assert query_page is False
    assert gate_module.settings({**full, "PORT": "9090", "OXIGRAPH_UPSTREAM": "http://127.0.0.1:7000"})[1:] == (
        "http://127.0.0.1:7000", 9090, False)
    for env in ({}, {"OXIGRAPH_USER": "reader"}, {**full, "OXIGRAPH_PASSWORD": " "}):
        with pytest.raises(SystemExit, match="OXIGRAPH_PASSWORD"):
            gate_module.settings(env)
    for wrong in ("eight", "0", "70000", "-1", ""):
        with pytest.raises(SystemExit, match="PORT"):
            gate_module.settings({**full, "PORT": wrong})


def test_the_query_page_is_1_or_0_and_required():
    full = {"OXIGRAPH_PASSWORD": "secret", "OXIGRAPH_UPSTREAM": "http://127.0.0.1:7878", "PORT": "8080"}
    assert gate_module.settings({**full, "OXIGRAPH_QUERY_PAGE": "1"})[3] is True
    assert gate_module.settings({**full, "OXIGRAPH_QUERY_PAGE": "0"})[3] is False
    for wrong in (None, "", "true", "yes", "2"):  # the module always sets it: absent stops the gate too
        with pytest.raises(SystemExit, match="OXIGRAPH_QUERY_PAGE"):
            gate_module.settings(full if wrong is None else {**full, "OXIGRAPH_QUERY_PAGE": wrong})


def test_the_gate_relays_to_no_address_of_its_own():
    """The address of Oxigraph and the port are declared in run.sh alone, from common.sh, and passed to gate.py."""
    full = {"OXIGRAPH_USER": "reader", "OXIGRAPH_PASSWORD": "secret", "PORT": "8080"}
    with pytest.raises(SystemExit, match="PORT"):
        gate_module.settings({**full, "PORT": None, "OXIGRAPH_UPSTREAM": "http://127.0.0.1:7878"})
    assert "8080" not in Path(gate_module.__file__).read_text()
    for upstream in (None, "", "127.0.0.1:7878"):
        env = full if upstream is None else {**full, "OXIGRAPH_UPSTREAM": upstream}
        with pytest.raises(SystemExit, match="OXIGRAPH_UPSTREAM"):
            gate_module.settings(env)
