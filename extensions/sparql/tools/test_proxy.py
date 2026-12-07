"""The HTTP clients of the tools never go through a proxy to reach GreyCat or the machine itself.

urllib follows `http_proxy`, `HTTP_PROXY` and `ALL_PROXY` even towards 127.0.0.1: the password of the automate account,
then every session, would travel in plain text to the proxy of the workstation or the container. The test sets up a
local proxy that records everything it receives: it must receive nothing, and the fake GreyCat must receive the calls.
"""
import http.server
import json
import threading

import pytest

import common
import endpoint_probe


class Recorder:
    """A local HTTP server that records the requests it receives. As a fake GreyCat: the login returns a session, a
    call returns `true`."""

    def __init__(self):
        self.seen = []
        seen = self.seen

        class Handler(http.server.BaseHTTPRequestHandler):
            def answer(self):
                size = int(self.headers.get("Content-Length") or 0)
                if size:
                    self.rfile.read(size)
                seen.append((self.command, self.path))
                out = b'"session"' if self.path.endswith("runtime::Identity::login") else b"true"
                self.send_response(200)
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)
            do_GET = do_POST = do_PUT = do_DELETE = do_CONNECT = answer

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def proxied(monkeypatch):
    """A proxy set through every variable that urllib reads, and a fake GreyCat."""
    proxy, greycat = Recorder(), Recorder()
    for name in ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.setenv(name, proxy.url)
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)
    yield proxy, greycat
    proxy.close()
    greycat.close()


def test_the_greycat_client_never_goes_through_a_proxy(proxied):
    proxy, greycat = proxied
    gc = common.GreyCat(greycat.url, password="a-test-password-of-more-than-thirty-two-chars")
    assert gc.call("sparql_api::graphs") is True
    assert gc.put_file("test/a.nt", b"x") == "automate/test/a.nt"
    gc.delete_file("test/a.nt")
    assert proxy.seen == []
    assert ("POST", "/runtime::Identity::login") in greycat.seen and ("PUT", "/files/automate/test/a.nt") in greycat.seen


def test_the_probe_reaches_the_machine_itself_without_a_proxy(proxied):
    proxy, greycat = proxied
    status, body = endpoint_probe.fetch(f"{greycat.url}/health")
    assert (status, body) == (200, b"true")
    assert proxy.seen == [] and greycat.seen == [("GET", "/health")]


def test_the_probe_uses_the_machine_proxy_elsewhere():
    # anywhere else, the machine's proxy is still followed: over https, it only sees a tunnel
    assert endpoint_probe.direct("https://sparql.example.org/sparql") == []
    for url in ("http://127.0.0.1:9/", "http://localhost:9/", "http://[::1]:9/", "http://LOCALHOST/"):
        assert len(endpoint_probe.direct(url)) == 1, url
