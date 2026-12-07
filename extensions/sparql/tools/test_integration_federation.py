"""Federated queries end to end: two real GreyCat instances, each behind its own real compiled bridge, on this machine.

Instance A holds people and their city of birth. Instance B holds the cities: their population and their name, in two
graphs. A query sent to A joins the two through a `SERVICE` block that names B:
- through the embedded Oxigraph architecture (`/sparql`), the Oxigraph engine of bridge A calls bridge B for the block;
- through the GreyCat-native architecture (`/greycat/sparql`), bridge A calls bridge B, writes its solutions as
  `VALUES`, and GreyCat A computes the rest.
Each result is compared with that of an in-memory Oxigraph loaded with the union of the two instances.

Zero trust: bridge A never sends B the `Authorization` header it received. The client gives its identity for B in the
`SPARQL-Service-Authorization` header. Each database has its own accounts (`alice` on A, `alice2` on B) and its own
token key. Every combination is tried: password or token on A, password or token on B, and a public source with no
identity. Rights apply on each instance: an account B does not know sees nothing of B, and a token bound to one graph
of B sees only that graph. Each database has its own name (`BRIDGE_INSTANCE_NAME`, `triplestore-a` and `triplestore-b`): a
token that the client restricts to one database is admitted by that database only.

The addresses of these tests are private: the list of instances (`BRIDGE_FEDERATION_INSTANCES`) allows them, without
`BRIDGE_TEST_PRIVATE_LOAD_TARGETS`.

Requirements: GreyCat in ../server/bin, the bridge built in release mode (`cargo build --release` in
../bridge), and `pyoxigraph==0.5.13`; otherwise these tests are skipped. The measured durations are shown
with `-s`.
"""
import base64
import contextlib
import http.server
import json
import os
import secrets
import shutil
import signal
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

import bridge_binary
import test_integration_loading as loading

pyoxigraph = pytest.importorskip("pyoxigraph")

BRIDGE = Path(__file__).resolve().parent.parent / "bridge" / "target" / "release" / "oxigraph-bridge"
E = "http://example.org/"
PEOPLE, OPEN, RESERVED = "urn:a:people", "urn:b:open", "urn:b:reserved"
CITIES, PERSONS = 10_000, 500
XSD_STRING, XSD_INTEGER = "http://www.w3.org/2001/XMLSchema#string", "http://www.w3.org/2001/XMLSchema#integer"
# the text of a query rewritten with 10,000 solutions goes beyond the 512 KiB default of GreyCat and of the bridge
TEXT_MAX_KIB = "4096"


def quads_of_a():
    """The people of A: person j was born in city 7 j, and has an age."""
    born = [(f"<{E}person{j}>", f"<{E}bornIn>", f"<{E}city{j * 7 % CITIES}>", PEOPLE) for j in range(PERSONS)]
    return born + [(f"<{E}person{j}>", f"<{E}age>", f'"{20 + j % 60}"^^<{XSD_INTEGER}>', PEOPLE) for j in range(PERSONS)]


def quads_of_b():
    """The cities of B. Even cities are in the open graph, odd ones in the reserved graph. The first ten and the first
    thousand are marked, to ask for a block of 10, 1,000 or 10,000 solutions."""
    quads = []
    for i in range(CITIES):
        graph = OPEN if i % 2 == 0 else RESERVED
        quads.append((f"<{E}city{i}>", f"<{E}population>", f'"{1000 + i}"^^<{XSD_INTEGER}>', graph))
        if i < 1000:
            quads.append((f"<{E}city{i}>", f"<{E}among1000>", f"<{E}yes>", graph))
        if i < 10:
            quads.append((f"<{E}city{i}>", f"<{E}among10>", f"<{E}yes>", graph))
            # values that must cross the VALUES unchanged: language, quotes, line break, accents
            quads.append((f"<{E}city{i}>", f"<{E}name>", f'"Ville \\"n° {i}\\"\\nà l\'ouest"@fr', graph))
    return quads


def loaded(greycat, quads, mark):
    for start in range(0, len(quads), 2000):
        by_graph = {}
        for s, p, o, graph in quads[start:start + 2000]:
            by_graph.setdefault(graph, []).append(f"{s} {p} {o} .")
        text = "INSERT DATA { " + " ".join(f"GRAPH <{graph}> {{ {' '.join(rows)} }}" for graph, rows in by_graph.items()) + " }"
        greycat.call("sparql_api::update", [text, False, f"{mark}{start}", None, None])


def second_greycat(tmp_path_factory, extra):
    """A second GreyCat, started from a copy of the server folder: the first one already holds the `gcdata` link of the
    original folder. Returns the launcher and the client."""
    copy = tmp_path_factory.mktemp("server-b") / "server"
    shutil.copytree(loading.SERVER, copy, symlinks=True, ignore=shutil.ignore_patterns("gcdata", "files", "store"))

    def start(port):
        # a fresh store for each port attempt: that of a stopped attempt keeps its lock
        store = tmp_path_factory.mktemp("store-b")
        env = {**loading.server_environment(), "GC_STORE_DIR": str(store), "GC_CACHE": "1GB", "GC_STORE_SIZE": "2GB",
               "GC_AUTOMATE_PASSWORD": "local-test-password-over-32-chars", "GC_READER_PASSWORD": loading.BRIDGE_PASSWORDS["reader"],
               "GC_WRITER_PASSWORD": loading.BRIDGE_PASSWORDS["writer"], "GC_START_TIMEOUT_SECONDS": "60", "GC_PORT": str(port),
               **loading.TEST_SERVER_WORKERS, **extra}
        server = loading.launch(["bash", str(copy / "scripts" / "run.sh")], env, copy, store / "server.log", f"second server, store {store}")
        loading.STARTED.append((server.pid, str(store)))
        return server

    # the port picked then released is checked against this GreyCat before any call (see `loading.owned_port`)
    return loading.launch_owned(start, ended)


