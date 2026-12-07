"""Tests of the endpoint probe: no network, the answers come from a fake client."""
import json

import pytest

import endpoint_probe

SETTINGS = {"url": "https://bridge.test/", "user": "alice", "password": "secret", "query": "ASK { ?s ?p ?o }",
            "timeout": 10, "slow": 3}


class Clock:
    """A clock moved forward by hand: each check takes as long as the fake client says."""

    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def client(answers, clock=None, seen=None):
    """A fake client: `answers` gives, per path, (status, duration), (status, duration, body) or an exception to raise."""
    def get(url, data=None, headers=None, timeout=10):
        path = url.removeprefix("https://bridge.test")
        if seen is not None:
            seen.append((path, data, headers or {}, timeout))
        answer = answers[path]
        if isinstance(answer, Exception):
            raise answer
        status, seconds, *body = answer
        if clock is not None:
            clock.now += seconds
        # without a given body: that of a healthy bridge, "yes" to the canary query
        return status, body[0] if body else (b'{"head":{},"boolean":true}' if data else b"SPARQL bridge")
    return get


ALL_FINE = {"/": (200, 0.1), "/health": (200, 0.2), "/sparql": (200, 0.5), "/greycat/sparql": (200, 0.4)}


def test_a_bridge_that_answers_everywhere_is_ok():
    clock, seen = Clock(), []
    results = endpoint_probe.probe(SETTINGS, client(ALL_FINE, clock, seen), clock)
    assert [r["check"] for r in results] == ["bridge", "greycat", "embedded_oxigraph", "greycat_native"]
    assert [r["state"] for r in results] == ["ok"] * 4
    assert [r["seconds"] for r in results] == [0.1, 0.2, 0.5, 0.4]
    assert endpoint_probe.verdict(results) == "ok" and endpoint_probe.message(results, "https://bridge.test") == ""
    # the canary query goes through both architectures, with the account, and within the time limit
    paths = [path for path, *_ in seen]
    assert paths == ["/", "/health", "/sparql", "/greycat/sparql"]
    _, data, headers, timeout = seen[2]
    assert data == b"ASK { ?s ?p ?o }" and headers["Content-Type"] == "application/sparql-query"
    assert headers["Authorization"] == "Basic YWxpY2U6c2VjcmV0" and timeout == 10


def test_a_slow_answer_is_told_apart_from_a_failure():
    clock = Clock()
    results = endpoint_probe.probe(SETTINGS, client({**ALL_FINE, "/sparql": (200, 4.2)}, clock), clock)
    assert [r["state"] for r in results] == ["ok", "ok", "slow", "ok"]
    assert endpoint_probe.verdict(results) == "slow"
    assert endpoint_probe.message(results, "https://bridge.test") == (
        "SPARQL endpoint https://bridge.test: slow\n- embedded_oxigraph: slow (4.2 s)")


def test_greycat_down_is_a_failure_while_the_bridge_is_reported_up():
    clock = Clock()
    answers = {**ALL_FINE, "/health": (503, 0.1), "/sparql": (500, 0.1), "/greycat/sparql": TimeoutError("timed out")}
    results = endpoint_probe.probe(SETTINGS, client(answers, clock), clock)
    assert [r["state"] for r in results] == ["ok", "down", "down", "down"]
    assert endpoint_probe.verdict(results) == "down"
    text = endpoint_probe.message(results, "https://bridge.test")
    assert text.splitlines() == ["SPARQL endpoint https://bridge.test: down", "- greycat: down (status 503)",
                                 "- embedded_oxigraph: down (status 500)", "- greycat_native: down (TimeoutError: timed out)"]


def test_a_bridge_without_an_account_gets_no_authorization_header():
    seen = []
    endpoint_probe.probe({**SETTINGS, "password": ""}, client(ALL_FINE, seen=seen))
    assert all("Authorization" not in headers for _, _, headers, _ in seen)


def run(env, answers):
    printed, posted = [], []

    def get(url, data=None, headers=None, timeout=10):
        if url.startswith("https://alert.test"):
            posted.append(json.loads(data))
            return 200, b""
        return client(answers)(url, data, headers, timeout)

    code = endpoint_probe.main(env, get, printed.append)
    return code, [json.loads(line) for line in printed], posted


