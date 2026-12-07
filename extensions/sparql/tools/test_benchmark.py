"""Tests of the benchmark tool: nothing leaves the machine. The targets are fake endpoints: functions, or a small
local HTTP server on a free port for whatever depends on connections, writes and timeouts."""
import csv
import http.server
import itertools
import json
import re
import socketserver
import threading
import urllib.parse

import pytest

import common
import benchmark

QUERIES = [
    {"id": "subject", "family": "subject lookup", "text": "SELECT * { <{x}> ?p ?o }", "values": ["e:a", "e:b", "e:c"]},
    {"id": "count", "family": "aggregate", "text": "SELECT (COUNT(*) AS ?n) { ?s ?p ?o }"},
]

# the private network of the tests' fictitious installation, declared as through BENCHMARK_PRIVATE_SUFFIXES
NETWORK = [".network.example"]


def test_targets_are_read_from_the_setting():
    assert benchmark.targets("embedded=http://bridge:8080/sparql; oxigraph=http://oxi:8080/query\n") == [
        ("embedded", "http://bridge:8080/sparql"), ("oxigraph", "http://oxi:8080/query")]
    with pytest.raises(ValueError, match="unreadable target"):
        benchmark.targets("bridge")
    with pytest.raises(ValueError, match="empty"):
        benchmark.targets(" ; ")


def test_a_public_address_is_told_apart_from_the_private_network():
    assert benchmark.is_public("https://app-1234.shared.example/sparql")
    assert not benchmark.is_public("http://app-1234.m.ng-5678.network.example:8080/sparql", NETWORK)
    with pytest.raises(SystemExit, match="public address refused"):
        benchmark.main({"BENCHMARK_TARGETS": "bridge=https://app-1234.shared.example/sparql"}, send=lambda *_: (200, b"", 0))


def test_the_account_of_a_target_is_read_under_its_name():
    env = {"BENCHMARK_EMBEDDED_USER": "alice", "BENCHMARK_EMBEDDED_PASSWORD": "secret"}
    assert benchmark.account("embedded", env) == "Basic YWxpY2U6c2VjcmV0"
    assert benchmark.account("oxigraph", env) is None


def test_a_parameter_takes_another_value_at_each_run():
    assert [benchmark.expand(QUERIES[0], run) for run in range(4)] == [
        "SELECT * { <e:a> ?p ?o }", "SELECT * { <e:b> ?p ?o }", "SELECT * { <e:c> ?p ?o }", "SELECT * { <e:a> ?p ?o }"]
    assert benchmark.expand(QUERIES[1], 7) == QUERIES[1]["text"]


def test_two_answers_in_another_order_have_the_same_hash():
    one = benchmark.answer_hash(b"s,o\r\ne:a,1\r\ne:b,2\r\n")
    other = benchmark.answer_hash(b"s,o\ne:b,2\ne:a,1\n")
    assert one == other and one[0] == 2
    assert benchmark.answer_hash(b"s,o\ne:a,1\ne:b,3\n") != one
    assert benchmark.answer_hash(b"s,o\n")[0] == 0


def test_the_percentile_is_the_nearest_rank():
    values = [0.5, 0.1, 0.3, 0.2, 0.4]
    assert benchmark.percentile(values, 50) == 0.3 and benchmark.percentile(values, 95) == 0.5
    assert benchmark.percentile(list(range(1, 21)), 95) == 19 and benchmark.percentile([7], 95) == 7
    assert benchmark.percentile([], 50) is None


def fake(delays, wrong=None):
    """Fake endpoints: each target answers in a fixed time; `wrong` returns a different answer."""
    asked = []

    def send(url, text, authorization):
        asked.append((url, text))
        if url == "http://down":
            return 0, b"", 120.0
        if url == "http://refusing":
            return 400, b"execution: limit\n  reached | here", 0.5
        body = b"x\n" + text.encode() + b"\n"
        if wrong == url:
            body += b"one row too many\n"
        return 200, body, delays[url]

    return send, asked


TARGETS = [("one", "http://one", None), ("two", "http://two", None)]


def test_a_series_reads_every_value_once_then_counts_the_same_values_again():
    send, asked = fake({"http://one": 0.1, "http://two": 0.2})
    rows = []
    benchmark.series(TARGETS, QUERIES[:1], 2, send, rows.append)
    # three values: three first runs, then two counted runs, the targets alternating each time
    assert [(r["target"], r["phase"], r["run"]) for r in rows] == [
        ("one", "first", 0), ("two", "first", 0), ("one", "first", 1), ("two", "first", 1),
        ("one", "first", 2), ("two", "first", 2), ("one", "measured", 3), ("two", "measured", 3),
        ("one", "measured", 4), ("two", "measured", 4)]
    # the same value for both targets at each run; the counted runs reuse values already read
    assert [text for _, text in asked[:4]] == ["SELECT * { <e:a> ?p ?o }"] * 2 + ["SELECT * { <e:b> ?p ?o }"] * 2
    assert [text for _, text in asked[6:8]] == ["SELECT * { <e:a> ?p ?o }"] * 2
    assert rows[0]["rows"] == 1 and rows[0]["hash"] == rows[1]["hash"] and rows[0]["seconds"] == 0.1
    # a query without a parameter has only one first run
    rows = []
    benchmark.series(TARGETS, QUERIES[1:], 2, send, rows.append)
    assert [r["phase"] for r in rows if r["target"] == "one"] == ["first", "measured", "measured"]


def test_the_summary_gives_the_median_and_tells_when_answers_differ():
    send, _ = fake({"http://one": 0.1, "http://two": 0.25}, wrong="http://two")
    rows = []
    benchmark.series(TARGETS, QUERIES, 3, send, rows.append)
    text = benchmark.summary(rows, [], ["one", "two"])
    assert "| subject | subject lookup | 0.100 (0.100) | 0.250 (0.250) | 1 to 2 | **no** |" in text
    assert "## First read of each value" in text and "| count | 0.100 (0.100) | 0.250 (0.250) |" in text
    same, _ = fake({"http://one": 0.1, "http://two": 0.25})
    rows = []
    benchmark.series(TARGETS, QUERIES, 3, same, rows.append)
    assert "| count | aggregate | 0.100 (0.100) | 0.250 (0.250) | 1 | yes |" in benchmark.summary(rows, [], ["one", "two"])


def test_the_same_number_of_rows_written_differently_is_not_a_disagreement():
    def send(url, text, authorization):
        return 200, (b"x\n2.0\n" if url == "http://one" else b"x\n2\n"), 0.1

    rows = []
    benchmark.series(TARGETS, QUERIES[1:], 2, send, rows.append)
    assert "| 1 | same row count, written differently |" in benchmark.summary(rows, [], ["one", "two"])


def test_a_target_that_does_not_answer_is_a_failure_not_a_fast_answer():
    send, _ = fake({"http://one": 0.1})
    rows = []
    benchmark.series([("one", "http://one", None), ("down", "http://down", None)], QUERIES[1:], 2, send, rows.append)
    assert [r["status"] for r in rows if r["target"] == "down"] == [0, 0, 0]
    text = benchmark.summary(rows, [], ["one", "down"])
    assert "| count | aggregate | 0.100 (0.100) | failed |  | not compared |" in text
    assert "failed (0)" in text


def test_a_failure_keeps_what_the_target_answered():
    send, _ = fake({"http://one": 0.1})
    rows = []
    benchmark.series([("one", "http://one", None), ("refusing", "http://refusing", None)], QUERIES[1:], 2, send, rows.append)
    assert [r["error"] for r in rows if r["target"] == "refusing"] == ["execution: limit reached | here"] * 3
    assert all(r["error"] == "" for r in rows if r["target"] == "one")
    text = benchmark.summary(rows, [], ["one", "refusing"])
    assert "## Failures" in text and "| count | refusing | 400 | 3 | execution: limit reached / here |" in text