def ended(server):
    """Stops the second GreyCat by its process group, and checks that it has gone."""
    loading.LIVE.pop(server.pid, None)
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(server.pid, signal.SIGTERM)
    try:
        server.wait(timeout=60)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(server.pid, signal.SIGKILL)
        server.wait(timeout=30)
    deadline = time.time() + 30
    while loading.group_lives(server.pid) and time.time() < deadline:
        time.sleep(0.2)
    assert not loading.group_lives(server.pid), f"the second test GreyCat of group {server.pid} is still alive"


class Hidden(str):
    """A test identity: it is not shown when a test fails."""

    def __repr__(self):
        return "<test identity>"


def basic(user, password):
    return Hidden("Basic " + base64.b64encode(f"{user}:{password}".encode()).decode())


@pytest.fixture(scope="module")
def instances(tmp_path_factory):
    """The two instances, with their data loaded: the address of each bridge, the test identities, and an in-memory
    Oxigraph loaded with the union of the two."""
    bridge_binary.ready(BRIDGE)
    extra = {"TRIPLESTORE_QUERY_TEXT_MAX_KIB": TEXT_MAX_KIB}
    first = loading.running_greycat(tmp_path_factory, extra=extra)
    greycat_a = next(first)
    servers, second = [], None
    try:
        second, port_b = second_greycat(tmp_path_factory, extra)
        greycat_b, deadline = None, time.time() + 90
        while greycat_b is None:
            try:
                greycat_b = loading.Fast(f"http://127.0.0.1:{port_b}", password="local-test-password-over-32-chars")
            except OSError:
                if time.time() > deadline:
                    raise
                time.sleep(0.5)
        loading.bridge_accounts_ready(port_b, extra, deadline)
        loaded(greycat_a, quads_of_a(), "a")
        loaded(greycat_b, quads_of_b(), "b")
        # the test identities are drawn at random on each run, and written nowhere
        # 43 characters: the bridge refuses an account password shorter than 32
        alice, alice2, bob = secrets.token_urlsafe(32), secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        # each database has its own token key, drawn in memory
        keys = {name: dict(line.split("=", 1) for line in subprocess.run([str(BRIDGE), "token", "keys"], env={"PATH": os.environ["PATH"]}, capture_output=True, text=True, check=True).stdout.splitlines() if "=" in line) for name in ("a", "b")}

        def token(base, user, *graphs):
            options = [part for graph in graphs for part in ("--read-graph", graph)]
            issued = subprocess.run([str(BRIDGE), "token", "issue", "--user", user, "--right", "read", "--days", "1", *options],
                                    env={"PATH": os.environ["PATH"], "BRIDGE_BISCUIT_PRIVATE_KEY": keys[base]["BRIDGE_BISCUIT_PRIVATE_KEY"]}, capture_output=True, text=True, check=True)
            return Hidden("Bearer " + issued.stdout.strip())

        def aimed(base, held, instance):
            """The token `held` of database `base`, restricted by the client to instance `instance`, with no private key."""
            narrowed = subprocess.run([str(BRIDGE), "token", "attenuate", "--instance", instance],
                                      env={"PATH": os.environ["PATH"], "BRIDGE_BISCUIT_PUBLIC_KEY": keys[base]["BRIDGE_BISCUIT_PUBLIC_KEY"],
                                           "BRIDGE_BISCUIT_TOKEN": held.removeprefix("Bearer ")}, capture_output=True, text=True, check=True)
            return Hidden("Bearer " + narrowed.stdout.strip())

        public, public_seen = public_source()

        common = {"PATH": os.environ["PATH"], "GREYCAT_USER": "reader", "GREYCAT_PASSWORD": loading.BRIDGE_PASSWORDS["reader"],
                  "BRIDGE_UNION_DEFAULT_GRAPH": "1", "BRIDGE_TOKENS_GREYCAT_NATIVE": "1", "BRIDGE_FEDERATION": "1",
                  "BRIDGE_FEDERATION_QUERY_TEXT_MAX_KIB": TEXT_MAX_KIB, "BRIDGE_METRICS_OPEN": "1",
                  # one test sends 200 federated queries in a row, from the same client: above the default 60 per minute
                  "BRIDGE_FEDERATION_CALLS_PER_MINUTE": "1000"}
        # each bridge names the other; A also names the public source. Only A knows bob. B also knows A's alice account,
        # password included: with no identity given for B, its refusal proves that A relays nothing.
        # Each bridge names the other and knows its own address (BRIDGE_PUBLIC_URL): both ports are chosen before the
        # launch. Picked then released, another process may take them in the meantime: a bridge is kept only if it
        # says itself, on its listening line, that it listens on its own port (`loading.start_bridge`). Otherwise both
        # are stopped, and everything starts again with two other ports.
        for _ in range(5):
            port_a = loading.free_port()
            port_bridge_b = next(port for port in iter(loading.free_port, None) if port != port_a)
            urls = {"a": f"http://127.0.0.1:{port_a}", "b": f"http://127.0.0.1:{port_bridge_b}"}
            for name, port, greycat, instances_, more in (
                    ("a", port_a, greycat_a, f"{urls['b']}/greycat/sparql,{public}", {"SPARQL_USER": "alice", "SPARQL_PASSWORD": alice, "SPARQL_ACCOUNTS": f"bob:read:{bob}"}),
                    ("b", port_bridge_b, greycat_b, f"{urls['a']}/greycat/sparql", {"SPARQL_USER": "alice2", "SPARQL_PASSWORD": alice2, "SPARQL_ACCOUNTS": f"alice:read:{alice}"})):
                environment = {**common, "GREYCAT_URL": greycat.url, "BRIDGE_PUBLIC_URL": f"{urls[name]}/sparql",
                               "BRIDGE_BISCUIT_PUBLIC_KEY": keys[name]["BRIDGE_BISCUIT_PUBLIC_KEY"], "BRIDGE_INSTANCE_NAME": f"triplestore-{name}",
                               "BRIDGE_FEDERATION_INSTANCES": instances_, **more}
                server, got = loading.start_bridge([str(BRIDGE)], environment, port=port)
                servers.append(server)
                if got is None:
                    break
            else:
                break
            for server in servers:
                server.kill()
                server.wait()
            servers.clear()
        else:
            pytest.fail("the two bridges never each got the port the other one knows: taken by another process")
        store = pyoxigraph.Store()
        nquads = "".join(f"{s} {p} {o} <{graph}> .\n" for s, p, o, graph in quads_of_a() + quads_of_b())
        store.load(input=nquads.encode(), format=pyoxigraph.RdfFormat.N_QUADS)
        yield {"a": urls["a"], "b": urls["b"], "greycat_a": greycat_a.url, "alice": basic("alice", alice), "alice2": basic("alice2", alice2), "bob": basic("bob", bob),
               "token_a": lambda *graphs: token("a", "alice", *graphs), "token_b": lambda *graphs: token("b", "alice2", *graphs), "aimed": aimed,
               "public": public, "public_seen": public_seen, "store": store}
    finally:
        for server in servers:
            server.kill()
            server.wait()
        if second is not None:
            ended(second)
        first.close()


