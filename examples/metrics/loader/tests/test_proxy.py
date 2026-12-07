"""The GreyCat client of the tools goes through no proxy.

urllib follows `http_proxy`, `HTTP_PROXY` and `ALL_PROXY` even towards 127.0.0.1: the password of the automate
account, then the session, would go in clear to the proxy of the workstation or of the container. The local proxy of
the test must receive nothing, and the fake GreyCat must receive the calls.
"""
import http.server
import threading

import common


class Recorder:
    """A local HTTP server that records the requests it receives. Fake GreyCat: the login gives a session, a call
    `true`."""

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


def test_the_greycat_client_never_goes_through_a_proxy(monkeypatch):
    proxy, greycat = Recorder(), Recorder()
    try:
        for name in ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
            monkeypatch.setenv(name, proxy.url)
        monkeypatch.delenv("no_proxy", raising=False)
        monkeypatch.delenv("NO_PROXY", raising=False)
        gc = common.GreyCat(greycat.url, password="test-password-of-more-than-thirty-two-chars")
        assert gc.call("metrics::stats") is True
        assert gc.get("metrics::stats") is True
        assert gc.put_file("test/a.csv", b"x") == "automate/test/a.csv"
        gc.delete_file("test/a.csv")
        common.wait_ready(greycat.url, bound=0)
    finally:
        proxy.close()
        greycat.close()
    assert proxy.seen == []
    assert ("POST", "/runtime::Identity::login") in greycat.seen and ("PUT", "/files/automate/test/a.csv") in greycat.seen
    assert ("GET", "/ready") in greycat.seen