def empty_on(url):
    """Fake endpoints: `url` answers a CSV header without any row, as on an empty default graph; the others answer
    one row."""
    def send(target_url, text, authorization):
        return 200, (b"x\n" if target_url == url else b"x\n" + text.encode() + b"\n"), 0.1

    return send


def test_a_first_run_without_any_row_stops_the_series_and_says_why():
    rows = []
    with pytest.raises(SystemExit) as stop:
        benchmark.series(TARGETS, QUERIES, 2, empty_on("http://two"), rows.append)
    message = str(stop.value)
    assert "query subject answered no row on two (first run 0)" in message
    assert "BRIDGE_UNION_DEFAULT_GRAPH=1" in message and "data are not loaded" in message
    assert '"may_be_empty": true' in message
    # the empty run is recorded, then nothing else is sent
    assert [(r["target"], r["run"], r["rows"]) for r in rows] == [("one", 0, 1), ("two", 0, 0)]


def test_a_first_run_without_any_row_stops_the_whole_benchmark(tmp_path):
    queries = tmp_path / "queries.json"
    queries.write_text(json.dumps(QUERIES))
    env = {"BENCHMARK_TARGETS": "one=http://one:8080/sparql", "BENCHMARK_QUERIES_FILE": str(queries),
           "BENCHMARK_RUNS": "2", "BENCHMARK_CLIENTS": "2", "TMPDIR": str(tmp_path)}
    with pytest.raises(SystemExit, match="query subject answered no row on one"):
        benchmark.main(env, empty_on("http://one:8080/sparql"), lambda text: None)
    assert not (tmp_path / "throughput.csv").exists() and not (tmp_path / "summary.md").exists()


def test_a_query_declared_as_maybe_empty_is_measured_when_its_answer_is_empty():
    words = {"id": "words", "family": "word search", "text": "SELECT ?s { ?s <urn:w> \"{x}\" }", "values": ["a", "b"],
             "may_be_empty": True}
    rows = []
    benchmark.series(TARGETS, [words], 2, empty_on("http://two"), rows.append)
    assert len(rows) == 8 and {r["rows"] for r in rows if r["target"] == "two"} == {0}
    assert {r["hash"] for r in rows if r["target"] == "two"} == {benchmark.answer_hash(b"x\n")[1]}
    # declared false, or not declared: the same stop
    undeclared = {key: value for key, value in words.items() if key != "may_be_empty"}
    for query in ({**words, "may_be_empty": False}, undeclared):
        with pytest.raises(SystemExit, match="query words answered no row on two"):
            benchmark.series(TARGETS, [query], 2, empty_on("http://two"), [].append)


def test_an_empty_counted_run_or_a_failure_does_not_stop_the_series():
    """Only a first run answered with status 200 and no row stops the series. A failure is recorded with its status,
    and the series goes on."""
    answers = itertools.chain([(200, b"x\n1\n", 0.1)], itertools.repeat((200, b"x\n", 0.1)))
    rows = []
    benchmark.series(TARGETS[:1], QUERIES[1:], 2, lambda *_: next(answers), rows.append)
    assert [(r["phase"], r["rows"]) for r in rows] == [("first", 1), ("measured", 0), ("measured", 0)]
    send, _ = fake({"http://one": 0.1})
    rows = []
    benchmark.series([("refusing", "http://refusing", None)], QUERIES[1:], 2, send, rows.append)
    assert [r["status"] for r in rows] == [400, 400, 400]


def test_a_query_with_rows_keeps_its_row_count_and_hash():
    rows = []
    benchmark.series(TARGETS, QUERIES[1:], 1, empty_on(None), rows.append)
    expected = benchmark.answer_hash(b"x\n" + QUERIES[1]["text"].encode() + b"\n")
    assert expected[0] == 1 and {(r["rows"], r["hash"]) for r in rows} == {expected}


def counting(value):
    """A fake endpoint whose `COUNT` answers `value`, as an engine writes it in CSV."""
    return lambda url, text, authorization: (200, f"n\r\n{value}\r\n".encode(), 0.1)


def test_a_count_of_zero_stops_the_series_like_an_empty_answer():
    for value in ("0", "0.0"):
        rows = []
        with pytest.raises(SystemExit) as stop:
            benchmark.series(TARGETS, QUERIES[1:], 2, counting(value), rows.append)
        assert "query count answered a single row of zeros on one (first run 0)" in str(stop.value)
        assert "BRIDGE_UNION_DEFAULT_GRAPH=1" in str(stop.value) and '"may_be_empty": true' in str(stop.value)
        # recorded with its usual row count and hash, then nothing else is sent
        digest = benchmark.answer_hash(f"n\n{value}\n".encode())[1]
        assert [(r["target"], r["rows"], r["hash"]) for r in rows] == [("one", 1, digest)]
    rows = []
    benchmark.series(TARGETS, [{**QUERIES[1], "may_be_empty": True}], 2, counting("0"), rows.append)
    assert len(rows) == 6


def test_a_single_row_of_empty_cells_and_zeros_is_empty():
    """`SELECT (COUNT(*) AS ?n) (MAX(?x) AS ?m)` on an empty graph answers `0,`; a row of unbound cells answers `,`."""
    for body in (b"n,m\n0,\n", b"n,m\n,\n"):
        rows = []
        with pytest.raises(SystemExit, match="query count answered a single row of zeros on one"):
            benchmark.series(TARGETS, QUERIES[1:], 1, lambda *_: (200, body, 0.1), rows.append)
        assert len(rows) == 1


def test_an_empty_answer_on_a_later_value_stops_at_that_value():
    """Every value of the first runs is checked, not only the first one."""
    def send(url, text, authorization):
        return 200, (b"x\n" if "e:c" in text else b"x\n" + text.encode() + b"\n"), 0.1

    rows = []
    with pytest.raises(SystemExit, match=r"query subject answered no row on one \(first run 2\)"):
        benchmark.series(TARGETS, QUERIES[:1], 2, send, rows.append)
    assert [(r["target"], r["run"], r["rows"]) for r in rows] == [
        ("one", 0, 1), ("two", 0, 1), ("one", 1, 1), ("two", 1, 1), ("one", 2, 0)]


def test_a_query_without_a_family_stops_the_benchmark(tmp_path):
    queries = tmp_path / "queries.json"
    queries.write_text(json.dumps([{key: value for key, value in QUERIES[1].items() if key != "family"}]))
    env = {"BENCHMARK_TARGETS": "one=http://one:8080/sparql", "BENCHMARK_QUERIES_FILE": str(queries),
           "TMPDIR": str(tmp_path)}
    with pytest.raises(SystemExit, match=r'query count has no "family" \(each query has an id, a family and a text\)'):
        benchmark.main(env, counting("20"), lambda text: None)
    assert not (tmp_path / "measurements.csv").exists()


def test_a_count_of_twenty_or_a_row_with_another_value_is_measured():
    rows = []
    benchmark.series(TARGETS, QUERIES[1:], 2, counting("20"), rows.append)
    assert len(rows) == 6 and {r["rows"] for r in rows} == {1}
    # zero beside another value, an empty cell beside a count of 20, or two rows of zeros: not empty
    for body in (b"t,n\nurn:a,0\n", b"n,m\n20,\n", b"n\n0\n0\n"):
        rows = []
        benchmark.series(TARGETS[:1], QUERIES[1:], 1, lambda *_: (200, body, 0.1), rows.append)
        assert len(rows) == 2


def test_a_maybe_empty_flag_that_is_not_a_boolean_stops_the_benchmark(tmp_path):
    queries = tmp_path / "queries.json"
    queries.write_text(json.dumps([{**QUERIES[1], "may_be_empty": "yes"}]))
    env = {"BENCHMARK_TARGETS": "one=http://one:8080/sparql", "BENCHMARK_QUERIES_FILE": str(queries),
           "TMPDIR": str(tmp_path)}
    with pytest.raises(SystemExit, match=r'"may_be_empty" is true or false, nothing else \(query count\)'):
        benchmark.main(env, empty_on(None), lambda text: None)


