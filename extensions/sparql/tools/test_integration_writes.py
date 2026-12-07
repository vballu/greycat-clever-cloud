"""Concurrent writes into one graph, end to end: a real GreyCat and the real compiled bridge.

In GreyCat, two overlapping writes into the same graph conflict: nothing is written, and the client receives 409.
Without a pause between writes and without a replay, about half the writes of 4 clients are refused, three quarters
with 8. The bridge replays a write that GreyCat refuses as a conflicting write, at most four times. Writes through the
embedded Oxigraph architecture (`/sparql`, `/store`) go through the bridge one at a time, under a single lock: they do
not conflict with each other. Writes through the GreyCat-native architecture go out together: under heavy concurrency
on one graph, up to 2 % of writes sent without a pause still end in 409.

These tests write through the bridge with several clients at once, then read back: every acknowledged write is there,
exactly once, and nothing of a refused write is stored, through both architectures and through the Graph Store
Protocol. One test sets the bridge's writes against writes made straight into GreyCat, which the bridge does not see.

Requirements: GreyCat in ../server/bin (on a free port), and the bridge built in release mode
(`cargo build --release` in ../bridge); otherwise these tests are skipped.
"""
import http.client
import json
import os
import threading
import urllib.request
from pathlib import Path

import pytest

import bridge_binary
from test_integration_loading import BRIDGE_PASSWORDS, greycat, start_bridge  # noqa: F401

BRIDGE = Path(__file__).resolve().parent.parent / "bridge" / "target" / "release" / "oxigraph-bridge"
CLIENTS, WRITES = 4, 40
# the other writer's writes, straight into GreyCat: many more than the bridge's, few enough to be counted
DIRECT_MAX = 5000


@pytest.fixture(scope="module")
def bridge(greycat):
    bridge_binary.ready(BRIDGE)
    environment = {
        "PATH": os.environ["PATH"], "GREYCAT_URL": greycat.url,
        "GREYCAT_USER": "reader", "GREYCAT_PASSWORD": BRIDGE_PASSWORDS["reader"], "GREYCAT_WRITE_USER": "writer", "GREYCAT_WRITE_PASSWORD": BRIDGE_PASSWORDS["writer"],
        "BRIDGE_PUBLIC_URL": "http://bridge.test/sparql", "BRIDGE_TRUSTED_PROXIES": "1", "BRIDGE_TRUSTED_PROXY_ADDRESSES": "127.0.0.1", "BRIDGE_TEST_LOCAL_TRUSTED_PROXIES": "1",
        "BRIDGE_CLIENT_CONCURRENCY_LIMIT": "0", "BRIDGE_METRICS_LOCAL": "1",
    }
    # the bridge picks its own port (PORT=0) and reports it: never a port drawn then released, which another process could take
    server, port = start_bridge([str(BRIDGE)], environment)
    try:
        assert port, "the bridge stopped before listening"
        yield port
    finally:
        server.kill()
        server.wait()


class Client:
    """A client that keeps its connection open: one connection per client, not per write."""

    def __init__(self, port, address):
        self.connection, self.address = http.client.HTTPConnection("127.0.0.1", port, timeout=120), address

    def send(self, path, body, kind, method="POST"):
        self.connection.request(method, path, body=body.encode(), headers={"Content-Type": kind, "X-Forwarded-For": self.address})
        answer = self.connection.getresponse()
        text = answer.read().decode()
        return answer.status, text


def counter(port, name):
    """A bridge counter, read from `/metrics` (a successful read of the counters does not count as a request)."""
    text = urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=10).read().decode()
    return int(next(line.split()[-1] for line in text.splitlines() if line.startswith(f"{name} ")))


def count(greycat, graph):
    text = greycat.call("sparql_api::query", [f"SELECT (COUNT(*) AS ?n) {{ GRAPH <{graph}> {{ ?s ?p ?o }} }}", False, None, None])
    return int(json.loads(text)["results"]["bindings"][0]["n"]["value"])


