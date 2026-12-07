"""Tests of list_dumps.py, offline: a fake index stands in for the dump server."""

import io
import urllib.error

import pytest

import list_dumps

FOLDER = "https://dumps.example/lastUpdate/"

# What a server's folder index usually looks like: sort links, the parent folder, relative and absolute links,
# a file linked twice, and files of other formats next to the Turtle ones.
INDEX = """<!DOCTYPE html>
<html><head><title>Index of /lastUpdate</title></head><body>
<a href="?C=N;O=D">Name</a> <a href="?C=M;O=A">Last modified</a>
<a href="../">Parent Directory</a>
<a href="frwiki-20220301-labels.ttl.bz2">frwiki-20220301-labels.ttl.bz2</a>
<a href="frwiki-20220301-infobox-properties.ttl.bz2">frwiki-20220301-infobox-properties.ttl.bz2</a>
<a href="./frwiki-20220301-labels.ttl.bz2">again</a>
<a href="https://dumps.example/lastUpdate/frwiki-20220301-abstracts.ttl.gz">abstracts</a>
<a href="frwiki-20220301-labels.ttl.bz2.md5">checksum</a>
<a href="frwiki-20220301-labels.nt.bz2">another format</a>
<a href="README.txt">README.txt</a>
<a name="bottom"></a>
</body></html>
"""


def serve(html, final=None):
    """A fetch that answers `html` for any address, and records the addresses asked for."""
    asked = []

    def fetch(address):
        asked.append(address)
        return final or address, html

    fetch.asked = asked
    return fetch


def run(argv, fetch):
    out, err = io.StringIO(), io.StringIO()
    code = list_dumps.main(argv, fetch=fetch, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def test_the_index_gives_each_turtle_file_once_as_an_absolute_address_sorted():
    code, out, err = run([FOLDER], serve(INDEX))
    assert (code, err) == (0, "")
    assert out.splitlines() == [
        "https://dumps.example/lastUpdate/frwiki-20220301-abstracts.ttl.gz",
        "https://dumps.example/lastUpdate/frwiki-20220301-infobox-properties.ttl.bz2",
        "https://dumps.example/lastUpdate/frwiki-20220301-labels.ttl.bz2",
    ]


def test_a_folder_address_without_its_final_slash_still_resolves_inside_the_folder():
    fetch = serve('<a href="labels.ttl.bz2">labels</a>')
    code, out, _ = run(["https://dumps.example/lastUpdate"], fetch)
    assert code == 0 and fetch.asked == ["https://dumps.example/lastUpdate/"]
    assert out.splitlines() == ["https://dumps.example/lastUpdate/labels.ttl.bz2"]


def test_links_resolve_against_the_address_reached_after_a_redirect():
    fetch = serve('<a href="labels.ttl.gz">labels</a>', final="https://mirror.example/2022-03-01/")
    code, out, _ = run([FOLDER], fetch)
    assert code == 0 and out.splitlines() == ["https://mirror.example/2022-03-01/labels.ttl.gz"]


def test_an_index_without_any_turtle_file_is_a_failure():
    code, out, err = run([FOLDER], serve('<a href="README.txt">README</a> <a href="labels.nt.bz2">labels</a>'))
    assert code == 1 and out == ""
    assert err == f"FAILED: {FOLDER}: the index lists no .ttl.bz2 or .ttl.gz file\n"


@pytest.mark.parametrize("error", [
    urllib.error.HTTPError(FOLDER, 404, "Not Found", None, None),
    urllib.error.URLError("Name or service not known"),
    TimeoutError("timed out"),
    UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
])
def test_an_index_that_cannot_be_read_is_a_failure_that_names_the_folder(error):
    def fetch(address):
        raise error

    code, out, err = run([FOLDER], fetch)
    assert code == 1 and out == ""
    assert err.startswith(f"FAILED: {FOLDER}: the index cannot be read (")


@pytest.mark.parametrize("argv", [[], [FOLDER, FOLDER]])
def test_anything_but_one_address_is_a_usage_error(argv):
    code, out, err = run(argv, serve(INDEX))
    assert code == 2 and out == "" and err.startswith("Usage: list_dumps.py FOLDER_ADDRESS")


@pytest.mark.parametrize("address", ["ftp://dumps.example/lastUpdate/", "dumps.example/lastUpdate/", "file:///tmp/"])
def test_an_address_that_is_not_http_is_refused_before_any_read(address):
    fetch = serve(INDEX)
    code, out, err = run([address], fetch)
    assert code == 1 and out == "" and fetch.asked == []
    assert "not an http:// or https:// address" in err


def test_the_real_fetch_reads_a_local_index_and_its_final_address(tmp_path):
    """The network function itself, on a file:// address: no test goes online."""
    page = tmp_path / "index.html"
    page.write_text('<a href="labels.ttl.bz2">labels</a>', encoding="utf-8")
    address, html = list_dumps.fetch(page.as_uri())
    assert address == page.as_uri() and "labels.ttl.bz2" in html


class Trickle:
    """An answer that comes in small chunks, while a fake clock moves ten seconds per chunk."""

    def __init__(self, chunks):
        self.chunks = list(chunks)
        self.now = 0.0

    def read1(self, size):
        self.now += 10
        return self.chunks.pop(0) if self.chunks else b""

    def clock(self):
        return self.now


def trickling_server(length):
    """A local HTTP server that announces `length` bytes, then sends one byte every 20 ms. Its address, then a function
    that stops it."""
    import threading
    import time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", str(length))
            self.end_headers()
            try:
                for _ in range(length):
                    self.wfile.write(b"x")
                    self.wfile.flush()
                    time.sleep(0.02)
            except OSError:
                pass

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_address[1]}/", lambda: (server.shutdown(), server.server_close())


def test_a_real_answer_sent_byte_by_byte_stops_at_the_deadline():
    """A server that sends its answer byte by byte stops at the deadline: with response.read(64 KiB), each byte would
    come within the timeout of urlopen, and 10,000 bytes would take 200 s before the deadline is checked."""
    import time
    import urllib.request
    address, stop = trickling_server(10_000)
    try:
        with urllib.request.urlopen(address, timeout=5) as response:
            started = time.monotonic()
            with pytest.raises(TimeoutError, match="did not arrive in 0.3 s"):
                list_dumps.read_within(response, 0.3)
            assert time.monotonic() - started < 2
    finally:
        stop()


def test_a_whole_answer_within_the_deadline_is_read():
    answer = Trickle([b"<a ", b"href=x>"])
    assert list_dumps.read_within(answer, 60, clock=answer.clock) == b"<a href=x>"


def test_an_answer_that_trickles_past_the_deadline_stops_the_download():
    answer = Trickle([b"x"] * 100)
    with pytest.raises(TimeoutError, match="did not arrive in 60 s"):
        list_dumps.read_within(answer, 60, clock=answer.clock)