def test_throughput_counts_requests_failures_and_rate():
    send, asked = fake({"http://one": 0.01})
    ticks = iter([10.0, 12.0])
    rate = benchmark.throughput(TARGETS[0], QUERIES, 4, send, clock=lambda: next(ticks))
    assert rate == {"target": "one", "clients": 4, "queries": 8, "failures": 0, "seconds": 2.0, "per_second": 4.0,
                    "median": 0.01, "p95": 0.01}
    # each client starts from another parameter value
    assert {text for _, text in asked if "<e:" in text} == {"SELECT * { <e:a> ?p ?o }", "SELECT * { <e:b> ?p ?o }", "SELECT * { <e:c> ?p ?o }"}
    ticks = iter([0.0, 1.0])
    failed = benchmark.throughput(("down", "http://down", None), QUERIES, 2, send, clock=lambda: next(ticks))
    assert (failed["failures"], failed["per_second"], failed["median"]) == (4, 0.0, None)


def test_a_whole_run_writes_its_three_files(tmp_path):
    send, _ = fake({"http://one:8080/sparql": 0.1, "http://two:8080/query": 0.2})
    queries = tmp_path / "queries.json"
    queries.write_text(json.dumps(QUERIES))
    env = {"BENCHMARK_TARGETS": "one=http://one:8080/sparql;two=http://two:8080/query", "BENCHMARK_QUERIES_FILE": str(queries),
           "BENCHMARK_RUNS": "3", "BENCHMARK_CLIENTS": "2", "BENCHMARK_FAMILIES": "aggregate",
           "TMPDIR": str(tmp_path)}
    logged = []
    assert benchmark.main(env, send, logged.append) == tmp_path
    rows = list(csv.DictReader(open(tmp_path / "measurements.csv")))
    # a single family requested: one query, four runs, two targets
    assert len(rows) == 8 and {row["query"] for row in rows} == {"count"}
    rates = list(csv.DictReader(open(tmp_path / "throughput.csv")))
    assert [(rate["target"], rate["clients"], rate["queries"]) for rate in rates] == [("one", "2", "2"), ("two", "2", "2")]
    text = (tmp_path / "summary.md").read_text()
    assert "| count | aggregate |" in text and "## Throughput" in text
    assert any("first run" in line for line in logged)


EXAMPLE_QUERIES = benchmark.Path(benchmark.__file__).parent.parent / "docs" / "examples" / "example_queries.json"


def test_the_example_query_file_is_well_formed_and_reads_the_example_graph():
    """The product ships no query set for a real dataset, only a small example for docs/examples/example.ttl."""
    queries = json.loads(EXAMPLE_QUERIES.read_text())
    assert len(queries) >= 3 and len({query["id"] for query in queries}) == len(queries)
    assert not [query for query in queries if query["family"] == benchmark.LONG_FAMILY]
    for query in queries:
        assert "http://" not in query["text"].replace("http://example.org/", "").replace("http://www.w3.org/", ""), query["id"]
        assert query["family"] and query["text"].strip()
        # a query with a parameter has values, and the other way round
        assert ("{x}" in query["text"]) == bool(query.get("values")), query["id"]
        assert "LIMIT" in query["text"].upper() or "COUNT" in query["text"].upper() or "ASK" in query["text"].upper(), query["id"]


def test_an_address_is_public_unless_its_host_is_known_private():
    """The "public address" guard cannot be bypassed by the way the address is written, and covers the custom
    domains placed on the shared pool. It works the other way round: everything is public, except a host recognised
    as private once the address is parsed. The installation's private network is declared (BENCHMARK_PRIVATE_SUFFIXES):
    here `.network.example`, and `shared.example` stands for the shared pool."""
    public = ["http://app.shared.example/sparql", "http://APP.SHARED.EXAMPLE/sparql", "http://app.shared.example./sparql",
              "http://account:password@app.shared.example/sparql", "http://app.shared.example?x=1", "http://app.shared.example#a",
              "https://app.shared.example:443/sparql", "http://shared.example/", "http://sparql.example.org/sparql",
              "http://app.network.example@app.shared.example/", "http://app.shared.example\\@bridge.network.example/", "http://11.0.0.1/",
              "http://[2000::1]/", "ftp://bridge.network.example/", "http:///sparql", "http://bridge .network.example/", "bridge.network.example",
              "http://fake-network.example/", "http://bridge.network.example.example.org/", "http://bridge.network.example:abc/",
              "http://é.network.example/", "http://myshared.example/"]
    assert [url for url in public if not benchmark.is_public(url, NETWORK)] == []
    private = ["http://app-1234.m.ng-5678.network.example:8080/sparql", "http://APP.M.NG.NETWORK.EXAMPLE./sparql", "http://bridge:8080/sparql",
               "http://127.0.0.1:8080/sparql", "http://10.2.3.4/", "http://[::1]:7878/query", "http://localhost/",
               "http://bridge.triplestore.svc.cluster.local:8080/sparql", "http://account:secret@bridge:8080/sparql?x=1#a"]
    assert [url for url in private if benchmark.is_public(url, NETWORK)] == []
    # without a declaration, an installation's private network is public: no installation's name ending is built in
    assert benchmark.is_public("http://app-1234.m.ng-5678.network.example:8080/sparql")
    # a private host of another form is declared
    assert benchmark.is_public("http://bridge.private.example.org/")
    assert not benchmark.is_public("http://bridge.private.example.org/", ["private.example.org"])
    assert not benchmark.is_public("http://bridge.private.example.org/", [" .PRIVATE.example.org ", ""])
    assert benchmark.is_public("http://bridgeprivate.example.org/", ["private.example.org"])
    # declaring a whole top-level domain private makes nothing private, and the benchmark refuses to start
    assert benchmark.is_public("http://app.shared.example/", ["example", ".EXAMPLE"])
    with pytest.raises(SystemExit, match="BENCHMARK_PRIVATE_SUFFIXES: \"example\""):
        benchmark.main({"BENCHMARK_TARGETS": "bridge=http://bridge:8080/sparql", "BENCHMARK_PRIVATE_SUFFIXES": "network.example,example"},
                       send=lambda *_: (200, b"", 0))


def test_the_private_names_of_the_installation_have_a_strict_form():
    assert benchmark.private_suffixes("") == []
    assert benchmark.private_suffixes(" network.example , .Other.Example,") == [".network.example", ".other.example"]
    for wrong in ("example", ".example", "a..example", "-a.example", "a-.example", "a_b.example", "é.example", "a.example/x",
                  "a.example:80", "*.a.example", "a b.example"):
        with pytest.raises(SystemExit, match="BENCHMARK_PRIVATE_SUFFIXES"):
            benchmark.private_suffixes(wrong)
    with pytest.raises(SystemExit, match="public address refused"):
        benchmark.main({"BENCHMARK_TARGETS": "bridge=http://sparql.example.org/sparql"}, send=lambda *_: (200, b"", 0))


@pytest.fixture(autouse=True)
def no_resolver(monkeypatch):
    """None of these tests queries the network: names do not resolve, except those a test provides."""
    monkeypatch.setattr(benchmark, "system_addresses", lambda host: [])


def test_every_way_of_writing_an_address_is_read_as_the_system_reads_it():
    """An IPv4 address written as a single number has no dot: it does not pass for a service on the same network.
    Every way of writing an address is brought back to the address the system reads before deciding."""
    public = ["http://2887778305:8080/sparql", "http://0xac200001/sparql", "http://0254.040.00.01/", "http://172.2097153/",
              "http://172.32.1/", "http://0xac.0x20.0x0.0x1/", "http://025410000001/", "http://[::ffff:172.32.0.1]/",
              "http://[::ffff:ac20:1]/", "http://[2002:ac20:1::1]/", "http://[64:ff9b::ac20:1]/", "http://0/", "http://0x0/",
              "http://99999999999/", "http://1.2.3.4.5/", "http://[::]/", "http://224.0.0.1/"]
    assert [url for url in public if not benchmark.is_public(url)] == []
    private = ["http://2130706433/", "http://0x7f000001:8080/", "http://127.1/", "http://0177.0.0.1/", "http://167772161/",
               "http://[::ffff:10.0.0.1]/", "http://[::ffff:127.0.0.1]:8080/", "http://[::1]/", "http://192.168.1.2/", "http://cafe:8080/"]
    assert [url for url in private if benchmark.is_public(url)] == []