def test_the_probe_prints_one_line_and_exits_with_the_state():
    code, printed, posted = run({"PROBE_URL": "https://bridge.test"}, ALL_FINE)
    assert code == 0 and printed[0]["state"] == "ok" and len(printed[0]["checks"]) == 4 and posted == []
    code, printed, _ = run({"PROBE_URL": "https://bridge.test", "PROBE_SLOW_SECONDS": "0"}, ALL_FINE)
    assert code in (0, 1)  # the real duration of a fake call is zero or nearly so
    code, printed, posted = run({"PROBE_URL": "https://bridge.test"}, {**ALL_FINE, "/health": (503, 0)})
    assert code == 2 and printed[0]["state"] == "down"
    # without an alert address, nobody is alerted
    assert posted == []


def test_an_alert_is_posted_only_when_something_is_wrong_and_an_address_is_set():
    env = {"PROBE_URL": "https://bridge.test", "PROBE_WEBHOOK": "https://alert.test/inbox"}
    assert run(env, ALL_FINE)[2] == []
    _, _, posted = run(env, {**ALL_FINE, "/health": (503, 0)})
    assert posted == [{"text": "SPARQL endpoint https://bridge.test: down\n- greycat: down (status 503)"}]


def test_an_alert_that_cannot_be_posted_does_not_hide_the_state():
    printed = []

    def get(url, data=None, headers=None, timeout=10):
        if url.startswith("https://alert.test"):
            raise OSError("refused")
        return client({**ALL_FINE, "/health": (503, 0)})(url, data, headers, timeout)

    code = endpoint_probe.main({"PROBE_URL": "https://bridge.test", "PROBE_WEBHOOK": "https://alert.test/inbox"}, get, printed.append)
    assert code == 2 and json.loads(printed[1]) == {"alert": "not sent", "reason": "OSError: refused"}


def test_the_probe_needs_the_bridge_address():
    with pytest.raises(SystemExit, match="PROBE_URL"):
        endpoint_probe.main({}, client(ALL_FINE), print)


def test_a_status_200_is_not_enough_the_answer_is_read():
    """"ok: correct answer" requires reading the answer, not just the status: an endpoint that answers 200 with
    `false` to the canary query (empty store), or with a maintenance page, is down."""
    def states(answers, **more):
        return [(r["state"], r["reason"]) for r in endpoint_probe.probe({**SETTINGS, **more}, client(answers))]
    empty = {**ALL_FINE, "/sparql": (200, 0, b'{"head":{},"boolean":false}'), "/greycat/sparql": (200, 0, b'{"head":{},"boolean":false}')}
    assert states(empty)[2:] == [("down", "answer false, expected true")] * 2
    # a question that must answer no
    assert [state for state, _ in states(empty, expected=False)] == ["ok"] * 4
    page = b"<!DOCTYPE html><html><body>GreyCat maintenance in progress</body></html>"
    everywhere = {path: (200, 0, page) for path in ALL_FINE}
    assert [state for state, _ in states(everywhere)] == ["down"] * 4
    assert states(everywhere)[0][1] == "the answer is an HTML page, not the bridge's"
    assert states(everywhere)[2][1].startswith("the answer is not JSON")
    # JSON that is not a result, a boolean written as text
    assert states({**ALL_FINE, "/sparql": (200, 0, b'{"message":"error"}')})[2] == ("down", "the answer is not a SPARQL result")
    assert states({**ALL_FINE, "/sparql": (200, 0, b'{"boolean":"true"}')})[2][0] == "down"
    # a SELECT canary query: at least one row
    rows = b'{"head":{"vars":["s"]},"results":{"bindings":[{"s":{"type":"uri","value":"e:a"}}]}}'
    none = b'{"head":{"vars":["s"]},"results":{"bindings":[]}}'
    assert states({**ALL_FINE, "/sparql": (200, 0, rows), "/greycat/sparql": (200, 0, none)})[2:] == [
        ("ok", ""), ("down", "answer false, expected true")]
    # the setting is read from the environment, and nothing but true or false is accepted
    assert endpoint_probe.settings_from({"PROBE_URL": "x", "PROBE_EXPECTED": "False"})["expected"] is False
    assert endpoint_probe.settings_from({"PROBE_URL": "x"})["expected"] is True
    with pytest.raises(SystemExit, match="PROBE_EXPECTED"):
        endpoint_probe.settings_from({"PROBE_URL": "x", "PROBE_EXPECTED": "yes"})


def test_an_alert_the_address_refuses_is_reported():
    """An alert the webhook refuses (403, 500) is reported, like an exception."""
    printed = []

    def get(url, data=None, headers=None, timeout=10):
        if url.startswith("https://alert.test"):
            return 403, b"refused"
        return client({**ALL_FINE, "/health": (503, 0)})(url, data, headers, timeout)

    code = endpoint_probe.main({"PROBE_URL": "https://bridge.test", "PROBE_WEBHOOK": "https://alert.test/inbox"}, get, printed.append)
    assert code == 2
    assert json.loads(printed[1]) == {"alert": "not sent", "reason": "the alert address refused the message"}