def written_together(port, graph_of, by):
    """CLIENTS clients each write WRITES triples, without pause. Returns the statuses received, one per write."""
    statuses = []

    def writes(client):
        sender, graph = Client(port, f"10.7.0.{client}"), graph_of(client)
        for number in range(WRITES):
            if by == "/store":
                status, text = sender.send(f"/store?graph={graph}", f'<urn:e:c{client}:s{number}> <urn:e:p> "v" .\n', "application/n-triples")
            else:
                status, text = sender.send(by, f'INSERT DATA {{ GRAPH <{graph}> {{ <urn:e:c{client}:s{number}> <urn:e:p> "v" }} }}', "application/sparql-update")
            statuses.append((status, text[:200]))

    threads = [threading.Thread(target=writes, args=(client,)) for client in range(CLIENTS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return statuses


def test_an_insert_data_asks_greycat_in_one_call_which_of_its_triples_are_held(greycat, bridge):
    """An `INSERT DATA` of 5,000 triples through the embedded Oxigraph architecture asks GreyCat, in one call
    (`sparql_api::triples_held`), which ones it already holds, then sends the new ones in another: two calls instead of
    5,001. The meaning is unchanged: the same write a second time sends nothing (one call), a half-new write adds only
    the new half, and the graph counts each triple once."""
    graph = "urn:e:batch-existence"

    def inserted(first, n, address):
        objects = ", ".join(str(i) for i in range(first, first + n))
        before = counter(bridge, "bridge_greycat_calls_total")
        status, text = Client(bridge, address).send("/sparql", f"PREFIX e: <urn:e:> INSERT DATA {{ GRAPH <{graph}> {{ e:s e:p {objects} }} }}", "application/sparql-update")
        assert status == 200, text
        return counter(bridge, "bridge_greycat_calls_total") - before

    assert inserted(0, 5000, "10.8.0.1") == 2
    assert count(greycat, graph) == 5000
    assert inserted(0, 5000, "10.8.0.2") == 1
    assert count(greycat, graph) == 5000
    assert inserted(2500, 5000, "10.8.0.3") == 2
    assert count(greycat, graph) == 7500
    greycat.call("sparql_api::update", [f"DROP SILENT GRAPH <{graph}>", False, "e9", None, None])


@pytest.mark.parametrize("by", ["/sparql", "/greycat/sparql", "/store"])
def test_concurrent_writes_into_one_graph_pass_or_get_a_409_and_every_acknowledged_write_is_there(greycat, bridge, by):
    """Through the GreyCat-native architecture, writes into one graph go out together: GreyCat refuses some, the bridge
    replays them. Almost all pass; a write in conflict five times in a row receives 409, and nothing of it is written.
    Through the embedded Oxigraph architecture and through `/store`, they pass one at a time: none is refused."""
    graph = f"urn:e:shared:{by.strip('/').replace('/', '-')}"
    statuses = written_together(bridge, lambda client: graph, by)
    other = [answer for answer in statuses if answer[0] not in (200, 201, 204, 409)]
    assert not other, f"{len(other)} unexpected responses out of {len(statuses)}: {other[:3]}"
    refused = [text for status, text in statuses if status == 409]
    # the bridge's 409 message
    assert all("nothing was written" in text for text in refused), refused[:3]
    assert by == "/greycat/sparql" or not refused, f"{len(refused)} writes through the embedded Oxigraph architecture refused: {refused[:3]}"
    passed = len(statuses) - len(refused)
    # (only a few refusals are expected; the threshold leaves a wide margin)
    assert passed >= len(statuses) * 9 // 10, f"{passed} writes passed out of {len(statuses)}"
    # every acknowledged write is there, exactly once, and no refused write was applied
    assert count(greycat, graph) == passed
    greycat.call("sparql_api::update", [f"DROP SILENT GRAPH <{graph}>", False, "e9", None, None])


def test_a_counter_incremented_concurrently_through_embedded_oxigraph_counts_every_update(greycat, bridge):
    """The write lock. In the embedded Oxigraph architecture the bridge reads from GreyCat, computes,
    then writes: two simultaneous updates incrementing the same counter would read the same value and overwrite each
    other (acknowledged updates lost, and several values at once). They pass one at a
    time: the counter equals exactly the number of acknowledged updates, and holds a single value.

    Every other client prefixes its content type with a no-break space (C2 A0). The protocol strips it, and so does the
    lock: otherwise these updates would bypass it."""
    graph, statuses = "urn:e:counter", []
    greycat.call("sparql_api::update", [f"INSERT DATA {{ GRAPH <{graph}> {{ <urn:c> <urn:n> 0 }} }}", False, "e9", None, None])
    text = (f"DELETE {{ GRAPH <{graph}> {{ <urn:c> <urn:n> ?v }} }} INSERT {{ GRAPH <{graph}> {{ <urn:c> <urn:n> ?w }} }} "
            f"WHERE {{ GRAPH <{graph}> {{ <urn:c> <urn:n> ?v }} BIND(?v + 1 AS ?w) }}")

    def increments(client):
        sender = Client(bridge, f"10.9.0.{client}")
        kind = ["application/sparql-update", b"\xc2\xa0application/sparql-update".decode("latin-1")][client % 2]
        for _ in range(25):
            statuses.append(sender.send("/sparql", text, kind))

    threads = [threading.Thread(target=increments, args=(client,)) for client in range(CLIENTS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert all(status == 200 for status, _ in statuses), [answer for answer in statuses if answer[0] != 200][:3]
    read = greycat.call("sparql_api::query", [f"SELECT ?v {{ GRAPH <{graph}> {{ <urn:c> <urn:n> ?v }} }}", False, None, None])
    values = [int(row["v"]["value"]) for row in json.loads(read)["results"]["bindings"]]
    assert values == [len(statuses)] and len(statuses) == CLIENTS * 25, values
    greycat.call("sparql_api::update", [f"DROP SILENT GRAPH <{graph}>", False, "e9", None, None])


@pytest.mark.parametrize("by", ["/store", "/greycat/store"])
def test_concurrent_puts_into_a_new_graph_leave_one_document(greycat, bridge, by):
    """A `PUT` replaces. Through `/greycat/store`, outside the write lock, four simultaneous `PUT`s on a new graph would
    all read "absent": without clearing, the four documents would add up. A `PUT` always clears the graph in the call
    that writes."""
    for round_ in range(10):
        graph, statuses = f"urn:e:put:{by.strip('/').replace('/', '-')}:{round_}", []

        def puts(client):
            document = "".join(f'<urn:e:k{client}:{number}> <urn:e:p> "v" .\n' for number in range(10))
            statuses.append(Client(bridge, f"10.5.0.{client}").send(f"{by}?graph={graph}", document, "text/turtle", "PUT")[0])

        for state in ("new", "existing"):
            threads = [threading.Thread(target=puts, args=(client,)) for client in range(CLIENTS)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            read = greycat.call("sparql_api::query", [f"SELECT ?s {{ GRAPH <{graph}> {{ ?s ?p ?o }} }}", False, None, None])
            subjects = [row["s"]["value"] for row in json.loads(read)["results"]["bindings"]]
            assert len(subjects) == 10 and len({subject.split(":")[2] for subject in subjects}) == 1, (state, statuses, len(subjects))
        # under the lock, the status is exact: a single 201. Through /greycat/store, it comes from a read made before the write
        assert set(statuses) <= {201, 204} and (by != "/store" or statuses.count(201) == 1), statuses
        greycat.call("sparql_api::update", [f"DROP SILENT GRAPH <{graph}>", False, "e9", None, None])


def test_writes_into_different_graphs_all_pass(greycat, bridge):
    statuses = written_together(bridge, lambda client: f"urn:e:various:{client}", "/sparql")
    assert all(status == 200 for status, _ in statuses), statuses[:3]
    for client in range(CLIENTS):
        assert count(greycat, f"urn:e:various:{client}") == WRITES
        greycat.call("sparql_api::update", [f"DROP SILENT GRAPH <urn:e:various:{client}>", False, "e9", None, None])


def test_writes_in_conflict_with_writes_the_bridge_does_not_see_are_replayed(greycat, bridge):
    """Another writer writes straight into GreyCat, into the same graph, without pause: its writes conflict with the
    bridge's. Most of the bridge's writes still pass: when refused as conflicting writes, they are replayed."""
    graph, stop, direct = "urn:e:conflicting", threading.Event(), {"ok": 0, "refused": 0}

    # At most DIRECT_MAX writes: without a bound, their number follows the speed of the machine. On GreyCat 8.4.666 and
    # a 16-core Linux x86_64 runner, the other writer makes 20,000 to 27,000 during the bridge's writes, and the final
    # count does not fit in the cache of a worker of the test GreyCat ("worker ran out of cache space").
    def writes_directly():
        number = 0
        while not stop.is_set() and number < DIRECT_MAX:
            try:
                greycat.call("sparql_api::update", [f'INSERT DATA {{ GRAPH <{graph}> {{ <urn:e:direct:s{number}> <urn:e:p> "v" }} }}', False, f"d{number}", None, None])
                direct["ok"] += 1
            except OSError:
                # refused as a conflicting write: this writer has nobody to replay it
                direct["refused"] += 1
            number += 1

    other = threading.Thread(target=writes_directly)
    other.start()
    try:
        statuses = written_together(bridge, lambda client: graph, "/sparql")
    finally:
        stop.set()
        other.join()
    passed = sum(1 for status, _ in statuses if status == 200)
    # Replay is bounded (four times): against a writer that never stops, a few writes can still receive 409. Without
    # replay, more than half would; with it, most pass, depending on the speed of the other writer, which writes
    # without pause: the threshold is at three quarters.
    assert passed >= len(statuses) * 3 // 4, f"{passed} writes passed out of {len(statuses)}; the other writer: {direct}"
    assert all(status in (200, 409) for status, _ in statuses), [answer for answer in statuses if answer[0] not in (200, 409)][:3]
    # every acknowledged write is there, on both sides
    assert count(greycat, graph) == passed + direct["ok"]
    greycat.call("sparql_api::update", [f"DROP SILENT GRAPH <{graph}>", False, "e9", None, None])


def test_writes_into_graphs_the_request_does_not_name_conflict_with_the_others_and_are_all_there(greycat, bridge):
    """A write whose request does not name its graphs (graph taken from a variable, upload without a target graph)
    goes out like the others, and replay handles its conflicts.

    Here, clients each write into their own graph, without pause. Meanwhile one client writes into those same graphs
    through a variable, and another uploads documents without naming a graph. Nearly every named write passes (409
    only after five conflicts in a row), at least half of the writes through a variable pass, at once or replayed,
    every upload passes, and every acknowledged named write is there."""
    graphs = [f"urn:e:named:{client}" for client in range(CLIENTS)]
    by_variable, uploads, created = [], [], []

    def writes_by_variable():
        sender = Client(bridge, "10.8.0.1")
        for number in range(WRITES // 2):
            text = ('INSERT { GRAPH ?g { ?s <urn:e:seen> "%d" } } WHERE { GRAPH ?g { ?s <urn:e:p> "v" } FILTER(STRSTARTS(STR(?g), "urn:e:named:")) }' % number)
            by_variable.append(sender.send("/greycat/sparql", text, "application/sparql-update")[0])

    def uploads_without_a_graph():
        connection = http.client.HTTPConnection("127.0.0.1", bridge, timeout=120)
        for number in range(WRITES // 2):
            document = "".join(f'<urn:e:upload:{number}:{line}> <urn:e:p> "line {line}" .\n' for line in range(20))
            connection.request("POST", "/store", body=document.encode(), headers={"Content-Type": "application/n-triples", "X-Forwarded-For": "10.8.0.2"})
            answer = answer_of(connection)
            uploads.append(answer[0])
            if answer[1]:
                created.append(answer[1])

    def answer_of(connection):
        answer = connection.getresponse()
        answer.read()
        return answer.status, answer.getheader("Location")

    others = [threading.Thread(target=writes_by_variable), threading.Thread(target=uploads_without_a_graph)]
    for other in others:
        other.start()
    try:
        statuses = written_together(bridge, lambda client: graphs[client], "/greycat/sparql")
    finally:
        for other in others:
            other.join()
    # a named write passes, unless in conflict five times in a row
    assert all(status in (200, 409) for status, _ in statuses), [answer for answer in statuses if answer[0] not in (200, 409)][:3]
    passed = sum(1 for status, _ in statuses if status == 200)
    assert passed >= len(statuses) * 9 // 10, f"{passed} named writes passed out of {len(statuses)}"
    # writes through a variable pass too: at once, or replayed
    assert all(status in (200, 409) for status in by_variable), by_variable
    assert sum(1 for status in by_variable if status == 200) >= len(by_variable) // 2, by_variable
    assert uploads == [201] * (WRITES // 2), uploads
    # every acknowledged named write is there
    written = 0
    for graph in graphs:
        text = greycat.call("sparql_api::query", [f'SELECT (COUNT(*) AS ?n) {{ GRAPH <{graph}> {{ ?s <urn:e:p> "v" }} }}', False, None, None])
        written += int(json.loads(text)["results"]["bindings"][0]["n"]["value"])
        greycat.call("sparql_api::update", [f"DROP SILENT GRAPH <{graph}>", False, "e9", None, None])
    assert written == passed
    # each upload has its own graph, with its twenty triples
    assert len(set(created)) == WRITES // 2
    for graph in created:
        assert count(greycat, graph) == 20
        greycat.call("sparql_api::update", [f"DROP SILENT GRAPH <{graph}>", False, "e9", None, None])


def test_no_term_written_through_greycat_native_is_unreadable_through_embedded_oxigraph(greycat, bridge):
    """End to end: a holder of write access sends, through the GreyCat-native architecture, a language tag, a computed
    IRI or a blank node label that Oxigraph cannot read back. Stored by GreyCat, it would make every read of the union
    through the embedded Oxigraph architecture, and the `/store` dump, return 500 for everyone. Each one is refused
    (400), or binds nothing; the union then reads back. An absent graph returns 400."""
    client = Client(bridge, "10.0.17.1")
    graph = "http://example.org/second"
    refused = [f'INSERT DATA {{ GRAPH <{graph}> {{ <http://example.org/s> <http://example.org/p> "v"@{tag} }} }}' for tag in ["abcdefghij", "en-abcdefghi", "en-us-us", "x", "en-x", "en-a", "a-b"]]
    refused += [f'INSERT DATA {{ GRAPH <{graph}> {{ _:{label} <http://example.org/p> "v" }} }}' for label in ["a×", "a÷b", "a b", "a b", "a..b"]]
    for text in refused:
        status, said = client.send("/greycat/sparql", text, "application/sparql-update")
        assert status == 400, (text.encode("unicode_escape"), status, said)
    for iri, place in [("http://example.org/%zz", "?x <http://example.org/p> \"v\""), ("http://[zz/x", "?x <http://example.org/p> \"v\""), ("http://example.org/%zz", "<http://example.org/s> ?x \"v\""), ("http://example.org/a#b#c", "<http://example.org/s> <http://example.org/p> ?x")]:
        status, said = client.send("/greycat/sparql", f'INSERT {{ GRAPH <{graph}> {{ {place} }} }} WHERE {{ BIND(IRI("{iri}") AS ?x) }}', "application/sparql-update")
        assert status == 200, said
    status, said = client.send("/greycat/sparql", f'INSERT {{ GRAPH <{graph}> {{ <http://example.org/s> <http://example.org/p> ?o }} }} WHERE {{ BIND(STRLANG("v", "en-x") AS ?o) }}', "application/sparql-update")
    assert status == 200, said
    # well-formed terms pass, and read back through the embedded Oxigraph architecture
    for text in [f'INSERT DATA {{ GRAPH <{graph}> {{ _:é <http://example.org/p> "v"@en-GB-oed . <http://example.org/s> <http://example.org/p> "w"@x-priv }} }}']:
        status, said = client.send("/greycat/sparql", text, "application/sparql-update")
        assert status == 200, said
    assert count(greycat, graph) == 2
    status, said = client.send("/sparql", "SELECT (COUNT(*) AS ?n) { GRAPH ?g { ?s ?p ?o } }", "application/sparql-query")
    assert status == 200, said
    client.connection.request("GET", "/store", headers={"Accept": "application/n-quads", "X-Forwarded-For": client.address})
    answer = client.connection.getresponse()
    said = answer.read().decode()
    assert answer.status == 200 and "x-priv" in said, said
    # note: an absent graph is a fault of the request, through both architectures
    for way in ["/sparql", "/greycat/sparql"]:
        status, said = client.send(way, "DROP GRAPH <http://example.org/second-absent>", "application/sparql-update")
        assert status == 400, (way, status, said)
    status, said = client.send("/greycat/sparql", f"DROP GRAPH <{graph}>", "application/sparql-update")
    assert status == 200, said


def asked_with(port, method, path, body=b"", kind=None, accept=None):
    """A request to the bridge with its headers: (status, text)."""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=120)
    headers = {"X-Forwarded-For": "10.0.18.1"}
    if kind:
        headers["Content-Type"] = kind
    if accept:
        headers["Accept"] = accept
    connection.request(method, path, body=body, headers=headers)
    answer = connection.getresponse()
    return answer.status, answer.read().decode(errors="replace")


def test_a_bulk_load_leaves_every_graph_readable_through_embedded_oxigraph(greycat, bridge, tmp_path):
    """End to end: `"v"@en--ltr` and triple terms, stored by GreyCat, would make the union through the embedded
    Oxigraph architecture and `/store` return 500 for everyone. The bulk sort sets them aside; a hand-written sorted
    file that carries one is refused by GreyCat; the union reads back."""
    import contextlib
    import gzip
    import io as io_module
    import shutil
    import bulk_load
    import bulk_sort
    source = (b'<http://example.org/s> <http://example.org/p> "v"@en--ltr .\n'
              b'<http://example.org/s> <http://example.org/p> '
              b'<<( <http://example.org/a> <http://example.org/b> <http://example.org/c> )>> .\n'
              b'<http://example.org/s> <http://example.org/p> "v"@en .\n')
    out, work = tmp_path / "sorted", tmp_path / "work"
    out.mkdir()
    work.mkdir()
    rejected = bulk_sort.Rejected()
    manifest = bulk_sort.sort_all(bulk_sort.triples(io_module.BytesIO(source), rejected=rejected), out, work, log=lambda _: None, rejected=rejected)
    # manifest fields are a persisted format and keep their names
    assert manifest["rejects"] == 2 and manifest["triples"] == 1

    @contextlib.contextmanager
    def opener(name):
        yield out / name
    graph = "http://example.org/sorted-read"
    greycat.call("load_api::drop_graph", [f"<{graph}>"])
    bulk_load.load(greycat, f"<{graph}>", opener, [], lambda _: None, tmp_path, manifest, words=False, size=4, log=lambda _: None)
    # a sorted set whose terms were written by hand, without the bulk sort: GreyCat refuses the slice
    forged = tmp_path / "forged"
    shutil.copytree(out, forged)
    with gzip.open(forged / "terms.gz", "wb") as f:
        # the subject (number 1) becomes the fake IRI that pyoxigraph writes for a triple term
        f.write(b"<http://example.org/a> <http://example.org/b> <http://example.org/c>\n<http://example.org/p>\n")
    bulk_sort.dictionary_file(forged / "terms.gz", forged / "dictionary.gz", work)
    forged_manifest = json.loads((forged / "manifest.json").read_text())
    for name in ("terms.gz", "dictionary.gz"):
        bulk_sort.note_digest(forged_manifest, name, forged / name)
    forged_manifest["fingerprint"] = bulk_sort.data_of(forged_manifest["hashes"])

    @contextlib.contextmanager
    def forged_opener(name):
        yield forged / name
    other = "http://example.org/forged-read"
    greycat.call("load_api::drop_graph", [f"<{other}>"])
    with pytest.raises(Exception, match="strict reading"):
        bulk_load.load(greycat, f"<{other}>", forged_opener, [], lambda _: None, tmp_path, forged_manifest, words=False, size=4, log=lambda _: None)
    for way, path in [("embedded Oxigraph", "/sparql"), ("GreyCat-native", "/greycat/sparql")]:
        status, said = asked_with(bridge, "POST", path, b"SELECT (COUNT(*) AS ?n) { GRAPH ?g { ?s ?p ?o } }", "application/sparql-query", "text/csv")
        assert status == 200, (way, said)
    for path in ["/store", "/greycat/store"]:
        status, said = asked_with(bridge, "GET", path, accept="application/n-quads")
        assert status == 200 and '"v"@en' in said and "--ltr" not in said and "<http://example.org/a> <http://example.org/b>" not in said, (path, status, said[:300])
    greycat.call("load_api::drop_graph", [f"<{graph}>"])
    greycat.call("load_api::drop_graph", [f"<{other}>"])


def test_a_value_xml_cannot_hold_is_refused_in_xml_by_both_architectures(greycat, bridge):
    """U+0001 or U+FFFE written in XML would give a 200 response that no strict XML reader can parse. Each XML format
    refuses (406, with the reason), through both architectures; JSON, N-Triples and Turtle return the value."""
    graph = "http://example.org/xml-read"
    status, said = asked_with(bridge, "POST", "/greycat/sparql", f'INSERT DATA {{ GRAPH <{graph}> {{ <http://example.org/s> <http://example.org/p> "a\\u0001b" , "\\uFFFE" }} }}'.encode(), "application/sparql-update")
    assert status == 200, said
    select = f"SELECT ?o WHERE {{ GRAPH <{graph}> {{ ?s ?p ?o }} }}".encode()
    construct = f"CONSTRUCT {{ ?s ?p ?o }} WHERE {{ GRAPH <{graph}> {{ ?s ?p ?o }} }}".encode()
    store = "/store?graph=" + urllib.request.quote(graph, safe="")
    for way in ["", "/greycat"]:
        for path, body, accept in [(f"{way}/sparql", select, "application/sparql-results+xml"), (f"{way}/sparql", construct, "application/rdf+xml"), (f"{way}{store}", b"", "application/rdf+xml")]:
            status, said = asked_with(bridge, "POST" if body else "GET", path, body, "application/sparql-query" if body else None, accept)
            assert status == 406 and "XML 1.0" in said, (path, accept, status, said[:300])
        for path, body, accept in [(f"{way}/sparql", select, "application/sparql-results+json"), (f"{way}/sparql", construct, "application/n-triples"), (f"{way}{store}", b"", "text/turtle")]:
            status, said = asked_with(bridge, "POST" if body else "GET", path, body, "application/sparql-query" if body else None, accept)
            assert status == 200 and ("\\u0001" in said or "\\u0001" in said.encode("unicode_escape").decode()), (path, accept, status, said[:300])
    greycat.call("load_api::drop_graph", [f"<{graph}>"])


def test_copy_and_add_from_an_absent_graph_are_refused_by_both_architectures(greycat, bridge):
    """`COPY` and `ADD` from an absent graph answer the same through both architectures. Both refuse (400) without
    `SILENT`, as `MOVE` does; with `SILENT`, 200."""
    for way in ["/sparql", "/greycat/sparql"]:
        for op in ["COPY", "ADD", "MOVE"]:
            status, said = asked_with(bridge, "POST", way, f"{op} <http://example.org/read-absent> TO <http://example.org/read-target>".encode(), "application/sparql-update")
            assert status == 400 and "read-absent" in said, (way, op, status, said)
            status, said = asked_with(bridge, "POST", way, f"{op} SILENT <http://example.org/read-absent> TO <http://example.org/read-target>".encode(), "application/sparql-update")
            assert status == 200, (way, op, status, said)
    greycat.call("load_api::drop_graph", ["<http://example.org/read-target>"])


def test_a_write_through_embedded_oxigraph_stopped_at_its_deadline_writes_nothing(greycat):
    """A write through the embedded Oxigraph architecture receives from the bridge the time left under its lock
    (`load_api::apply_within`). Once that time has passed, GreyCat stops it, and nothing of it remains: neither the
    first change, already made when the deadline passes, nor the second. The bridge recognises GreyCat's message by its
    start and returns 413 (`protocol::stopped_by_greycat_deadline`). Given time, the same write passes."""
    first, second = "http://example.org/deadline-first", "http://example.org/deadline-second"
    lines = "\n".join(f"<http://example.org/s{i % 50}> <http://example.org/v> \"{i}\" ." for i in range(40000))
    kinds, graphs = ["add", "add"], [f"<{first}>", f"<{second}>"]
    texts = ['<http://example.org/a> <http://example.org/b> "c" .', lines]
    with pytest.raises(Exception) as stopped:
        greycat.call("load_api::apply_within", [kinds, graphs, texts, 1, 1 << 40])
    said = str(stopped.value)
    if hasattr(stopped.value, "read"):
        said += stopped.value.read().decode()
    print("Deadline, what GreyCat says:", said[:400])
    assert "write deadline passed: " in said, said
    # not even the graphs: the first change, made before the deadline, is rolled back with the rest
    assert greycat.call("load_api::stats", [f"<{first}>"]) is None and greycat.call("load_api::stats", [f"<{second}>"]) is None
    assert greycat.call("load_api::apply_within", [kinds, graphs, texts, 600000, 1 << 40])["added"] == 40001
    assert greycat.call("load_api::count", [f"<{first}>"]) == 1 and greycat.call("load_api::count", [f"<{second}>"]) == 40000
    for graph in (first, second):
        greycat.call("load_api::drop_graph", [f"<{graph}>"])
