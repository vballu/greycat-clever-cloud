import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

import load


class FakeGreyCat(BaseHTTPRequestHandler):
    calls = []

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakeGreyCat.calls.append((self.path, self.headers.get("Authorization"), body))
        if self.path == "/runtime::Identity::login":
            answer = "token-1" if body == ["loader", "secret"] else None
            if answer is None:
                self.send_response(401)
                self.end_headers()
                return
        else:
            answer = {"series": len(body[0]), "points": sum(len(s["v"]) for s in body[0]), "skipped": 0}
        data = json.dumps(answer).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


@pytest.fixture
def url():
    FakeGreyCat.calls = []
    server = HTTPServer(("127.0.0.1", 0), FakeGreyCat)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


LINES = [json.dumps({"c": "cpu.idle", "l": {"app_id": f"app_{i}"}, "v": [[1, 2.0], [2, 3.0]]}) + "\n" for i in range(5)]


def test_logs_in_then_sends_every_series_in_batches(url):
    total = load.load(url, "loader", "secret", LINES + ["\n"], 2)
    assert total == {"series": 5, "points": 10, "skipped": 0}
    paths = [path for path, _, _ in FakeGreyCat.calls]
    assert paths == ["/runtime::Identity::login"] + ["/metrics::ingest"] * 3
    assert {auth for path, auth, _ in FakeGreyCat.calls[1:]} == {"token-1"}
    assert [len(body[0]) for _, _, body in FakeGreyCat.calls[1:]] == [2, 2, 1]


def test_a_wrong_password_stops_before_any_series(url):
    with pytest.raises(load.urllib.error.HTTPError):
        load.load(url, "loader", "wrong", LINES, 2)
    assert len(FakeGreyCat.calls) == 1


def test_the_password_comes_from_the_environment(monkeypatch):
    monkeypatch.delenv("GREYCAT_PASSWORD", raising=False)
    with pytest.raises(SystemExit):
        load.main(["--url", "http://127.0.0.1:9", "-"])