def test_a_name_that_looks_private_is_judged_by_what_it_resolves_to(monkeypatch):
    """A name recognised as private by its form may designate a public address (a name without a dot completed by
    the search domain, a badly set record). If it resolves, its addresses decide."""
    names = {"bridge": ["10.2.3.4"], "showcase": ["1.2.3.4"], "mixed.network.example": ["10.0.0.1", "2000::1"],
             "internal.network.example": ["fd00::1", "10.0.0.2"]}
    resolve = lambda host: names.get(host, [])  # noqa: E731
    assert not benchmark.is_public("http://bridge:8080/sparql", resolve=resolve)
    assert benchmark.is_public("http://showcase:8080/sparql", resolve=resolve)
    assert benchmark.is_public("http://mixed.network.example/", NETWORK, resolve=resolve)
    assert not benchmark.is_public("http://internal.network.example/", NETWORK, resolve=resolve)
    assert not benchmark.is_public("http://unknown.network.example/", NETWORK, resolve=resolve)
    # a name public by its form stays public, whatever it resolves to
    assert benchmark.is_public("http://sparql.example.org/", resolve=lambda host: ["10.0.0.1"])
    # and the run itself goes through the system resolver
    monkeypatch.setattr(benchmark, "system_addresses", lambda host: ["1.2.3.4"])
    with pytest.raises(SystemExit, match="public address refused"):
        benchmark.main({"BENCHMARK_TARGETS": "bridge=http://bridge:8080/sparql"}, send=lambda *_: (200, b"", 0))


def test_the_numeric_settings_of_the_benchmark_are_finite_and_bounded():
    for name, value in (("BENCHMARK_RUNS", "nan"), ("BENCHMARK_RUNS", "0"), ("BENCHMARK_RUNS", "2.5"), ("BENCHMARK_RUNS", "-3"),
                        ("BENCHMARK_TIMEOUT_SECONDS", "inf"), ("BENCHMARK_TIMEOUT_SECONDS", "nan"), ("BENCHMARK_TIMEOUT_SECONDS", "-1"), ("BENCHMARK_TIMEOUT_SECONDS", "x")):
        with pytest.raises(SystemExit, match=name):
            benchmark.main({"BENCHMARK_TARGETS": "bridge=http://bridge:8080/sparql", "BENCHMARK_QUERIES_FILE": str(EXAMPLE_QUERIES), name: value},
                           send=lambda *_: (200, b"", 0))


# --- Test plan: kept connections, cold phase, writes, long query ---

WRITER = "Basic " + "d3JpdGVyOnNlY3JldA=="  # the "writer" account of the fake triple store
SLOW = "a query that never ends"
LATE = "a query the service cuts"


class Answers(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self):
        super().setup()
        with self.server.lock:
            self.server.connections += 1

    def do_POST(self):
        server = self.server
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        route, _, query = self.path.partition("?")
        kind = self.headers.get("Content-Type", "")
        with server.lock:
            server.seen.append((route, query, kind, body, self.headers.get("Authorization")))
            server.running += 1
            server.peak = max(server.peak, server.running)
        try:
            if route.endswith("/store") or route == "/update" or kind == "application/sparql-update":
                status, headers, text = server.write(route, query, body, self.headers.get("Authorization"))
            else:
                status, headers, text = server.read(body)
        finally:
            with server.lock:
                server.running -= 1
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(text.encode())))
        self.end_headers()
        self.wfile.write(text.encode())
        if server.hangs_up:
            # the connection is closed without the answer announcing it: the client believes it is still open
            self.close_connection = True

    def log_message(self, *args):
        pass


class Local(http.server.ThreadingHTTPServer):
    """An HTTP server on the machine, on a free port chosen by the system."""
    daemon_threads = True

    def __init__(self, handler):
        super().__init__(("127.0.0.1", 0), handler)
        threading.Thread(target=self.serve_forever, args=(0.02,), daemon=True).start()

    def server_bind(self):
        # without the host name lookup `HTTPServer` does: it queries the network, and can wait for the resolver's
        # timeout
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def stop(self):
        benchmark.hang_up()
        self.shutdown()
        self.server_close()


class Store(Local):
    """A fake local triple store: it holds graphs in memory, asks for an account to write, and can be set to refuse,
    lose updates or not answer."""

    def __init__(self):
        super().__init__(Answers)
        self.lock = threading.Lock()
        self.graphs, self.counters = {}, {}
        self.seen, self.connections, self.running, self.peak = [], 0, 0, 0
        self.script = []        # the answers set for the next `INSERT DATA`: (status, headers)
        self.lossy = False      # true: one counter update in two is acknowledged without being applied
        self.hangs_up = False   # true: each connection is closed after an answer, without announcing it
        self.release = threading.Event()
        self.raised = 0
        self.url = f"http://127.0.0.1:{self.server_port}"

    def updates(self):
        return [body for route, _, kind, body, _ in self.seen if kind == "application/sparql-update"]

    def write(self, route, query, body, authorization):
        if authorization != WRITER:
            return 403, {}, "this account cannot write"
        with self.lock:
            if route.endswith("/store"):
                graph = urllib.parse.parse_qs(query)["graph"][0]
                self.graphs.setdefault(graph, set()).update(line for line in body.split("\n") if line)
                return 204, {}, ""
            managed = re.fullmatch(r"(DROP|CLEAR|CREATE) SILENT GRAPH <([^>]+)>", body)
            if managed:
                if managed[1] == "CREATE":
                    self.graphs.setdefault(managed[2], set())
                else:
                    self.graphs.pop(managed[2], None)
                    self.counters.pop(managed[2], None)
                return 204, {}, ""
            graph = re.search(r"GRAPH <([^>]+)>", body)[1]
            if body.startswith("DELETE"):
                self.raised += 1
                if not (self.lossy and self.raised % 2 == 0):
                    self.counters[graph] += 1
                return 200, {}, ""
            if "<urn:benchmark:counter>" in body:
                self.counters[graph] = 0
                return 200, {}, ""
            if self.script:
                status, headers = self.script.pop(0)
                return status, headers, "conflicting write with another write to the same graph: nothing was written. Replay the same write after a short random wait." if status == 409 else "refused"
            self.graphs.setdefault(graph, set()).add(body)
            return 200, {}, ""

    def read(self, body):
        if SLOW in body:
            self.release.wait(10)
            return 200, {}, "n\r\n0\r\n"
        if LATE in body:
            return 504, {}, "timeout: the query ran for more than 290 s\n  (TRIPLESTORE_QUERY_TIMEOUT_SECONDS)"
        if "throttled" in body:
            return 429, {"Retry-After": "1"}, "too many queries in progress for this client"
        graph = re.search(r"GRAPH <([^>]+)>", body)
        with self.lock:
            if graph and "COUNT" in body:
                return 200, {}, f"n\r\n{len(self.graphs.get(graph[1], ())) + (graph[1] in self.counters)}\r\n"
            if graph:
                return 200, {}, "v\r\n" + (f"{self.counters[graph[1]]}\r\n" if graph[1] in self.counters else "")
        return 200, {}, "n\r\n42\r\n"


@pytest.fixture
def store():
    server = Store()
    try:
        yield server
    finally:
        server.release.set()
        server.stop()


def writer_of(store, name="bridge", graph="urn:benchmark:graph-run-bridge", **more):
    return benchmark.Writer(name, f"{store.url}/sparql", f"{store.url}/sparql", f"{store.url}/store", WRITER, graph, timeout=10, **more)


def ticking(step=0.01):
    """A test clock: it moves one step forward at each read, plus whatever it is made to wait. Fixed-length tests do
    not depend on the speed of the machine."""
    reads, waits = itertools.count(), []
    return (lambda: next(reads) * step + sum(waits)), waits.append, waits