def public_source():
    """A fake public triple store, on this machine: it records the headers it receives and returns one solution.
    Returns its address and the list of headers received."""
    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            seen.append({name.lower(): value for name, value in self.headers.items()})
            body = json.dumps({"head": {"vars": ["label"]}, "results": {"bindings": [{"label": {"type": "literal", "value": "public"}}]}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/sparql-results+json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_address[1]}/sparql", seen


def asked(url, text, identity, given=None, timeout=300):
    """Sends a query. `given`: the identity given for instance B (`SPARQL-Service-Authorization`). Returns the status
    and, for a 200 answer, its rows in a comparable form."""
    headers = {"Content-Type": "application/sparql-query", "Accept": "application/sparql-results+json", "Authorization": identity}
    if given is not None:
        headers["SPARQL-Service-Authorization"] = f"{given[0]}/greycat/sparql {given[1]}"
    request = urllib.request.Request(url, data=text.encode(), headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as answer:
            read = json.loads(answer.read())
    except urllib.error.HTTPError as refused:
        return refused.code, refused.read().decode()

    def term(value):
        if value["type"] == "uri":
            return ("uri", value["value"])
        return ("literal", value["value"], value.get("xml:lang", ""), "" if "xml:lang" in value else value.get("datatype", XSD_STRING))

    names = sorted(read["head"]["vars"])
    return 200, sorted((tuple(term(row[name]) if name in row else None for name in names) for row in read["results"]["bindings"]), key=repr)


def reference(store, text):
    """The rows Oxigraph returns for the same query, in the same form."""
    found = store.query(text, use_default_graph_as_union=True)
    names = sorted(variable.value for variable in found.variables)

    def term(value):
        if value is None:
            return None
        if isinstance(value, pyoxigraph.NamedNode):
            return ("uri", value.value)
        return ("literal", value.value, value.language or "", "" if value.language else value.datatype.value)

    return sorted((tuple(term(row[name]) for name in names) for row in found), key=repr)


def block(instances, inner, silent=""):
    return f"SERVICE {silent}<{instances['b']}/greycat/sparql> {{ {inner} }}"


# (the query, with @B@ for each remote block; what the block asks of B)
FORMS = [
    ("join", "SELECT ?person ?city ?population { ?person <http://example.org/bornIn> ?city . @B@ }", "?city <http://example.org/among1000> <http://example.org/yes> ; <http://example.org/population> ?population"),
    ("two blocks", "SELECT ?person ?name ?population { ?person <http://example.org/bornIn> ?city . @B@ SERVICE <@URL@> { ?city <http://example.org/population> ?population FILTER(?population < 1100) } }", "?city <http://example.org/name> ?name"),
    ("empty block", "SELECT ?person ?x { ?person <http://example.org/bornIn> ?city . @B@ }",
     "?city <http://example.org/absent> ?x"),
    ("optional", "SELECT ?person ?name { ?person <http://example.org/bornIn> ?city . OPTIONAL { @B@ } } ", "?city <http://example.org/name> ?name"),
    ("minus", "SELECT ?person { ?person <http://example.org/bornIn> ?city MINUS { @B@ } }", "?city <http://example.org/among1000> <http://example.org/yes>"),
    ("union", "SELECT ?city ?name { { ?person <http://example.org/bornIn> ?city FILTER(?city = <http://example.org/city7>) } UNION { @B@ } }", "?city <http://example.org/name> ?name"),
    ("subquery", "SELECT ?person ?total { ?person <http://example.org/bornIn> ?city . { SELECT ?city (SUM(?population) AS ?total) { @B@ } GROUP BY ?city } }", "?city <http://example.org/among10> <http://example.org/yes> ; <http://example.org/population> ?population"),
    ("grouping", "SELECT (COUNT(*) AS ?n) (MAX(?population) AS ?highest) { ?person <http://example.org/bornIn> ?city . @B@ }", "?city <http://example.org/population> ?population . ?city <http://example.org/among1000> ?yes"),
]


@pytest.mark.parametrize("form", FORMS, ids=[form[0] for form in FORMS])
def test_a_federated_query_gives_what_oxigraph_gives_on_the_union_of_both(instances, form):
    _, query, inner = form
    url = f"{instances['b']}/greycat/sparql"
    federated = query.replace("@B@", block(instances, inner)).replace("@URL@", url)
    # the same query on the union of the data: each remote block is an ordinary group there
    local = query.replace("@B@", f"{{ {inner} }}").replace("SERVICE <@URL@>", "")
    expected = reference(instances["store"], local)
    for way in ("/sparql", "/greycat/sparql"):
        status, rows = asked(instances["a"] + way, federated, instances["alice"], (instances["b"], instances["alice2"]))
        assert status == 200, f"{way}: {rows}"
        assert rows == expected, f"{way}: {len(rows)} rows, {len(expected)} expected"
    if form[0] != "empty block":
        assert expected


def test_an_account_unknown_to_the_other_instance_sees_nothing_of_it(instances):
    query = "SELECT ?person ?population { ?person <http://example.org/bornIn> ?city . @B@ }"
    inner = "?city <http://example.org/among10> <http://example.org/yes> ; <http://example.org/population> ?population"
    for way in ("/sparql", "/greycat/sparql"):
        # A knows bob: he reads A
        status, rows = asked(instances["a"] + way, "SELECT ?person { ?person <http://example.org/bornIn> <http://example.org/city7> }", instances["bob"])
        assert (status, len(rows)) == (200, 1), way
        # the identity bob presents to A never goes to B, however it is written: refused before any call
        # in quotes, or followed by a semicolon: refused all the same
        for given in (instances["bob"], Hidden(f'"{instances["bob"]}"'), Hidden(instances["bob"] + ";")):
            status, text = asked(instances["a"] + way, query.replace("@B@", block(instances, inner)), instances["bob"], (instances["b"], given))
            assert status == 400 and "carries the identity this request presents" in text, f"{way}: {status} {text}"
        # B does not know bob: a bob account given for B fails, and the answer says that B refused the identity given
        for_b = basic("bob", os.urandom(24).hex())
        status, text = asked(instances["a"] + way, query.replace("@B@", block(instances, inner)), instances["bob"], (instances["b"], for_b))
        assert status == 502 and "answered 401" in text and "refuses the identity the client gave" in text and "population" not in text.replace("?population", ""), f"{way}: {status} {text}"
        # with SILENT too: an identity refusal stops the query, and nothing of B is read
        status, text = asked(instances["a"] + way, query.replace("@B@", block(instances, inner, "SILENT ")), instances["bob"], (instances["b"], for_b))
        assert status == 502 and "answered 401" in text and "population" not in text.replace("?population", ""), f"{way}: {status} {text}"
        # alice, who has an account on each database, sees the populations when she gives her identity for B
        status, rows = asked(instances["a"] + way, query.replace("@B@", block(instances, inner)), instances["alice"], (instances["b"], instances["alice2"]))
        assert status == 200 and len(rows) == 2 and all(row[1] is not None for row in rows), f"{way}: {status} {rows}"


def test_the_account_of_a_never_reaches_b(instances):
    """Zero trust: B also knows alice, with the same password as A. With no identity given for B, bridge A sends
    nothing: B refuses (401), whereas the header A received would have opened it."""
    query = "SELECT ?person ?population { ?person <http://example.org/bornIn> ?city . @B@ }"
    inner = "?city <http://example.org/among10> <http://example.org/yes> ; <http://example.org/population> ?population"
    for way in ("/sparql", "/greycat/sparql"):
        status, text = asked(instances["a"] + way, query.replace("@B@", block(instances, inner)), instances["alice"])
        assert status == 502 and "answered 401" in text and "asks for an identity" in text, f"{way}: {status} {text}"
        # an identity given for an address other than B: refused before any call
        status, text = asked(instances["a"] + way, query.replace("@B@", block(instances, inner)), instances["alice"], (instances["a"], instances["alice"]))
        assert status == 400 and "SPARQL-Service-Authorization" in text, f"{way}: {status} {text}"


def test_a_token_bound_to_one_graph_of_the_other_instance_sees_only_that_graph(instances):
    query = "SELECT ?person ?city ?population { ?person <http://example.org/bornIn> ?city . @B@ }"
    inner = ("?city <http://example.org/among1000> <http://example.org/yes> ; "
             "<http://example.org/population> ?population")
    federated = query.replace("@B@", block(instances, inner))
    everything = reference(instances["store"], query.replace("@B@", f"{{ {inner} }}"))
    # what Oxigraph returns without B's reserved graph
    without_reserved = reference(instances["store"], query.replace("@B@", f"{{ GRAPH <{OPEN}> {{ {inner} }} }}"))
    assert 0 < len(without_reserved) < len(everything)
    on_a = instances["token_a"](PEOPLE)
    narrow, wide = instances["token_b"](OPEN), instances["token_b"](OPEN, RESERVED)
    for way in ("/sparql", "/greycat/sparql"):
        # A by password, B by a token of B bound to the open graph
        status, rows = asked(instances["a"] + way, federated, instances["alice"], (instances["b"], narrow))
        assert status == 200, f"{way}: {rows}"
        assert rows == without_reserved, f"{way}: {len(rows)} rows, {len(without_reserved)} expected"
        # A and B by token, each token issued with its own database's key
        status, rows = asked(instances["a"] + way, federated, on_a, (instances["b"], wide))
        assert status == 200 and rows == everything, f"{way}: {status}"
        status, rows = asked(instances["a"] + way, federated, on_a, (instances["b"], narrow))
        assert status == 200 and rows == without_reserved, f"{way}: {status}"
        # A by token, B by password
        status, rows = asked(instances["a"] + way, federated, on_a, (instances["b"], instances["alice2"]))
        assert status == 200 and rows == everything, f"{way}: {status}"
        # the token presented to A never goes to B: refused before any call
        # as an exact copy, even in quotes or with `Bearer:` stuck to it
        for given in (on_a, Hidden(f'"{on_a}"'), Hidden(on_a.replace("Bearer ", "Bearer:", 1))):
            status, text = asked(instances["a"] + way, federated, on_a, (instances["b"], given))
            assert status == 400 and "carries the identity this request presents" in text, f"{way}: {status} {text}"
        # another token of A goes to B, which refuses it, and the reverse: each database has its own key
        status, text = asked(instances["a"] + way, federated, on_a, (instances["b"], instances["token_a"](OPEN)))
        assert status == 502 and "answered 401" in text, f"{way}: {status} {text}"
        status, text = asked(instances["a"] + way, federated, narrow, (instances["b"], narrow))
        assert status == 401, f"{way}: {status} {text}"
        # a token of A that does not read the people: the join is empty
        only_open = instances["token_a"](OPEN)
        status, rows = asked(instances["a"] + way, federated, only_open, (instances["b"], wide))
        assert (status, rows) == (200, []), f"{way}: {status} {rows}"


def test_a_token_aimed_by_the_client_at_one_instance_is_admitted_by_it_only(instances):
    """The client itself restricts each token to the database that issued it (`token attenuate --instance`). Each
    bridge tells the token its name: a token aimed at another database is refused (403), and the federated query
    stops."""
    query = "SELECT ?person ?population { ?person <http://example.org/bornIn> ?city . @B@ }"
    inner = "?city <http://example.org/among10> <http://example.org/yes> ; <http://example.org/population> ?population"
    federated = query.replace("@B@", block(instances, inner))
    on_a, on_b = instances["token_a"](), instances["token_b"]()
    a_for_a, a_for_b = instances["aimed"]("a", on_a, "triplestore-a"), instances["aimed"]("a", on_a, "triplestore-b")
    b_for_b, b_for_a = instances["aimed"]("b", on_b, "triplestore-b"), instances["aimed"]("b", on_b, "triplestore-a")
    for way in ("/sparql", "/greycat/sparql"):
        # each token aimed at its own database: the federated query goes through, as with the full tokens
        status, rows = asked(instances["a"] + way, federated, a_for_a, (instances["b"], b_for_b))
        assert status == 200 and len(rows) == 2 and all(row[1] is not None for row in rows), f"{way}: {status} {rows}"
        # A refuses a token of its own key aimed at B
        status, text = asked(instances["a"] + way, federated, a_for_b, (instances["b"], b_for_b))
        assert status == 403, f"{way}: {status} {text}"
        # B refuses a token of its own key aimed at A: the query stops, and says that B refused
        status, text = asked(instances["a"] + way, federated, a_for_a, (instances["b"], b_for_a))
        assert status == 502 and "answered 403" in text and "population" not in text.replace("?population", ""), f"{way}: {status} {text}"


def test_a_public_source_never_receives_an_identity(instances):
    """A public source, with no identity given: it receives no `Authorization` header, whatever identity is presented
    to A (password or token), even when the client gives one for B in the same query."""
    public = instances["public"]
    alone = f"SELECT ?label {{ SERVICE <{public}> {{ ?s <http://example.org/label> ?label }} }}"
    with_b = f"SELECT ?label ?population {{ SERVICE <{public}> {{ ?s <http://example.org/label> ?label }} {block(instances, '<http://example.org/city2> <http://example.org/population> ?population')} }}"
    before = len(instances["public_seen"])
    for way in ("/sparql", "/greycat/sparql"):
        for identity in (instances["alice"], instances["token_a"](PEOPLE)):
            status, rows = asked(instances["a"] + way, alone, identity)
            assert status == 200 and len(rows) == 1, f"{way}: {status} {rows}"
            status, rows = asked(instances["a"] + way, with_b, identity, (instances["b"], instances["alice2"]))
            assert status == 200 and len(rows) == 1 and rows[0][1] is not None, f"{way}: {status} {rows}"
    seen = instances["public_seen"][before:]
    assert len(seen) == 8 and all("authorization" not in headers and "sparql-service-authorization" not in headers for headers in seen), seen


def test_a_real_loop_between_the_two_instances_is_refused(instances):
    """A block inside a block is refused by A before any call, with the accounts of each database given. An outside
    instance that follows SERVICE would call A back without the mark. B receives nothing, and the refusal does not
    count against alice: she still reads both databases. The W3C test `service3` (nested block) hits this refusal."""
    counters = lambda name: urllib.request.urlopen(f"{instances[name]}/metrics", timeout=10).read().decode()
    requests_of = lambda name: sum(int(line.rsplit(" ", 1)[1]) for line in counters(name).splitlines() if line.startswith("bridge_requests_total{architecture=\"oxigraph\"") or line.startswith("bridge_requests_total{architecture=\"greycat\""))
    for way in ("/sparql", "/greycat/sparql"):
        before_a, before_b = requests_of("a"), requests_of("b")
        # A calls B, which the query asks to call A; then B inside B
        for inner in (instances["a"], instances["b"]):
            looping = f"SELECT * {{ SERVICE <{instances['b']}/greycat/sparql> {{ SERVICE <{inner}/greycat/sparql> {{ ?s <http://example.org/bornIn> ?o }} }} }}"
            status, text = asked(instances["a"] + way, looping, instances["alice"], (instances["b"], instances["alice2"]))
            assert status == 400 and "inside another SERVICE block" in text and "identity" not in text, f"{way}: {status} {text}"
        # A received only the client's queries, B nothing
        assert requests_of("a") - before_a == 2, way
        assert requests_of("b") == before_b, way
        # A does not query itself either
        status, text = asked(instances["a"] + way, f"SELECT * {{ SERVICE <{instances['a']}/greycat/sparql> {{ ?s <http://example.org/bornIn> ?o }} }}", instances["alice"])
        assert status == 400 and "SERVICE refused" in text, f"{way}: {status} {text}"
        # alice is not throttled: the well-written federated query goes through, her identity for B included
        status, rows = asked(instances["a"] + way, f"SELECT ?p {{ SERVICE <{instances['b']}/greycat/sparql> {{ <http://example.org/city2> <http://example.org/population> ?p }} }}", instances["alice"], (instances["b"], instances["alice2"]))
        assert status == 200 and len(rows) == 1, f"{way}: {status} {rows}"


# the benchmark repeats the federated query in each architecture: from about ten seconds to well over thirty on a
# loaded machine
@pytest.mark.timeout(180)
def test_benchmark_of_the_federated_query_in_both_architectures(instances):
    """The duration of the cross-instance query, for a remote block of 10, 1,000 and 10,000 solutions. Shown with
    `-s`."""
    inners = {10: "?city <http://example.org/among10> <http://example.org/yes> ; "
                  "<http://example.org/population> ?population",
              1000: "?city <http://example.org/among1000> <http://example.org/yes> ; "
                    "<http://example.org/population> ?population",
              10000: "?city <http://example.org/population> ?population"}
    # the local part: a single pattern, then a join of two patterns, which the embedded Oxigraph architecture does call by call
    locals_ = {"one local pattern":
               "SELECT ?person ?city ?population { ?person <http://example.org/bornIn> ?city . @B@ }",
               "local join of two patterns": "SELECT ?person ?age ?population { ?person <http://example.org/bornIn> ?city . ?person <http://example.org/age> ?age . @B@ }"}
    for (local, query), (size, inner) in [(one, other) for one in locals_.items() for other in inners.items()]:
        expected = reference(instances["store"], query.replace("@B@", f"{{ {inner} }}"))
        # the block alone, sent straight to B: what the remote call costs
        started = time.monotonic()
        status, rows = asked(f"{instances['b']}/greycat/sparql", f"SELECT * {{ {inner} }}", instances["alice2"])
        alone = time.monotonic() - started
        assert status == 200 and len(rows) == size
        said = [f"{local}, block of {size} solutions (alone on B: {alone:.2f} s, {len(expected)} joined rows)"]
        for way in ("/sparql", "/greycat/sparql"):
            times = []
            # the local join costs 500 calls to GreyCat through the embedded Oxigraph architecture: a single run, to spare the machine
            for _ in range(3 if local == "one local pattern" else 1):
                started = time.monotonic()
                status, rows = asked(instances["a"] + way, query.replace("@B@", block(instances, inner)), instances["alice"], (instances["b"], instances["alice2"]))
                times.append(time.monotonic() - started)
                assert status == 200, f"{way} {size}: {rows}"
                assert rows == expected, f"{way} {size}"
            said.append(f"{way}: {sorted(times)[len(times) // 2]:.2f} s ({'median of 3' if len(times) == 3 else 'one run'})")
        print("BENCHMARK " + "; ".join(said))


# A value returned by B, made up here by the client in the block, which would close a long string and read a graph
# the query does not name if GreyCat read the VALUES inside a string
HOSTILE = "\"''') BIND('injected' AS ?z) GRAPH <urn:a:people> { ?s2 ?p2 ?o2 } #\""
BEFORE = ["# x{eol}", "FILTER(STR(?a) != # {eol}'''\n'z' || ''') ", "# '''{eol}", "FILTER(STR(?a) != '''x''') ", "#{eol}"]
AFTER = ["FILTER(STR(?a) != ''')# ''')\n", "# '''{eol}", "FILTER(STR(?a) != \"\"\"x\"\"\") ", "#{eol}"]


def test_the_rewritten_text_is_read_by_greycat_as_by_the_bridge(instances):
    """Comments ended by \\r, \\n or \\r\\n placed at random around a SERVICE block: GreyCat never reads a variable or
    a graph the query does not name, and answers as Oxigraph does. A lone \\r ends a comment for the bridge, for
    Oxigraph and for GreyCat alike."""
    import random
    chance = random.Random(1313)
    service = block(instances, f"BIND({HOSTILE} AS ?y)")
    lone = 0
    for _ in range(200):
        eols = [chance.choice(["\r", "\n", "\r\n"]) for _ in range(6)]
        before = "".join(chance.choice(BEFORE).format(eol=eols.pop()) for _ in range(chance.randint(0, 3)))
        after = "".join(chance.choice(AFTER).format(eol=eols.pop()) for _ in range(chance.randint(0, 2)))
        text = f"SELECT * WHERE {{ ?s <http://example.org/age> ?a {before}{service} {after}\n}}"
        status, said = asked(instances["a"] + "/greycat/sparql", text, instances["alice"], (instances["b"], instances["alice2"]))
        lone += any(c == "\r" and text[i + 1:i + 2] != "\n" for i, c in enumerate(text))
        assert status == 200, f"{status} {said} {text!r}"
        assert all(len(row) == 3 and all(term is None or term[1] != "injected" for term in row) for row in said), f"{text!r} {said[:2]}"
        # the same query read by Oxigraph, with the block's value in place of the block
        assert said == reference(instances["store"], text.replace(service, f"BIND({HOSTILE} AS ?y)")), text
    assert lone > 20, lone


X = "http://www.w3.org/2001/XMLSchema#"
R = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
# 48 awkward terms, returned by a source, one by one
TERMS = [("literal", "abc", X + kind) for kind in ["integer", "decimal", "double", "float", "boolean", "dateTime", "date", "long", "int", "byte", "time", "duration", "gYear",
                                                   "nonNegativeInteger", "unsignedByte", "hexBinary", "anyURI", "dateTimeStamp", "dayTimeDuration"]]
TERMS += [("literal", "99999999999999999999999999999999999", X + "integer"), ("literal", "1e999", X + "double"), ("literal", "-0", X + "decimal"),
          ("literal", "x", R + "langString"), ("literal", "x", R + "dirLangString"), ("literal", "<a", R + "XMLLiteral"), ("literal", "<a", R + "HTML"),
          ("literal", "x", R + "JSON"), ("literal", "x", "urn:t"), ("literal", "x", "http://example.org/t#é"), ("literal", "x", X + "string"),
          ("uri", "urn:x", None), ("uri", "http://example.org/é", None), ("uri", "http://example.org/%zz", None), ("uri", "a:b", None), ("uri", "http://example.org/" + "a" * 300000, None),
          ("uri", "http://example.org/a'b", None), ("uri", "urn:" + "%" * 10, None), ("lang", "x", "en-GB-oxendict"), ("lang", "x", "x-private"),
          ("lang", "x", "i-klingon"), ("lang", "x", "en-a-bbb-x-a-ccc"), ("lang", "x", "EN"), ("lang", "x", "en--ltr"),
          ("literal", "￾￿", None), ("literal", "a b", None), ("literal", "\\u0041", None), ("literal", "\\U0001F600", None), ("literal", "a" * 400000, None)]


def test_each_term_of_a_source_is_read_back_by_greycat_or_refused_by_the_bridge(instances, tmp_path):
    """A term returned by a source and written as VALUES by the bridge is read back unchanged by the real GreyCat, or
    refused with 502 by the bridge (failure of the instance). Never a 4xx refusal from GreyCat: it would count against
    a token bearer. An rdf:langString literal with no language is such a case (GreyCat would refuse it, 400)."""
    assert len(TERMS) == 48
    current = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            kind, value, extra = current["term"]
            term = {"type": "uri" if kind == "uri" else "literal", "value": value}
            if kind == "literal" and extra:
                term["datatype"] = extra
            if kind == "lang":
                term["xml:lang"] = extra
            body = json.dumps({"head": {"vars": ["v"]}, "results": {"bindings": [{"v": term}]}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/sparql-results+json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    source = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=source.serve_forever, daemon=True).start()
    at = f"http://127.0.0.1:{source.server_address[1]}/sparql"
    environment = {"PATH": os.environ["PATH"], "GREYCAT_URL": instances["greycat_a"], "GREYCAT_USER": "reader", "GREYCAT_PASSWORD": loading.BRIDGE_PASSWORDS["reader"],
                   "BRIDGE_FEDERATION": "1", "BRIDGE_FEDERATION_INSTANCES": at, "BRIDGE_FEDERATION_QUERY_TEXT_MAX_KIB": TEXT_MAX_KIB, "BRIDGE_FEDERATION_CALLS_PER_MINUTE": "1000"}
    # the bridge chooses its port (PORT=0) and says which: never a port picked then released, which another process may take
    bridge, port = loading.start_bridge([str(BRIDGE)], environment, refusal=True)
    try:
        assert port, "the bridge stopped before listening"
        url = f"http://127.0.0.1:{port}"
        seen = {200: 0, 502: 0}
        for term in TERMS:
            current["term"] = term
            request = urllib.request.Request(f"{url}/greycat/sparql", data=f"SELECT ?v WHERE {{ SERVICE <{at}> {{ ?v ?p ?q }} }}".encode(),
                                             headers={"Content-Type": "application/sparql-query", "Accept": "application/sparql-results+json"})
            try:
                with urllib.request.urlopen(request, timeout=120) as answer:
                    status, read = 200, json.loads(answer.read())
            except urllib.error.HTTPError as refused:
                status, read = refused.code, refused.read().decode()
            kind, value, extra = term
            assert status in (200, 502), f"{kind} {value[:40]!r} {extra}: {status} {str(read)[:200]}"
            if kind == "literal" and extra in (R + "langString", R + "dirLangString"):
                assert status == 502 and "without a language" in read, f"{extra}: {status} {read[:200]}"
            if status == 200:
                back = read["results"]["bindings"][0]["v"]
                assert back["value"] == value, f"{kind} {value[:40]!r} {extra}: {str(back)[:200]}"
                if kind == "lang":
                    assert back["xml:lang"].lower() == extra.lower(), f"{extra}: {back}"
                elif kind == "literal":
                    assert back.get("datatype", X + "string") == (extra or X + "string"), f"{extra}: {back}"
            seen[status] += 1
        assert seen[200] >= 40 and seen[502] >= 2, seen
    finally:
        bridge.kill()
        bridge.wait()
        source.shutdown()


@contextlib.contextmanager
def bridge_running(environment):
    """One more bridge, started with these settings: yields its address, and stops it at the end."""
    # the bridge chooses its port (PORT=0) and says which: never a port picked then released, which another process may take
    bridge, port = loading.start_bridge([str(BRIDGE)], {"PATH": os.environ["PATH"], **environment}, refusal=True)
    try:
        assert port, "the bridge stopped before listening"
        yield f"http://127.0.0.1:{port}"
    finally:
        bridge.kill()
        bridge.wait()


def posted(url, text, headers, timeout=120):
    """Sends a query: returns its status and its text."""
    request = urllib.request.Request(url, data=text.encode(), headers={"Content-Type": "application/sparql-query", "Accept": "text/csv", **headers})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as answer:
            return answer.status, answer.read().decode()
    except urllib.error.HTTPError as refused:
        return refused.code, refused.read().decode()


# over a minute of sending at the ceiling, one query every 1.5 s: the minute is what the test is about
@pytest.mark.timeout(240)
def test_one_client_of_a_cannot_close_b_with_the_default_settings(instances):
    """Two real bridges, A with its default settings (a ceiling of 10 calls over any sliding minute), B with its own
    (30 refusals per minute and per address). A single client of A sends B wrong identities, at the ceiling, for more
    than a minute: B never receives more than 10 refusals in a minute, and does not close A. Another client of A reads
    B meanwhile. Beyond 30 refusals, B would close A to all its clients."""
    mallory, victim = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    at = f"{instances['b']}/greycat/sparql"
    environment = {"GREYCAT_URL": instances["greycat_a"], "GREYCAT_USER": "reader", "GREYCAT_PASSWORD": loading.BRIDGE_PASSWORDS["reader"],
                   "BRIDGE_FEDERATION": "1", "BRIDGE_FEDERATION_INSTANCES": at, "SPARQL_ACCOUNTS": f"mallory:read:{mallory};victim:read:{victim}"}
    text = f"SELECT ?p {{ SERVICE <{at}> {{ <http://example.org/city2> <http://example.org/population> ?p }} }}"
    with bridge_running(environment) as a:
        started, sent, refused, served = time.time(), [], 0, []
        n = 0
        while time.time() - started < 75:
            status, said = posted(f"{a}/sparql", text, {"Authorization": basic("mallory", mallory), "SPARQL-Service-Authorization": f"{at} {basic('alice2', f'wrong-{n}')}"})
            assert status in (502, 429), f"{status} {said[:200]}"
            # B never throttled A: each sending is refused for its identity, never by B's throttle
            assert "the instance throttles the client" not in said, said[:200]
            if status == 502:
                assert "answered 401" in said, said[:200]
                sent.append(time.time() - started)
            else:
                refused += 1
            # (the victim has its own ceiling, also of 10: one query for every six of mallory's)
            if n % 6 == 0:
                status, said = posted(f"{a}/sparql", text, {"Authorization": basic("victim", victim), "SPARQL-Service-Authorization": f"{at} {instances['alice2']}"})
                served.append(status)
                assert status == 200, f"victim: {status} {said[:200]}"
            n += 1
            time.sleep(1.5)
        # never more than 10 sendings in a minute, and the ceiling still serves: new sendings after the first minute
        assert all(sum(1 for at_ in sent if start <= at_ < start + 60) <= 10 for start in sent), sent
        assert 10 < len(sent) <= 20 and refused > 0, (sent, refused)
        assert len(served) >= 7, served
    # B still reads the queries from this address
    status, rows = asked(f"{instances['b']}/sparql", "SELECT ?p { <http://example.org/city2> <http://example.org/population> ?p }", instances["alice2"])
    assert status == 200 and len(rows) == 1, f"{status} {rows}"


def test_a_source_cannot_make_greycat_refuse_a_token_bearer(instances):
    """With the real GreyCat: on /greycat/sparql, a source returns as predicate the address of the word search
    (<urn:greycat:words>). GreyCat would start the word search and refuse it to the token that hides a predicate
    (403). Counted against the bearer, this refusal would give 429 for every token from its address after
    BRIDGE_REFUSED_CREDENTIALS_PER_MINUTE. It is a failure of the instance (502), never counted: the token goes through afterwards."""
    current = {"p": "urn:greycat:words", "kind": "uri"}

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            if current["kind"] == "uri":
                p = {"type": "uri", "value": current["p"]}
            else:
                p = {"type": "literal", "value": "x", "datatype": current["p"]}
            body = json.dumps({"head": {"vars": ["x", "p"]}, "results": {"bindings": [{"x": {"type": "uri", "value": "urn:pub"}, "p": p}]}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/sparql-results+json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    source = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=source.serve_forever, daemon=True).start()
    at = f"http://127.0.0.1:{source.server_address[1]}/sparql"
    keys = dict(line.split("=", 1) for line in subprocess.run([str(BRIDGE), "token", "keys"], env={"PATH": os.environ["PATH"]}, capture_output=True, text=True, check=True).stdout.splitlines() if "=" in line)
    issued = subprocess.run([str(BRIDGE), "token", "issue", "--user", "alice", "--right", "read", "--days", "1", "--hide-predicate", "http://example.org/salary"],
                            env={"PATH": os.environ["PATH"], "BRIDGE_BISCUIT_PRIVATE_KEY": keys["BRIDGE_BISCUIT_PRIVATE_KEY"]}, capture_output=True, text=True, check=True)
    hiding = Hidden("Bearer " + issued.stdout.strip())
    environment = {"GREYCAT_URL": instances["greycat_a"], "GREYCAT_USER": "reader", "GREYCAT_PASSWORD": loading.BRIDGE_PASSWORDS["reader"],
                   "BRIDGE_FEDERATION": "1", "BRIDGE_FEDERATION_INSTANCES": at, "BRIDGE_FEDERATION_CALLS_PER_MINUTE": "1000",
                   "BRIDGE_BISCUIT_PUBLIC_KEY": keys["BRIDGE_BISCUIT_PUBLIC_KEY"], "BRIDGE_INSTANCE_NAME": "words-test", "BRIDGE_TOKENS_GREYCAT_NATIVE": "1",
                   "SPARQL_USER": "alice", "SPARQL_PASSWORD": secrets.token_urlsafe(24), "BRIDGE_REFUSED_CREDENTIALS_PER_MINUTE": "3"}
    text = f"SELECT * WHERE {{ SERVICE <{at}> {{ ?x ?p ?y }} ?s ?p ?o }}"
    try:
        with bridge_running(environment) as bridge:
            # an honest source is answered
            current.update(p="urn:p", kind="uri")
            status, said = posted(f"{bridge}/greycat/sparql", text, {"Authorization": hiding})
            assert status == 200, f"{status} {said[:200]}"
            for p, kind in (("urn:greycat:words", "uri"), ("urn:greycat:contains", "uri"), ("URN:GREYCAT:words", "uri"), ("urn:greycat:words", "type")):
                current.update(p=p, kind=kind)
                for _ in range(4):
                    status, said = posted(f"{bridge}/greycat/sparql", text, {"Authorization": hiding})
                    assert status == 502 and "urn:greycat:" in said, f"{p} {kind}: {status} {said[:200]}"
            # sixteen refusals from the source, none counted: the token still reads, both ways
            current.update(p="urn:p", kind="uri")
            for way in ("/greycat/sparql", "/sparql"):
                status, said = posted(f"{bridge}{way}", "SELECT * { ?s ?p ?o } LIMIT 1", {"Authorization": hiding})
                assert status == 200, f"{way}: {status} {said[:200]}"
            status, said = posted(f"{bridge}/greycat/sparql", text, {"Authorization": hiding})
            assert status == 200, f"{status} {said[:200]}"
    finally:
        source.shutdown()
