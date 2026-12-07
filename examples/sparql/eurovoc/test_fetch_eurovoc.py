from fetch_eurovoc import construct_query, pages


def test_pages_cover_each_predicate():
    assert pages({"a": 5, "b": 2}, size=2) == [("a", 0), ("a", 2), ("a", 4), ("b", 0)]


def test_query_is_paged_on_one_predicate():
    q = construct_query("http://x/p", 400, size=200)
    assert "<http://x/p>" in q and "LIMIT 200 OFFSET 400" in q and "GRAPH <http://eurovoc.europa.eu/100141>" in q


def test_ordered_query_for_stable_paging():
    assert "ORDER BY ?s ?o LIMIT" in construct_query("http://x/p", 0, ordered=True)
    assert "ORDER BY" not in construct_query("http://x/p", 0)


def test_partitions_cover_every_subject_once():
    import re
    from fetch_eurovoc import partition_queries
    qs = partition_queries("http://x/p")
    subjects = ["http://eurovoc.europa.eu/1a", "http://eurovoc.europa.eu/Z", "http://eurovoc.europa.eu/_x",
                "http://other.example/s"]
    for subj in subjects:
        hits = 0
        for q in qs:
            m = re.search(r'STRSTARTS\(STR\(\?s\), "([^"]*)"\)', q)
            if m:
                hits += subj.startswith(m.group(1))
            else:
                pat = re.search(r'REGEX\(STR\(\?s\), "([^"]*)"\)', q).group(1)
                hits += not re.search(pat, subj)
        assert hits == 1, subj


def test_a_download_that_misses_triples_ends_in_failure(tmp_path, monkeypatch, capsys):
    """The file is read back to check that nothing is missing: a count short of the expected one ends the script in
    failure, so an incomplete EuroVoc never passes for a whole one."""
    import fetch_eurovoc
    monkeypatch.setattr(fetch_eurovoc, "PAUSE_SECONDS", 0)
    (tmp_path / "predicates.csv").write_text("p,n\nhttp://e/p,3\nhttp://e/q,1\n")
    served = [b"<http://e/a> <http://e/p> <http://e/b> .\n<http://e/a> <http://e/p> <http://e/c> .\n"
              b"<http://e/a> <http://e/q> <http://e/b> .\n"]
    monkeypatch.setattr(fetch_eurovoc, "get", lambda query, accept: served[0])
    assert fetch_eurovoc.main(tmp_path) == 1
    # The failure says what is missing, which predicates came up short, and the command that downloads them again.
    out = capsys.readouterr().out
    assert (f"FAILED: {tmp_path / 'eurovoc.nt'} holds 3 distinct triples instead of 4. Download the incomplete "
            "predicates again, in a stable order:") in out
    assert "  http://e/p: 2 of 3\n" in out and "http://e/q:" not in out
    assert f"fetch_eurovoc.py {tmp_path} http://e/p\n" in out
    served[0] += b"<http://e/a> <http://e/p> <http://e/d> .\n"
    assert fetch_eurovoc.main(tmp_path) == 0

def test_a_download_with_more_triples_than_counted_asks_to_count_again(tmp_path, monkeypatch, capsys):
    """No predicate is short: an empty re-download command would fetch everything again, so the script says the
    endpoint changed and offers no command."""
    import fetch_eurovoc
    monkeypatch.setattr(fetch_eurovoc, "PAUSE_SECONDS", 0)
    (tmp_path / "predicates.csv").write_text("p,n\nhttp://e/p,1\n")
    monkeypatch.setattr(fetch_eurovoc, "get", lambda query, accept:
                        b"<http://e/a> <http://e/p> <http://e/b> .\n<http://e/a> <http://e/p> <http://e/c> .\n")
    assert fetch_eurovoc.main(tmp_path) == 1
    out = capsys.readouterr().out
    assert "and no predicate is short: the endpoint changed since predicates.csv was written" in out
    assert "fetch_eurovoc.py " not in out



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
    import pytest
    from fetch_eurovoc import read_within
    address, stop = trickling_server(10_000)
    try:
        with urllib.request.urlopen(address, timeout=5) as response:
            started = time.monotonic()
            with pytest.raises(TimeoutError, match="did not arrive in 0.3 s"):
                read_within(response, 0.3)
            assert time.monotonic() - started < 2
    finally:
        stop()


def test_a_whole_answer_within_the_deadline_is_read():
    from fetch_eurovoc import read_within
    answer = Trickle([b"<http://e/a> ", b"<http://e/p> <http://e/b> .\n"])
    assert read_within(answer, 600, clock=answer.clock) == b"<http://e/a> <http://e/p> <http://e/b> .\n"


def test_an_answer_that_trickles_past_the_deadline_stops_the_download():
    import pytest
    from fetch_eurovoc import read_within
    answer = Trickle([b"x"] * 100)
    with pytest.raises(TimeoutError, match="did not arrive in 600 s"):
        read_within(answer, 600, clock=answer.clock)
