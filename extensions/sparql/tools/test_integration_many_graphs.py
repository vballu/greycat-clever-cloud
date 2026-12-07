"""Many graphs, end to end: a real GreyCat, the real compiled bridge.

A pattern read does not read the node of every graph: otherwise 200,000 graphs uploaded by one account would make
every write through `/sparql` be refused (413 at 10 s) and every one-triple read slow down with them, for every
account. The number of graphs has a ceiling (`TRIPLESTORE_GRAPHS_MAX`), and a named graph is found by its hash. Real
pairs of names with the same hash, at the default address setting, stay apart.

The work of a read, a write and a background round in front of many graphs is counted in GreyCat, without
durations (server/src/api/many_graphs_test.gcl). Here: the ceiling refuses through every entry point and nothing is
written; a one-triple write and read through `/sparql` go through in front of 20,000 graphs; the pairs keep their
triples.

Conditions: GreyCat installed in ../server/bin, and the bridge compiled in release mode (`cargo build --release` in
../bridge).
"""
import http.client
import json
import os
import urllib.error
from pathlib import Path

import pytest

import bridge_binary
from test_integration_loading import BRIDGE_PASSWORDS, running_greycat, start_bridge
from test_integration_structures import collision_pairs

BRIDGE = Path(__file__).resolve().parent.parent / "bridge" / "target" / "release" / "oxigraph-bridge"
# the ceiling for the refusal test: enough for the graphs the test creates first
CEILING = 5
# the graphs uploaded before the write and the read: enough to matter, few enough to upload in a few seconds
MANY = 20000
# the graphs of one upload: MANY is uploaded in four parts
UPLOAD = 5000
# the graph creation rate for the rate test: a few creations per minute, nothing waits
RATE = 3


def bridge(greycat):
    """The bridge in front of `greycat`. The write volume quota is raised: the test proves GreyCat's ceiling, not the
    bridge quota."""
    bridge_binary.ready(BRIDGE)
    environment = {
        "PATH": os.environ["PATH"], "GREYCAT_URL": greycat.url,
        "GREYCAT_USER": "reader", "GREYCAT_PASSWORD": BRIDGE_PASSWORDS["reader"], "GREYCAT_WRITE_USER": "writer", "GREYCAT_WRITE_PASSWORD": BRIDGE_PASSWORDS["writer"],
        "BRIDGE_PUBLIC_URL": "http://bridge.test/sparql", "BRIDGE_TRUSTED_PROXIES": "1", "BRIDGE_TRUSTED_PROXY_ADDRESSES": "127.0.0.1", "BRIDGE_TEST_LOCAL_TRUSTED_PROXIES": "1",
        "BRIDGE_CLIENT_CONCURRENCY_LIMIT": "0", "BRIDGE_WRITE_MIB_PER_MINUTE": "65536",
    }
    server, port = start_bridge([str(BRIDGE)], environment)
    try:
        assert port, "the bridge stopped before listening"
        yield port
    finally:
        server.kill()
        server.wait()


@pytest.fixture(scope="module")
def capped(tmp_path_factory):
    yield from running_greycat(tmp_path_factory, extra={"TRIPLESTORE_GRAPHS_MAX": str(CEILING)})


@pytest.fixture(scope="module")
def capped_bridge(capped):
    yield from bridge(capped)


@pytest.fixture(scope="module")
def crowded(tmp_path_factory):
    # the upload of 20,000 graphs goes through the bridge: the creation rate is raised, the test proves the read
    yield from running_greycat(tmp_path_factory, extra={"TRIPLESTORE_GRAPH_CREATIONS_PER_MINUTE": str(MANY + 100)})


@pytest.fixture(scope="module")
def crowded_bridge(crowded):
    yield from bridge(crowded)


@pytest.fixture(scope="module")
def rate_limited(tmp_path_factory):
    yield from running_greycat(tmp_path_factory, extra={"TRIPLESTORE_GRAPH_CREATIONS_PER_MINUTE": str(RATE)})


@pytest.fixture(scope="module")
def rate_limited_bridge(rate_limited):
    yield from bridge(rate_limited)


def post(port, path, body, kind, accept=None):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=300)
    headers = {"Content-Type": kind, "X-Forwarded-For": "10.7.1.1"}
    if accept:
        headers["Accept"] = accept
    connection.request("POST", path, body=body.encode(), headers=headers)
    answer = connection.getresponse()
    text = answer.read().decode()
    connection.close()
    return answer.status, text


def update(port, text, path="/sparql"):
    return post(port, path, text, "application/sparql-update")


def select(port, text, path="/sparql"):
    status, body = post(port, path, text, "application/sparql-query", "application/sparql-results+json")
    assert status == 200, (status, body[:300])
    return [{k: v["value"] for k, v in row.items()} for row in json.loads(body)["results"]["bindings"]]


def count(port, graph):
    return int(select(port, f"SELECT (COUNT(*) AS ?n) WHERE {{ GRAPH {graph} {{ ?s ?p ?o }} }}")[0]["n"])


