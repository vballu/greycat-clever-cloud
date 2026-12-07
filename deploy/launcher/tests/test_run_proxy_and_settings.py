"""The start script against proxies and malformed settings, with the real curl and a fake GreyCat that answers over
HTTP.

No curl call to 127.0.0.1 follows `http_proxy` or `ALL_PROXY`, or reads `~/.curlrc`. Otherwise the storage's root
token and the passwords would go unencrypted to the proxy, or into a trace file, and the start wait would get its 200
from the proxy. A control character in a setting stops the start. Otherwise a line break in GC_STORE_DIR would make
the announcement read wrongly, and two GreyCat instances would write to the same storage.
"""
import http.server
import json
import os
import re
import shutil
import threading

import pytest

from test_run import HERE, LONG, app, free_port, launches, start, stop, wait_for, wait_or_fail, with_token  # noqa: F401

# A fake GreyCat that answers over HTTP on its port, like the real one: each request is recorded (method, path,
# Authorization header, body) in queries.txt. The login returns a session, any other request "true". Called as
# `call`, it records the proxy variables of its environment.
HTTP_FAKE = """#!/usr/bin/env bash
dir="$(cd "$(dirname "$0")/.." && pwd)"
echo "$@" >> "$dir/launches.txt"
if [ "$1" = "call" ]; then env | grep -i -E '^(http|https|all|no)_proxy=' >> "$dir/call_proxy.txt"; : >> "$dir/call_proxy.txt"; exit 0; fi
if [ "$1" = "serve" ]; then exec python3 -c 'import http.server, json, sys
class H(http.server.BaseHTTPRequestHandler):
    def answer(self):
        size = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(size) if size else b""
        with open(sys.argv[2], "a") as notes:
            notes.write(json.dumps([self.command, self.path, self.headers.get("Authorization"), body.decode(errors="replace")]) + "\\n")
        out = b"\\"session\\"" if self.path.endswith("runtime::Identity::login") else b"true"
        self.send_response(200); self.send_header("Content-Length", str(len(out))); self.end_headers(); self.wfile.write(out)
    do_GET = do_POST = do_PUT = answer
    def log_message(self, *args): pass
http.server.HTTPServer(("127.0.0.1", int(sys.argv[1].split("=", 1)[1])), H).serve_forever()' "$2" "$dir/queries.txt"; fi
"""


class Proxy:
    """A local HTTP proxy: it records every request it receives and answers 200. It must receive nothing."""

    def __init__(self):
        self.seen = []
        seen = self.seen

        class Handler(http.server.BaseHTTPRequestHandler):
            def answer(self):
                size = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(size) if size else b""
                seen.append((self.command, self.path, self.headers.get("Authorization"), body))
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()
            do_GET = do_POST = do_PUT = do_CONNECT = answer

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def proxy():
    found = Proxy()
    yield found
    found.close()


def http_app(app):
    fake = app / "bin" / "greycat"
    fake.write_text(HTTP_FAKE)
    fake.chmod(0o755)
    with_token(app)
    shutil.copy(HERE / "warmup.sh", app / "scripts" / "warmup.sh")
    (app / "warm_up_queries.txt").write_text("ASK { ?s ?p ?o }\n")