def test_a_threshold_that_is_not_a_finite_number_is_refused():
    """PROBE_SLOW_SECONDS=nan or inf: no duration would ever be greater, and the probe would never report "slow". Every
    numeric setting is a finite number, within bounds."""
    for name in ("PROBE_SLOW_SECONDS", "PROBE_TIMEOUT_SECONDS"):
        for value in ("nan", "inf", "-inf", "-1", "1e9", "three", "NaN", "Infinity"):
            with pytest.raises(SystemExit, match=name):
                endpoint_probe.settings_from({"PROBE_URL": "http://bridge", name: value})
    settings = endpoint_probe.settings_from({"PROBE_URL": "http://bridge", "PROBE_SLOW_SECONDS": " 2.5 ", "PROBE_TIMEOUT_SECONDS": ""})
    assert (settings["slow"], settings["timeout"]) == (2.5, 10.0)
    assert endpoint_probe.settings_from({"PROBE_URL": "http://bridge", "PROBE_SLOW_SECONDS": "0"})["slow"] == 0


def test_the_shared_helper_refuses_anything_but_a_bounded_number():
    """The same check serves every numeric setting of the tools."""
    import common
    assert common.number({}, "X", 7, 1, 10) == 7 and common.number({"X": "3"}, "X", 7, 1, 10, whole=True) == 3
    assert common.number({"X": "1e1"}, "X", 7, 1, 10) == 10.0
    for value, whole in (("nan", False), ("inf", False), ("11", False), ("0.5", False), ("3.0", True), ("1e1", True), ("-2", True),
                         ("٣", True), ("0x3", True), ("3 4", False)):
        with pytest.raises(SystemExit, match="X must be"):
            common.number({"X": value}, "X", 7, 1, 10, whole=whole)


def test_the_settings_read_when_a_tool_is_imported_are_checked_too():
    """The settings read when a tool is imported (CHUNK_LINES, SAMPLE_EVERY, INCOMING_LINKS_MAX, SORT_MEMORY) stop the tool."""
    import os
    import subprocess
    import sys
    from pathlib import Path
    here = Path(__file__).parent
    for module, name, value in (("bulk_load", "CHUNK_LINES", "nan"), ("bulk_load", "CHUNK_LINES", "0"), ("bulk_load", "CHUNK_LINES", "1e6"),
                                ("verify", "SAMPLE_EVERY", "0"), ("verify", "INCOMING_LINKS_MAX", "inf"), ("verify", "SAMPLE_EVERY", "-5"),
                                ("bulk_sort", "SORT_MEMORY", "2G; rm -rf x"), ("bulk_sort", "SORT_MEMORY", "nan"), ("bulk_sort", "SORT_MEMORY", "0G")):
        done = subprocess.run([sys.executable, "-c", f"import {module}"], cwd=here, capture_output=True, text=True,
                              env={**os.environ, name: value})
        assert done.returncode != 0 and name in done.stderr and "Traceback" not in done.stderr, (module, name, value, done.stderr)
    fine = subprocess.run([sys.executable, "-c", "import bulk_load, verify, bulk_sort; print(bulk_load.SLICE_SIZE,bulk_sort.SORT_MEMORY)"],
                          cwd=here, capture_output=True, text=True, env={**os.environ, "CHUNK_LINES": "1000", "SORT_MEMORY": "512M"})
    assert fine.stdout.split() == ["1000", "512M"]


def test_a_redirected_alert_is_not_counted_as_sent():
    """urllib replays a redirected POST as a GET: a redirected alert would be posted nowhere, yet count as sent. No
    redirect is followed: it is returned with its status."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def answer(self):
            seen.append((self.command, self.path))
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if self.path == "/inbox":
                self.send_response(302)
                self.send_header("Location", "/elsewhere")
                self.send_header("Content-Length", "0")
                self.end_headers()
            else:
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")
        do_GET = do_POST = answer

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        assert endpoint_probe.notify(f"{base}/inbox", "down") is False
        assert seen == [("POST", "/inbox")]
        assert endpoint_probe.notify(f"{base}/direct", "down") is True
        assert endpoint_probe.fetch(f"{base}/inbox")[0] == 302
    finally:
        server.shutdown()
