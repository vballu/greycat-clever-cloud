"""Tools without GreyCat: the benchmark follows no redirect and bounds its number of clients before sending anything,
and the unsorted loader names the setting it cannot read.
No real data, no access outside the machine."""
import http.server
import json
import subprocess
import sys
import threading

import pytest

import benchmark


class Recorder(http.server.BaseHTTPRequestHandler):
    seen = []
    redirect_to = None

    def answer(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        type(self).seen.append((self.server.server_port, self.command, self.path, body))
        if self.redirect_to and self.server.server_port == type(self).first:
            self.send_response(302)
            self.send_header("Location", self.redirect_to)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/csv")
        self.send_header("Content-Length", "4")
        self.end_headers()
        self.wfile.write(b"s\r\n1")

    do_GET = do_POST = answer

    def log_message(self, *args):
        pass


def test_a_benchmarked_target_that_redirects_does_not_send_the_requests_elsewhere():
    """The address guard of benchmark.py judges the address written in BENCHMARK_TARGETS. Were `ask` to follow
    redirects, a private target that redirects (a bridge behind a private name, redirected to its public address)
    would send every request, and the whole multi-client throughput run, to an address the guard never saw. And
    urllib replays the POST as a GET, without the query. Neither the probe nor benchmark.py follows a redirect."""
    first = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Recorder)
    second = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Recorder)
    Recorder.seen, Recorder.first = [], first.server_port
    Recorder.redirect_to = f"http://127.0.0.1:{second.server_port}/sparql"
    for server in (first, second):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{first.server_port}/sparql"
        assert not benchmark.is_public(url)
        status, body, _ = benchmark.ask(url, "ASK { ?s ?p ?o }", timeout=10)
    finally:
        first.shutdown()
        second.shutdown()
    elsewhere = [(method, path, body) for port, method, path, body in Recorder.seen if port == second.server_port]
    print("status returned:", status, "; requests that reached the other address:", elsewhere)
    assert elsewhere == [], "the request went to an address the guard did not judge"


@pytest.mark.parametrize("clients", ["four", "4;8", "nan", "0", "-2", "100000"])
def test_the_number_of_clients_is_checked_before_anything_is_sent(tmp_path, clients):
    """Every numeric setting of the tools must be a finite number, within bounds. BENCHMARK_CLIENTS is read with the
    other settings, before any request: an unreadable value would otherwise stop the tool on a traceback after all
    the benchmark results, with no summary and no upload, and 100000 would start a hundred thousand concurrent clients."""
    queries = tmp_path / "q.json"
    queries.write_text(json.dumps([{"id": "q1", "family": "aggregate", "text": "ASK { ?s ?p ?o }"}]))
    sent = []

    def send(url, text, authorization):
        sent.append(url)
        if len(sent) > 50:
            raise KeyboardInterrupt("too many requests for a test")
        return 200, b"s\r\n1", 0.001

    env = {"BENCHMARK_TARGETS": "a=http://127.0.0.1:9/sparql", "BENCHMARK_QUERIES_FILE": str(queries), "BENCHMARK_RUNS": "1",
           "BENCHMARK_CLIENTS": clients, "TMPDIR": str(tmp_path)}
    outcome = None
    try:
        benchmark.main(env, send=send, log=lambda _: None)
        outcome = "accepted"
    except SystemExit as e:
        outcome = f"refused: {e}"
    except KeyboardInterrupt as e:
        outcome = f"started: {e}"
    except BaseException as e:  # noqa: BLE001
        outcome = f"traceback: {type(e).__name__}: {e}"
    print(f"BENCHMARK_CLIENTS={clients!r}:", outcome, "; requests already sent:", len(sent))
    assert outcome.startswith("refused") and "BENCHMARK_CLIENTS" in outcome and sent == []


@pytest.mark.parametrize("name,value", [("BATCH_LINES", "0"), ("BATCH_LINES", "nan"), ("READING_EVERY_BATCHES", "0"), ("COMPACT_AFTER_GROWTH_GB", "nan"), ("LOAD_STORE_LIMIT_GB", "inf")])
def test_the_unsorted_loader_names_a_setting_it_cannot_read(name, value):
    """The unsorted loader (load_triples.py) reads its numeric settings through common.number, which names a setting
    it cannot read."""
    code = (f"import os; os.environ[{name!r}] = {value!r}\ntry:\n    import load_triples\n    print('accepted', load_triples.BATCH_SIZE, "
            "load_triples.MEASURE_EVERY, load_triples.COMPACT_BYTES, load_triples.MAX_STORE_BYTES)\nexcept SystemExit as e:\n"
            "    print('refused:', e)\nexcept Exception as e:\n    print('traceback:', type(e).__name__, e)\n")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60).stdout.strip()
    print(f"{name}={value}:", out)
    assert out.startswith("refused") and name in out