@pytest.mark.timeout(120)  # two starts (GreyCat and bridge), then about ten writes
def test_beyond_the_ceiling_a_new_graph_is_refused_through_every_entry_point(capped, capped_bridge):
    present = capped.call("sparql_api::graphs", [])
    for i in range(CEILING - len(present)):
        capped.call("load_api::create_graph", [f"<urn:e:b{i}>", 0, 256, None, None])
    before = sorted(capped.call("sparql_api::graphs", []))
    assert len(before) == CEILING
    existing = next(g for g in before if g != "default")
    triples = capped.call("load_api::count", [existing])
    entry_points = {
        "/sparql": update(capped_bridge, f'INSERT DATA {{ GRAPH {existing} {{ <urn:e:s> <urn:e:p> "x" }} GRAPH <urn:e:new> {{ <urn:e:s> <urn:e:p> "x" }} }}'),
        "/greycat/sparql": update(capped_bridge, 'INSERT DATA { GRAPH <urn:e:new> { <urn:e:s> <urn:e:p> "x" } }', "/greycat/sparql"),
        "/store": post(capped_bridge, "/store", f'<urn:e:s> <urn:e:p> "x" {existing} .\n<urn:e:s> <urn:e:p> "x" <urn:e:new> .\n', "application/n-quads"),
        "/store?graph": post(capped_bridge, "/store?graph=urn:e:new", '<urn:e:s> <urn:e:p> "x" .\n', "application/n-triples"),
        "/greycat/store": post(capped_bridge, "/greycat/store?graph=urn:e:new", '<urn:e:s> <urn:e:p> "x" .\n', "application/n-triples"),
    }
    with pytest.raises(urllib.error.HTTPError) as refusal:
        capped.call("load_api::create_graph", ["<urn:e:new>", 0, 256, None, None])
    direct = refusal.value.read().decode("utf-8", "replace")
    print(f"Ceiling of {CEILING} graphs: " + "; ".join(f"{p} {s}" for p, (s, _) in entry_points.items()) + f"; create_graph: {direct[:120]}")
    for entry_point, (status, text) in entry_points.items():
        assert status == 413, (entry_point, status, text[:300])
        # "Nothing was written": the bridge's refusal text
        assert "TRIPLESTORE_GRAPHS_MAX" in text and "Nothing was written" in text, (entry_point, text[:300])
    assert "too many graphs" in direct and "TRIPLESTORE_GRAPHS_MAX" in direct, direct
    # nothing is written, not even in the graph that exists
    assert sorted(capped.call("sparql_api::graphs", [])) == before
    assert capped.call("load_api::count", [existing]) == triples
    # a graph that exists can still be written and cleared
    assert update(capped_bridge, f'INSERT DATA {{ GRAPH {existing} {{ <urn:e:s> <urn:e:p> "y" }} }}')[0] in (200, 204)
    assert update(capped_bridge, f"CLEAR GRAPH {existing}")[0] in (200, 204)
    assert sorted(capped.call("sparql_api::graphs", [])) == before


@pytest.mark.timeout(120)  # two starts, then about ten writes
def test_a_bridge_account_cannot_reach_the_ceiling_in_a_few_seconds(rate_limited, rate_limited_bridge):
    """A single N-Quads upload by a write account (5 MB) would be enough to create the 100,000 graphs of the ceiling
    and close graph creation to everyone. Accounts without `load` have a creation rate
    (`TRIPLESTORE_GRAPH_CREATIONS_PER_MINUTE`): beyond it, 429, nothing is written, through every entry point. The loader
    (`load`) takes nothing from it, and a graph that exists can still be written and cleared."""
    before = sorted(rate_limited.call("sparql_api::graphs", []))
    quads = lambda start, n: "".join(f'<urn:e:s> <urn:e:p> "x" <urn:e:d{i}> .\n' for i in range(start, start + n))
    # an upload that creates more graphs than one minute's rate: refused whole
    too_many = post(rate_limited_bridge, "/store", quads(0, RATE + 1), "application/n-quads")
    assert sorted(rate_limited.call("sparql_api::graphs", [])) == before
    # one minute's rate in one upload goes through; one more creation, through every entry point, is refused
    just_enough = post(rate_limited_bridge, "/store", quads(0, RATE), "application/n-quads")
    entry_points = {
        "/sparql": update(rate_limited_bridge, 'INSERT DATA { GRAPH <urn:e:new> { <urn:e:s> <urn:e:p> "x" } }'),
        "/greycat/sparql": update(rate_limited_bridge, 'INSERT DATA { GRAPH <urn:e:new> { <urn:e:s> <urn:e:p> "x" } }', "/greycat/sparql"),
        "/store": post(rate_limited_bridge, "/store?graph=urn:e:new", '<urn:e:s> <urn:e:p> "x" .\n', "application/n-triples"),
        "/greycat/store": post(rate_limited_bridge, "/greycat/store?graph=urn:e:new", '<urn:e:s> <urn:e:p> "x" .\n', "application/n-triples"),
    }
    print(f"Rate of {RATE}: {RATE + 1} graphs {too_many[0]}, {RATE} graphs {just_enough[0]}; " + "; ".join(f"{p} {s}" for p, (s, _) in entry_points.items()))
    assert too_many[0] == 429 and "TRIPLESTORE_GRAPH_CREATIONS_PER_MINUTE" in too_many[1] and "Nothing was written" in too_many[1], too_many
    assert just_enough[0] in (200, 201, 204), just_enough
    for entry_point, (status, text) in entry_points.items():
        assert status == 429, (entry_point, status, text[:300])
        assert "TRIPLESTORE_GRAPH_CREATIONS_PER_MINUTE" in text and "Nothing was written" in text, (entry_point, text[:300])
    assert len(rate_limited.call("sparql_api::graphs", [])) == len(before) + RATE
    # a graph that exists can still be written and cleared, without taking anything from the rate
    assert update(rate_limited_bridge, 'INSERT DATA { GRAPH <urn:e:d0> { <urn:e:s> <urn:e:p> "y" } }')[0] in (200, 204)
    assert update(rate_limited_bridge, "CLEAR GRAPH <urn:e:d0>")[0] in (200, 204)
    # the loader (automate account, `load` permission) can still create
    rate_limited.call("load_api::create_graph", ["<urn:e:by_the_loader>", 0, 256, None, None])
    assert "<urn:e:by_the_loader>" in rate_limited.call("sparql_api::graphs", [])