def received(app):
    path = app / "queries.txt"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def test_no_local_call_follows_a_proxy_nor_reads_the_curlrc(app, proxy, tmp_path_factory):
    """A proxy set by http_proxy, HTTP_PROXY, ALL_PROXY and all_proxy, and a ~/.curlrc that names the proxy and writes a
    trace: the proxy receives nothing, no trace is written, and the fake GreyCat receives the start wait, the passwords
    with the root token, and the warm-up login. `bin/greycat call` (which does not follow the proxy, measured on
    GreyCat 8.4.666) is started without any proxy variable."""
    http_app(app)
    home = tmp_path_factory.mktemp("home")
    trace = home / "trace.txt"
    (home / ".curlrc").write_text(f'proxy = "{proxy.url}"\ntrace-ascii = "{trace}"\n')
    secrets = {"GC_ADMIN_PASSWORD": LONG("proxy-admin"), "GC_READER_PASSWORD": LONG("proxy-reader")}
    first = start(app, "a", HOME=str(home), http_proxy=proxy.url, HTTP_PROXY=proxy.url, ALL_PROXY=proxy.url,
                  all_proxy=proxy.url, https_proxy=proxy.url, GC_WARM_UP="1",
                  GC_WARM_UP_FILE="warm_up_queries.txt", **secrets)
    try:
        wait_or_fail(lambda: any(path.endswith("sparql_api::query") for _, path, _, _ in received(app)), first)
    finally:
        stop(first)
    assert proxy.seen == []
    assert not trace.exists()
    calls = received(app)
    paths = [path for _, path, _, _ in calls]
    assert "/" in paths and "/runtime::Identity::login" in paths
    passwords = [(auth, json.loads(body)) for _, path, auth, body in calls if path == "/runtime::Identity::set_password"]
    assert sorted(body for _, body in passwords) == sorted([["admin", secrets["GC_ADMIN_PASSWORD"]], ["reader", secrets["GC_READER_PASSWORD"]]])
    assert {auth for auth, _ in passwords} == {"test-root-token"}
    # the fake GreyCat was indeed called as `call`, without any proxy variable
    assert [line for line in launches(app) if line.startswith("call")]
    assert (app / "call_proxy.txt").read_text() == ""


@pytest.mark.parametrize("name, value", [("GC_STORE_DIR", "p\nq/v0"),("GC_STORE_DIR", "storage/v0/gc\tdata"),
                                         ("GC_BACKUPS_MAX", "3\n"), ("GC_WARM_UP_FILE", "list\r.txt"),
                                         ("GC_ADMIN_ROLE", "viewer\n"), ("TRIPLESTORE_QUERY_TIMEOUT_SECONDS", "30\n")],
                         ids=["line break in the storage", "tab in the storage", "backups",
                              "warm-up", "role", "ceiling"])
def test_a_control_character_in_any_setting_stops_the_start(app, name, value):
    """A line break in GC_STORE_DIR would make the announcement read wrongly: a second launch on another storage would
    get through and move the gcdata link under the first GreyCat. Any control character in a GC_ or TRIPLESTORE_
    setting stops the start, before the announcement and the lock, with the setting's name and without its value."""
    first = start(app, "a", **{name: value})
    try:
        assert first.wait(timeout=20) == 1
    finally:
        stop(first)
    errors = first.stderr.read()
    assert name in errors and "control character" in errors, errors
    assert launches(app) == []
    assert not list(app.glob("gcdata.launcher.*")) and not (app / "gcdata").exists()
    assert not (app / "p").exists() and not (app / "storage").exists()


def test_a_storage_name_with_a_line_break_never_lets_two_launches_share_a_storage(app):
    """A with `p<line break>q/v0`, then B in the same folder with `p`. A is refused; B starts
    alone."""
    first = start(app, "a", GC_STORE_DIR="p\nq/v0")
    assert first.wait(timeout=20) == 1
    stop(first)
    second = start(app, "b", GC_STORE_DIR="p")
    try:
        assert wait_for(lambda: len([line for line in launches(app) if line.startswith("serve")]) == 1)
        assert os.readlink(app / "gcdata") == str((app / "p" / "gcdata").resolve())
    finally:
        stop(second)


def test_every_local_curl_of_the_scripts_skips_the_curlrc_and_the_proxy():
    """Every curl call of the launcher towards GreyCat starts with `-q` and carries `--noproxy '*'`. Only the backup
    download (elsewhere, over https) keeps the machine's proxy."""
    files = [HERE / "run.sh", HERE / "warmup.sh"]
    calls = []
    for file in files:
        for number, line in enumerate(file.read_text().splitlines(), 1):
            code = line.split("#", 1)[0] if line.lstrip().startswith("#") else line
            if " curl " in f" {code} " and not code.lstrip().startswith("#"):
                calls.append((file.name, number, code.strip()))
    assert len(calls) >= 5, calls
    for name, number, code in calls:
        after = code.split("curl ", 1)[1]
        assert after.startswith("-q ") or after.startswith('"${args[@]}"'), (name, number, code)
        if '"${args[@]}"' in code:
            continue
        if "$archive" in code:
            continue
        assert "--noproxy '*'" in code, (name, number, code)
        # a local call has a total deadline: without one, a frozen GreyCat would hold the start
        assert re.search(r"\s(-m|--max-time)\s", code), (name, number, code)