def test_a_client_keeps_its_connection_open(store):
    answers = [benchmark.ask(f"{store.url}/sparql", "ASK {}", timeout=10) for _ in range(5)]
    assert [status for status, _, _ in answers] == [200] * 5
    assert store.connections == 1 and len(store.seen) == 5


def test_a_kept_connection_left_idle_is_opened_again(store, monkeypatch):
    assert benchmark.ask(f"{store.url}/sparql", "ASK {}", timeout=10)[0] == 200
    # the bridge closes a kept connection after 10 s without a request: past `IDLE_S`, the tool opens another one
    monkeypatch.setattr(benchmark, "IDLE_S", -1.0)
    assert benchmark.ask(f"{store.url}/sparql", "ASK {}", timeout=10)[0] == 200
    assert store.connections == 2


def test_a_read_sent_on_a_connection_the_target_closed_is_replayed_but_never_a_write(store):
    store.hangs_up = True
    assert [benchmark.ask(f"{store.url}/sparql", "ASK {}", timeout=10)[0] for _ in range(3)] == [200] * 3
    assert store.connections == 3
    # a write sent on a closed connection may have been applied: it is not replayed, it is left without an answer
    benchmark.hang_up()
    writer = writer_of(store)
    text = 'INSERT DATA { GRAPH <urn:benchmark:graph-run-bridge> { <urn:a> <urn:p> "v" } }'
    assert [writer.update(text)[0] for _ in range(2)] == [200, 0]
    assert len(store.updates()) == 1