@pytest.mark.timeout(300)  # two starts, an upload of 20,000 graphs, then a few writes and reads
def test_in_front_of_twenty_thousand_graphs_a_write_and_a_read_through_sparql_go_through(crowded, crowded_bridge):
    # four uploads of 5,000 graphs: each upload stays short
    for start in range(0, MANY, UPLOAD):
        body = "".join(f'<urn:e:s> <urn:e:p> "{i}" <urn:e:g{i:07d}> .\n' for i in range(start, min(start + UPLOAD, MANY)))
        status, text = post(crowded_bridge, "/store", body, "application/n-quads")
        assert status in (200, 201, 204), (start, status, text[:300])
    assert len(crowded.call("sparql_api::graphs", [])) >= MANY
    named_write = update(crowded_bridge, 'INSERT DATA { GRAPH <urn:e:h> { <urn:e:h> <urn:e:p> "one" } }')
    default_write = update(crowded_bridge, 'INSERT DATA { <urn:e:h> <urn:e:p> "two" }')
    named = select(crowded_bridge, "SELECT ?o WHERE { GRAPH <urn:e:h> { <urn:e:h> <urn:e:p> ?o } }")
    default = select(crowded_bridge, "SELECT ?o WHERE { <urn:e:h> <urn:e:p> ?o }")
    through_greycat = select(crowded_bridge, "SELECT ?o WHERE { GRAPH <urn:e:h> { <urn:e:h> <urn:e:p> ?o } }", "/greycat/sparql")
    print(f"In front of {MANY} graphs: named write {named_write[0]}, default {default_write[0]}; read {named}, {default}, through GreyCat {through_greycat}")
    assert named_write[0] in (200, 204) and default_write[0] in (200, 204), (named_write, default_write)
    assert named == [{"o": "one"}] and default == [{"o": "two"}] and through_greycat == [{"o": "one"}]


@pytest.mark.timeout(120)  # a few writes of 4,096-byte names
def test_hash_collision_pairs_stay_apart_at_the_default_setting(crowded, crowded_bridge):
    """The hash collision pairs, replayed through `/sparql`, at the default address setting (4,096 bytes): each graph
    keeps its triples through CLEAR, DROP and the re-creation of the other."""
    pairs = collision_pairs(4096)
    for a, b in pairs:
        assert update(crowded_bridge, f'INSERT DATA {{ GRAPH {a} {{ <urn:c:s> <urn:c:p> "a" }} }}')[0] in (200, 204)
        assert update(crowded_bridge, f'INSERT DATA {{ GRAPH {b} {{ <urn:c:s> <urn:c:p> "b1" . <urn:c:s> <urn:c:p> "b2" }} }}')[0] in (200, 204)
    counts = [(count(crowded_bridge, a), count(crowded_bridge, b)) for a, b in pairs]
    a, b = pairs[0]
    update(crowded_bridge, f"CLEAR GRAPH {b}")
    after_clear = (count(crowded_bridge, a), count(crowded_bridge, b))
    update(crowded_bridge, f"DROP GRAPH {a}")
    update(crowded_bridge, f'INSERT DATA {{ GRAPH {b} {{ <urn:c:s> <urn:c:p> "b3" }} }}')
    update(crowded_bridge, f'INSERT DATA {{ GRAPH {a} {{ <urn:c:s> <urn:c:p> "a2" }} }}')
    end = (count(crowded_bridge, a), count(crowded_bridge, b))
    print(f"Same hash, {len(pairs)} pairs of 4,096 bytes: triples {counts}; after CLEAR of B {after_clear}; after DROP of A and rewrites {end}")
    assert counts == [(1, 2)] * len(pairs)
    assert after_clear == (1, 0) and end == (1, 1)