def test_a_redirect_is_given_back_with_its_status_and_not_followed():
    class Elsewhere(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(307)
            self.send_header("Location", "http://127.0.0.1:9/elsewhere")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    server = Local(Elsewhere)
    try:
        assert benchmark.ask(f"http://127.0.0.1:{server.server_port}/sparql", "ASK {}", timeout=10)[0] == 307
    finally:
        server.stop()


def test_thirty_two_clients_run_together_and_the_failures_are_reported_by_status(store):
    queries = [{"id": "read", "family": "a", "text": "ASK {}"}, {"id": "throttled", "family": "a", "text": "ASK { <throttled> ?p ?o }"}]
    seen = {}
    send = lambda url, text, authorization: benchmark.ask(url, text, authorization, 10)  # noqa: E731
    rate = benchmark.throughput(("bridge", f"{store.url}/sparql", None), queries, 32, send, seen=seen)
    assert (rate["clients"], rate["queries"], rate["failures"]) == (32, 64, 32) and seen == {429: 32}
    # one connection per client at most, kept for its two queries
    assert len(store.seen) == 64 and store.connections <= 32
    assert benchmark.client_counts({"BENCHMARK_CLIENTS": "4,8,16,32"}) == [4, 8, 16, 32]
    text = benchmark.summary([], [rate], ["bridge"], {("bridge", 32): seen})
    assert "### Read throughput" in text and "| Target | 32 clients |" in text
    assert "32 failures out of 64 (429: 32)" in text


def test_the_summary_gives_cold_and_warm_reads_by_target_and_family():
    read = set()

    def send(url, text, authorization):
        first = (url, text) not in read
        read.add((url, text))
        slow = 2.0 if url == "http://one" else 4.0
        return 200, b"x\n1\n", slow if first else slow / 10

    rows = []
    benchmark.series(TARGETS, QUERIES, 4, send, rows.append)
    text = benchmark.summary(rows, [], ["one", "two"])
    cold = text[text.index("### Cold reads"):text.index("### Warm reads")]
    warm = text[text.index("### Warm reads"):text.index("## Reads in detail")]
    for part in (cold, warm):
        assert "| Target | subject lookup | aggregate |" in part
    # one row per target, median and 95th percentile per family, the two phases apart
    assert "| one | 2.000 (2.000) | 2.000 (2.000) |" in cold and "| two | 4.000 (4.000) | 4.000 (4.000) |" in cold
    assert "| one | 0.200 (0.200) | 0.200 (0.200) |" in warm and "| two | 0.400 (0.400) | 0.400 (0.400) |" in warm
    # a failure shows in its family
    rows[0]["status"] = 0
    assert "| one | 2.000 (2.000)<br>1 failures | 2.000 (2.000) |" in benchmark.summary(rows, [], ["one", "two"])


def test_a_test_graph_outside_the_prefix_is_refused(store):
    assert benchmark.target_graph("run 1/evening", "embedded") == "urn:benchmark:graph-run-1-evening-embedded"
    for graph in ("urn:graph:example", "urn:graph:other", "urn:benchmark:graph-", "", None, "urn:benchmark:graphs",
                  "urn:benchmark:graph-x> } ; DROP ALL #", "URN:BENCHMARK:GRAPH-x", "urn:benchmark:counter",
                  "urn:graph:benchmark-x", " urn:benchmark:graph-x", "urn:benchmark:graph-x\n"):
        with pytest.raises(ValueError, match="graph refused"):
            benchmark.guarded(graph)
        with pytest.raises(ValueError, match="graph refused"):
            writer_of(store, graph=graph)
    writer = writer_of(store)
    # a write that targets another graph, or names none, does not go out
    for text in ('INSERT DATA { GRAPH <urn:graph:example> { <urn:a> <urn:p> "v" } }', "DROP ALL", "CLEAR DEFAULT",
                 'INSERT DATA { <urn:a> <urn:p> "v" }', "DROP SILENT GRAPH <urn:graph:other>",
                 'INSERT DATA { GRAPH <urn:benchmark:graph-run-bridge> { <urn:a> <urn:p> 1 } } ; DROP GRAPH <urn:graph:example>'):
        with pytest.raises(ValueError, match="write refused"):
            writer.update(text)
    # a graph changed afterwards does not get through either
    writer.graph = "urn:graph:example"
    with pytest.raises(ValueError):
        writer.update("DROP SILENT GRAPH <urn:graph:example>")
    with pytest.raises(ValueError):
        writer.upload("<urn:a> <urn:p> 1 .\n")
    assert store.seen == []


def test_the_write_addresses_follow_the_read_address_or_a_setting():
    assert benchmark.write_addresses("embedded", "http://bridge:8080/sparql", {}) == ("http://bridge:8080/sparql", "http://bridge:8080/store")
    assert benchmark.write_addresses("native", "http://bridge:8080/greycat/sparql", {}) == (
        "http://bridge:8080/greycat/sparql", "http://bridge:8080/greycat/store")
    assert benchmark.write_addresses("oxigraph", "http://oxi:8080/query", {}) == ("http://oxi:8080/update", "http://oxi:8080/store")
    env = {"BENCHMARK_OXI_ALONE_UPDATE_URL": "http://writer:7878/update", "BENCHMARK_OXI_ALONE_STORE_URL": "http://writer:7878/store"}
    assert benchmark.write_addresses("oxi-alone", "http://oxi:8080/query", env) == ("http://writer:7878/update", "http://writer:7878/store")
    env = {"BENCHMARK_BRIDGE_WRITER_USER": "writer", "BENCHMARK_BRIDGE_WRITER_PASSWORD": "secret", "BENCHMARK_BRIDGE_PASSWORD": "other"}
    assert benchmark.account("bridge", env, "WRITER_") == WRITER and benchmark.account("bridge", env) != WRITER
    assert benchmark.account("oxigraph", env, "WRITER_") is None


def test_a_public_write_address_is_refused_before_anything_is_sent(store, tmp_path):
    env = {"BENCHMARK_TARGETS": f"bridge={store.url}/sparql", "BENCHMARK_WRITES": "1", "TMPDIR": str(tmp_path),
           "BENCHMARK_QUERIES_FILE": str(EXAMPLE_QUERIES),
           "BENCHMARK_BRIDGE_WRITER_USER": "writer", "BENCHMARK_BRIDGE_WRITER_PASSWORD": "secret"}
    for name in ("BENCHMARK_BRIDGE_UPDATE_URL", "BENCHMARK_BRIDGE_STORE_URL"):
        with pytest.raises(SystemExit, match="public address refused: https://app-1234.shared.example/"):
            benchmark.main({**env, name: "https://app-1234.shared.example/sparql"}, log=lambda _: None)
    # the settings of the writes and of the long query are read before the first query too
    for name, value in (("BENCHMARK_WRITES", "yes"), ("BENCHMARK_LONG_QUERY", "yes"), ("BENCHMARK_SKIP_READS", "no"), ("BENCHMARK_WRITE_SECONDS", "nan"),
                        ("BENCHMARK_WRITE_CLIENTS", "1;4"), ("BENCHMARK_WRITE_CLIENTS", "100"), ("BENCHMARK_WRITE_BATCH_TRIPLES", "-1"),
                        ("BENCHMARK_LONG_QUERY_TIMEOUT_SECONDS", "inf"), ("BENCHMARK_LONG_QUERY_THRESHOLD_SECONDS", "x")):
        with pytest.raises(SystemExit, match=name):
            benchmark.main({**env, name: value}, log=lambda _: None)
    assert store.seen == []


def test_the_write_tests_run_in_the_test_graph_and_leave_nothing(store, tmp_path):
    env = {"BENCHMARK_TARGETS": f"bridge={store.url}/sparql;oxi={store.url}/query", "RESULTS_SUBFOLDER": "e1", "TMPDIR": str(tmp_path),
           "BENCHMARK_SKIP_READS": "1", "BENCHMARK_WRITES": "1", "BENCHMARK_WRITE_CLIENTS": "1,4", "BENCHMARK_WRITE_SECONDS": "0.2",
           "BENCHMARK_WRITE_BATCH_TRIPLES": "50", "BENCHMARK_BRIDGE_WRITER_USER": "writer", "BENCHMARK_BRIDGE_WRITER_PASSWORD": "secret"}
    logged = []
    benchmark.main(env, log=logged.append)
    graph = "urn:benchmark:graph-e1-bridge"
    # a target without a write account is skipped, and this is reported: nothing is sent to it
    assert any("writes of oxi skipped: no write account" in line for line in logged)
    assert all(route in ("/sparql", "/store") for route, *_ in store.seen)
    # everything happened in the target's test graph, created at the start, emptied and dropped at the end
    updates = store.updates()
    assert updates[:2] == [f"DROP SILENT GRAPH <{graph}>", f"CREATE SILENT GRAPH <{graph}>"]
    assert updates[-2:] == [f"CLEAR SILENT GRAPH <{graph}>", f"DROP SILENT GRAPH <{graph}>"]
    assert {named for text in updates for named in re.findall(r"GRAPH <([^>]*)>", text)} == {graph}
    assert [query for route, query, *_ in store.seen if route == "/store"] == ["graph=urn%3Abenchmark%3Agraph-e1-bridge"]
    assert store.graphs == {} and store.counters == {}
    rows = list(csv.DictReader(open(tmp_path / "writes.csv")))
    assert [(row["target"], row["test"], row["clients"]) for row in rows] == [("bridge", "throughput", "1"), ("bridge", "throughput", "4"), ("bridge", "batch", "1")]
    inserts = [text for text in updates if text.startswith("INSERT DATA") and "counter" not in text]
    # each write adds a distinct triple, and reading back finds as many triples as acknowledged writes
    assert len(set(inserts)) == len(inserts) == sum(int(row["acknowledged"]) for row in rows[:2]) > 0
    assert all(row["gap"] == "0" and row["reread"] == row["acknowledged"] == row["sent"] for row in rows)
    assert (rows[2]["sent"], rows[2]["detail"]) == ("50", "status 204")
    correctness = list(csv.DictReader(open(tmp_path / "correctness.csv")))
    assert len(correctness) == 1 and correctness[0]["verdict"] == "correct" and correctness[0]["clients"] == "4"
    assert correctness[0]["value"] == correctness[0]["acknowledged"] == str(store.raised) and correctness[0]["values"] == "1"
    text = (tmp_path / "summary.md").read_text()
    assert "### Writes" in text and "| Target | 1 client | 4 clients | Batch in one request | State |" in text
    assert "no refusal<br>read back: " in text and "50 triples in " in text and "no gap" in text
    assert f"test graph {graph} emptied and dropped |" in text
    assert "| oxi |  |  |  | skipped: no write account for this target |" in text
    assert "### Write correctness" in text and f"| bridge | 4 | {store.raised} | {store.raised} | 1 | correct |" in text
    # the usual files keep their columns
    assert open(tmp_path / "measurements.csv").read().strip() == ",".join(benchmark.FIELDS)
    assert open(tmp_path / "throughput.csv").read().strip() == "target,clients,queries,failures,seconds,per_second,median,p95"


def test_writes_stay_off_unless_asked(store, tmp_path):
    queries = tmp_path / "queries.json"
    queries.write_text(json.dumps(QUERIES[1:] + [{"id": "long-count", "family": "long", "text": "SELECT (COUNT(*) AS ?n) { ?a ?p ?b . ?c ?p ?b }"}]))
    env = {"BENCHMARK_TARGETS": f"bridge={store.url}/sparql", "TMPDIR": str(tmp_path), "BENCHMARK_QUERIES_FILE": str(queries), "BENCHMARK_RUNS": "1",
           "BENCHMARK_CLIENTS": "2", "BENCHMARK_BRIDGE_WRITER_USER": "writer", "BENCHMARK_BRIDGE_WRITER_PASSWORD": "secret"}
    benchmark.main(env, log=lambda _: None)
    # no write and no long query without BENCHMARK_WRITES=1 and BENCHMARK_LONG_QUERY=1: the long family runs neither in series
    # nor for throughput
    assert {kind for _, _, kind, _, _ in store.seen} == {"application/sparql-query"}
    assert {body for _, _, _, body, _ in store.seen} == {QUERIES[1]["text"]} and len(store.seen) == 4
    assert not (tmp_path / "writes.csv").exists() and not (tmp_path / "long_query.csv").exists()
    assert "long-count" not in (tmp_path / "measurements.csv").read_text()


def test_a_target_whose_test_graph_cannot_be_made_is_skipped_and_reported(store):
    writer = benchmark.Writer("bridge", f"{store.url}/sparql", f"{store.url}/sparql", f"{store.url}/store", "Basic cmVhZGVyOm0=",
                              "urn:benchmark:graph-run-bridge", timeout=10)
    logged = []
    found = benchmark.write_tests(writer, [1, 4], 0.2, 50, logged.append)
    assert found["rates"] == [] and found["counter"] is None
    assert found["state"] == ("skipped: the test graph could not be created "
                              "(\"DROP SILENT GRAPH <urn:benchmark:graph-run-bridge>\": status 403 this account cannot write)")
    assert any("skipped" in line for line in logged)
    # no write test went out: the refused creation, then the two clean-up steps
    assert [text.split()[0] for text in store.updates()] == ["DROP", "CLEAR", "DROP"]


def test_the_test_graph_is_emptied_and_dropped_even_after_an_error(store):
    def breaking(url, body, headers, timeout=120, replay=True, **more):
        if b":c0:n3>" in body:
            raise RuntimeError("failure in the middle of the test")
        return benchmark.call(url, body, headers, timeout, replay, **more)

    graph = "urn:benchmark:graph-run-bridge"
    with pytest.raises(RuntimeError, match="failure in the middle"):
        benchmark.write_tests(writer_of(store, post=breaking), [1], 30, 50)
    updates = store.updates()
    assert len(updates) == 2 + 3 + 2 and updates[-2:] == [f"CLEAR SILENT GRAPH <{graph}>", f"DROP SILENT GRAPH <{graph}>"]
    assert store.graphs == {}
    # a refused clean-up is reported in plain words, with the name of the graph to drop by hand
    def refusing(url, body, headers, timeout=120, replay=True, **more):
        if body.startswith((b"CLEAR", b"DROP")) and store.graphs:
            # a non-ASCII answer, decoded as UTF-8
            return 503, b"the graph is held, na\xc3\xafve retry refused", 0.01, {}
        return benchmark.call(url, body, headers, timeout, replay, **more)

    logged = []
    found = benchmark.write_tests(writer_of(store, post=refusing), [], 0.1, 0, logged.append)
    assert found["state"].startswith(f"WARNING: graph {graph} could not be dropped, drop it by hand")
    assert "status 503 the graph is held, naïve retry refused" in found["state"] and any("WARNING" in line for line in logged)


def test_a_wrong_counter_is_detected_and_reported(store):
    writer = writer_of(store)
    clock, sleep, _ = ticking()
    row = benchmark.counter(writer, 2, 1.0, clock, sleep)
    assert row["verdict"] == "correct" and row["value"] == row["acknowledged"] == store.raised > 2 and row["values"] == 1
    # a target that acknowledges one update in two without applying it: the counter does not equal the acknowledged count
    store.lossy, store.raised = True, 0
    clock, sleep, _ = ticking()
    row = benchmark.counter(writer, 2, 1.0, clock, sleep)
    assert row["acknowledged"] == store.raised and row["value"] == store.counters[writer.graph] < row["acknowledged"]
    assert row["verdict"] == f"WRONG: {row['acknowledged']} updates acknowledged, counter at {row['value']}"
    text = benchmark.summary([], [], ["bridge"], written={"bridge": {"rates": [], "counter": row, "state": "graph dropped"}})
    assert f"| bridge | 2 | {row['acknowledged']} | {row['value']} | 1 | WRONG: " in text
    # several values at once, or none left: reported too
    for values, said in (([3, 7], "counter at 3 to 7, 2 values at once"), ([], "counter at none, 0 values at once")):
        writer.counter_values = lambda values=values: values
        clock, sleep, _ = ticking()
        assert benchmark.counter(writer, 1, 0.2, clock, sleep)["verdict"].endswith(said)
    # an unreadable counter is not called correct
    writer.counter_values = lambda: None
    clock, sleep, _ = ticking()
    assert benchmark.counter(writer, 1, 0.2, clock, sleep)["verdict"] == "not checked: the counter could not be read back"


def test_an_update_without_a_sure_answer_is_not_called_a_wrong_counter(store):
    answers = iter([504, 200, 200])

    def unsure(url, body, headers, timeout=120, replay=True, **more):
        status, content, seconds, said = benchmark.call(url, body, headers, timeout, replay, **more)
        # the bridge answers 504 to an update that GreyCat did apply
        return (next(answers, 200) if body.startswith(b"DELETE") else status), content, seconds, said

    clock, sleep, _ = ticking(0.1)
    row = benchmark.counter(writer_of(store, post=unsure), 1, 1.0, clock, sleep)
    assert row["uncertain"] == 1 and row["value"] == row["acknowledged"] + 1
    assert row["verdict"] == "correct if 1 of the 1 updates without a sure answer were applied"


def test_a_retry_after_is_respected_without_going_past_the_end_of_the_test(store):
    writer = writer_of(store)
    text_of = lambda client, number: f'INSERT DATA {{ GRAPH <{writer.graph}> {{ <urn:s{number}> <urn:p> "v" }} }}'  # noqa: E731
    store.script = [(503, {"Retry-After": "7"})]
    clock, sleep, waits = ticking()
    sent, messages = benchmark.writes(writer, 1, 10.0, text_of, clock, sleep)
    # the client waits the 7 seconds requested, then resumes: no other wait
    assert waits == [7] and [status for status, _ in sent][:2] == [503, 200] and len(sent) > 2 and messages == {503: "refused"}
    # a requested wait longer than the test: the client waits until the end of the test, no more, and writes no more
    store.script = [(503, {"Retry-After": "60"})]
    clock, sleep, waits = ticking()
    sent, _ = benchmark.writes(writer, 1, 10.0, text_of, clock, sleep)
    assert [status for status, _ in sent] == [503] and len(waits) == 1 and 9 < waits[0] <= 10
    # without `Retry-After`, a refusal is followed by a short moment: a target that refuses everything is not hammered
    store.script = [(429, {}), (429, {"Retry-After": "soon"})]
    clock, sleep, waits = ticking()
    benchmark.writes(writer, 1, 1.0, text_of, clock, sleep)
    assert waits == [benchmark.REFUSED_PAUSE_S] * 2
    assert benchmark.retry_after({"retry-after": " 12 "}) == 12 and benchmark.retry_after({}) == 0 and benchmark.retry_after({"retry-after": "-3"}) == 0


def test_refused_writes_are_counted_by_status_and_are_not_failures_of_the_tool(store):
    writer = writer_of(store)
    store.script = [(409, {"Retry-After": "1"}), (503, {"Retry-After": "1"}), (409, {}), (429, {}), (500, {})]
    clock, sleep, _ = ticking()
    row = benchmark.write_rate(writer, 1, 5.0, clock, sleep)
    assert (row["refused_409"], row["refused_429"], row["refused_503"], row["others"]) == (2, 1, 1, 1) and row["detail"] == "500 × 1 (refused)"
    assert row["sent"] == row["acknowledged"] + 5 and row["acknowledged"] > 0
    # only the acknowledged writes are in the graph: reading back confirms it
    assert row["reread"] == row["acknowledged"] == len(store.graphs[writer.graph]) and row["gap"] == 0
    assert row["per_second"] > 0 and row["median"] is not None
    found = {"rates": [row], "counter": None, "state": "graph dropped"}
    text = benchmark.summary([], [], ["bridge"], written={"bridge": found})
    assert "2 refused with 409, 1 refused with 429, 1 refused with 503, 1 other answers: 500 × 1 (refused)" in text
    # a gap between reading back and the acknowledged writes is reported
    store.graphs[writer.graph].add("a triple from elsewhere during the test")
    lost = dict(row, reread=row["reread"] + 1, gap=1)
    assert "**gap of 1**" in benchmark.summary([], [], ["bridge"], written={"bridge": {**found, "rates": [lost]}})
    unread = dict(row, reread="", gap="")
    assert "could not read back" in benchmark.summary([], [], ["bridge"], written={"bridge": {**found, "rates": [unread]}})


def test_a_long_query_that_completes_and_one_that_is_cut(store, tmp_path):
    target = ("bridge", f"{store.url}/sparql", None)
    ended = benchmark.long_run(target, {"id": "long", "text": "SELECT (COUNT(*) AS ?n) { ?s ?p ?o }"}, 10, 0)
    assert (ended["status"], ended["verdict"], ended["message"]) == (200, "completed after more than 0 s", "answer: 42")
    # the service cuts the query and says why: its message is kept, on one line
    late = benchmark.long_run(target, {"id": "long", "text": f"ASK {{ <{LATE}> ?p ?o }}"}, 10, 0)
    assert (late["status"], late["verdict"]) == (504, "cut by the service after more than 0 s: read the message")
    assert late["message"] == "timeout: the query ran for more than 290 s (TRIPLESTORE_QUERY_TIMEOUT_SECONDS)"
    # nothing answers before the client timeout: the client cuts it
    cut = benchmark.long_run(target, {"id": "long", "text": f"ASK {{ <{SLOW}> ?p ?o }}"}, 0.3, 0)
    assert (cut["status"], cut["verdict"], cut["message"]) == (0, "no answer within 0.3 s: the client timeout cut it", "")
    store.release.set()
    # the verdicts, on the durations of the test plan
    assert benchmark.long_verdict(200, 212.4, 180, 330) == "completed after more than 180 s"
    assert benchmark.long_verdict(200, 12.0, 180, 330) == "completed in less than 180 s: too short for this test on this target"
    assert benchmark.long_verdict(504, 290.6, 180, 330) == "cut by the service after more than 180 s: read the message"
    assert benchmark.long_verdict(500, 4.2, 180, 330) == "refused before 180 s: this refusal is not the timeout"
    assert benchmark.long_verdict(0, 330.1, 180, 330) == "no answer within 330 s: the client timeout cut it"
    assert benchmark.long_verdict(0, 0.2, 180, 330) == "no answer: the connection failed or was cut after 0 s"


def test_the_long_queries_run_once_per_target_one_at_a_time(store, tmp_path):
    queries = tmp_path / "queries.json"
    long_text = "SELECT (COUNT(*) AS ?n) { ?a ?p ?b . ?c ?p ?b }"
    queries.write_text(json.dumps(QUERIES[1:] + [{"id": "long-count", "family": "long", "text": long_text},
                                                 {"id": "long-cut", "family": "long", "text": f"ASK {{ <{LATE}> ?p ?o }}"}]))
    env = {"BENCHMARK_TARGETS": f"one={store.url}/sparql;two={store.url}/query", "TMPDIR": str(tmp_path), "BENCHMARK_QUERIES_FILE": str(queries),
           "BENCHMARK_SKIP_READS": "1", "BENCHMARK_LONG_QUERY": "1", "BENCHMARK_LONG_QUERY_TIMEOUT_SECONDS": "10", "BENCHMARK_LONG_QUERY_THRESHOLD_SECONDS": "0"}
    logged = []
    benchmark.main(env, log=logged.append)
    assert [(route, body) for route, _, _, body, _ in store.seen] == [
        ("/sparql", long_text), ("/query", long_text), ("/sparql", f"ASK {{ <{LATE}> ?p ?o }}"), ("/query", f"ASK {{ <{LATE}> ?p ?o }}")]
    assert store.peak == 1
    rows = list(csv.DictReader(open(tmp_path / "long_query.csv")))
    assert [(row["target"], row["query"], row["status"]) for row in rows] == [
        ("one", "long-count", "200"), ("two", "long-count", "200"), ("one", "long-cut", "504"), ("two", "long-cut", "504")]
    text = (tmp_path / "summary.md").read_text()
    assert "### Long query" in text and "| one | long-count | " in text
    assert "| 504 | cut by the service after more than 0 s: read the message | timeout: the query ran for more than 290 s" in text
    assert sum("long query" in line for line in logged) == 8
    # a query file without a long family: stop before any query, with the reason, rather than end successfully
    # without having measured anything
    queries.write_text(json.dumps(QUERIES))
    with pytest.raises(SystemExit, match="none of the \"long\" family"):
        benchmark.main(env, log=logged.append)
    assert len(store.seen) == 4


def test_the_new_files_are_uploaded_with_the_usual_ones(tmp_path, monkeypatch):
    sent = []

    class Cellar:
        def upload_file(self, source, bucket, key):
            sent.append(key)

    monkeypatch.setattr(common, "s3_client", Cellar)
    monkeypatch.setenv("TARGET_NAME", "test-target")
    for name in ("measurements.csv", "throughput.csv", "summary.md"):
        (tmp_path / name).write_text("x")
    assert benchmark.upload_results(tmp_path, {"RESULTS_SUBFOLDER": "e1"}) == "results/test-target/e1"
    assert sent == [f"results/test-target/e1/{name}" for name in ("measurements.csv", "throughput.csv", "summary.md")]
    for name in ("writes.csv", "correctness.csv", "long_query.csv"):
        (tmp_path / name).write_text("x")
    sent.clear()
    benchmark.upload_results(tmp_path, {"RESULTS_SUBFOLDER": "e1"})
    assert [key.rsplit("/", 1)[1] for key in sent] == ["measurements.csv", "throughput.csv", "summary.md", "writes.csv", "correctness.csv", "long_query.csv"]


def test_a_stop_signal_becomes_an_ordinary_exit_so_that_the_clean_up_runs():
    with pytest.raises(SystemExit, match="stop requested"):
        benchmark.stopped(15, None)


# Fail fast: an unknown query family, or nothing to benchmark.

def test_an_unknown_family_stops_the_benchmark_before_the_first_query(tmp_path):
    """BENCHMARK_FAMILIES=agregate (misspelt) would keep no query, and the benchmark would end without having measured
    anything, code 0. A family the query file does not know stops the benchmark, with the known families."""
    queries = tmp_path / "queries.json"
    queries.write_text(json.dumps(QUERIES))
    sent = []
    env = {"BENCHMARK_TARGETS": "bridge=http://bridge:8080/sparql", "TMPDIR": str(tmp_path), "BENCHMARK_QUERIES_FILE": str(queries)}
    with pytest.raises(SystemExit, match="BENCHMARK_FAMILIES.*agregate.*aggregate"):
        benchmark.main({**env, "BENCHMARK_FAMILIES": "aggregate,agregate"}, send=lambda *a: sent.append(a) or (200, b"", 0), log=lambda _: None)
    # the long family is not requested here: it has its own switch
    with pytest.raises(SystemExit, match="BENCHMARK_LONG_QUERY=1"):
        benchmark.main({**env, "BENCHMARK_FAMILIES": "long"}, send=lambda *a: sent.append(a) or (200, b"", 0), log=lambda _: None)
    assert sent == []


def test_a_benchmark_with_nothing_to_measure_stops(tmp_path):
    """BENCHMARK_SKIP_READS=1 without writes or a long query would send nothing and end successfully: the benchmark
    stops instead, saying there is nothing to benchmark."""
    queries = tmp_path / "queries.json"
    queries.write_text(json.dumps(QUERIES))
    env = {"BENCHMARK_TARGETS": "bridge=http://bridge:8080/sparql", "TMPDIR": str(tmp_path), "BENCHMARK_QUERIES_FILE": str(queries),
           "BENCHMARK_SKIP_READS": "1"}
    with pytest.raises(SystemExit, match="nothing to benchmark"):
        benchmark.main(env, send=lambda *_: pytest.fail("a query went out"), log=lambda _: None)


def test_reads_without_a_query_file_stop_the_benchmark(tmp_path):
    """The product ships no query file: a default set would fit one dataset only. Without BENCHMARK_QUERIES_FILE, the
    reads and the long queries stop the benchmark before the first query, and say where the example is. The writes
    alone need no query file."""
    env = {"BENCHMARK_TARGETS": "bridge=http://bridge:8080/sparql", "TMPDIR": str(tmp_path)}
    for extra in ({}, {"BENCHMARK_QUERIES_FILE": " "}, {"BENCHMARK_SKIP_READS": "1", "BENCHMARK_LONG_QUERY": "1"}):
        with pytest.raises(SystemExit, match="BENCHMARK_QUERIES_FILE: no query file.*example_queries.json"):
            benchmark.main({**env, **extra}, send=lambda *_: pytest.fail("a query went out"), log=lambda _: None)
    # the writes alone go past the query file, up to their own checks
    with pytest.raises(SystemExit, match="nothing to benchmark"):
        benchmark.main({**env, "BENCHMARK_SKIP_READS": "1"}, send=lambda *_: pytest.fail("a query went out"), log=lambda _: None)
    # a file that is missing, a folder, or not a JSON array of queries stops the benchmark, naming the setting
    (tmp_path / "broken.json").write_text("{not json")
    (tmp_path / "object.json").write_text('{"id": "x"}')
    for path, said in ((tmp_path / "missing.json", "cannot be read"), (tmp_path, "cannot be read"),
                       (tmp_path / "broken.json", "cannot be read"), (tmp_path / "object.json", "is not a JSON array")):
        with pytest.raises(SystemExit, match=f"BENCHMARK_QUERIES_FILE: .*{said}"):
            benchmark.main({**env, "BENCHMARK_QUERIES_FILE": str(path)}, send=lambda *_: pytest.fail("a query went out"), log=lambda _: None)
    # the example file shipped with the product is read as any query file
    with pytest.raises(SystemExit, match="Known families: aggregate, join, subject lookup, value lookup"):
        benchmark.main({**env, "BENCHMARK_QUERIES_FILE": str(EXAMPLE_QUERIES), "BENCHMARK_FAMILIES": "none"},
                       send=lambda *_: pytest.fail("a query went out"), log=lambda _: None)
