"""Tokens through the GreyCat-native architecture, end to end: a real GreyCat, the real compiled bridge, real Biscuit
tokens.

If the token judged the query as read by the bridge while GreyCat ran another one, read by its own parser, a comment
ended by a carriage return could hide from the token a DROP that empties a forbidden graph. GreyCat therefore describes
to the bridge the query it is about to run (`sparql_api::described`), and the bridge sends it the query exactly as the
client wrote it: a single parser reads what is judged and what is run.

Requirements: GreyCat in ../server/bin (on a free port), and the bridge built in release mode
(`cargo build --release` in ../bridge); otherwise these tests are skipped.

The bridge's token command line (`token`, `issue`, `attenuate` and their options), the token rights (`read`,
`write`), the facts of the token rules (`update`, `target_graph`, `form`, `function`) and the limits (`triples`,
`duration_seconds`) belong to the bridge and keep the names it gives them.
"""
import json
import os
import shutil
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

import pytest

import bridge_binary
from test_integration_loading import SERVER, Fast, running_greycat, start_bridge, stop_bridge

READER_PASSWORD = "reader-local-more-than-thirty-two-chars"
WRITER_PASSWORD = "writer-local-more-than-thirty-two-chars"


@pytest.fixture(scope="module")
def greycat(tmp_path_factory):
    """The module's GreyCat, with the bridge's write account (`writer`) and its reader."""
    yield from running_greycat(tmp_path_factory, extra={"GC_WRITER_PASSWORD": WRITER_PASSWORD, "GC_READER_PASSWORD": READER_PASSWORD})

BRIDGE = Path(__file__).resolve().parent.parent / "bridge" / "target" / "release" / "oxigraph-bridge"
ALICE, VICTIM = "urn:g:alice", "urn:g:victim"


def command(arguments, **environment):
    """The bridge's token command. The private key only travels through this command's environment."""
    done = subprocess.run([str(BRIDGE), "token", *arguments], env={"PATH": os.environ["PATH"], **environment}, capture_output=True, text=True, check=True)
    return done.stdout


@pytest.fixture(scope="module")
def bridge(greycat, tmp_path_factory):
    bridge_binary.ready(BRIDGE)
    keys = dict(line.split("=", 1) for line in command(["keys"]).splitlines() if "=" in line)
    private, public = keys["BRIDGE_BISCUIT_PRIVATE_KEY"], keys["BRIDGE_BISCUIT_PUBLIC_KEY"]

    def token(right, *rules, issue=(), narrow=()):
        """A token. `issue`: further options for issuing it (`--write-graph`, `--read-graph`...); `narrow`: further options for
        attenuating it (`--limit`, `--close-graph`, `--hide-predicate`...)."""
        issued = command(["issue", "--user", "alice", "--right", right, "--days", "1", *issue], BRIDGE_BISCUIT_PRIVATE_KEY=private).strip()
        if not rules and not narrow:
            return issued
        narrowed = ["attenuate", *narrow]
        for rule in rules:
            narrowed += ["--rule", rule]
        return command(narrowed, BRIDGE_BISCUIT_PUBLIC_KEY=public, BRIDGE_BISCUIT_TOKEN=issued).strip()

    environment = {
        "PATH": os.environ["PATH"], "GREYCAT_URL": greycat.url,
        "GREYCAT_USER": "reader", "GREYCAT_PASSWORD": READER_PASSWORD, "GREYCAT_WRITE_USER": "writer", "GREYCAT_WRITE_PASSWORD": WRITER_PASSWORD,
        "SPARQL_USER": "test", "SPARQL_PASSWORD": "test-password-longer-than-32-characters", "BRIDGE_BISCUIT_PUBLIC_KEY": public, "BRIDGE_INSTANCE_NAME": "test", "BRIDGE_PUBLIC_URL": "http://bridge.test/sparql", "BRIDGE_TOKENS_GREYCAT_NATIVE": "1",
        # every test here sends tokens the bridge refuses (403), all from 127.0.0.1, to one bridge: together they exceed
        # the default 30 refusals per minute and per address, and a later test would receive 429 instead of its 403.
        # That limit is not the subject of this module: only the per-client rate counts.
        "BRIDGE_REFUSED_CREDENTIALS_PER_MINUTE": "0",
    }
    # the bridge picks its own port (PORT=0) and reports it: never a port drawn then released, which another process could take
    # its log is kept: an unexpected failure (a 502) can be read alongside what the bridge said about it
    log = tmp_path_factory.mktemp("bridge") / "bridge.log"
    with log.open("ab") as written:
        server, port = start_bridge([str(BRIDGE)], environment, journal=written)
        try:
            assert port, f"the bridge stopped before listening (log: {log})"
            yield {"url": f"http://127.0.0.1:{port}", "token": token, "log": log}
        finally:
            stop_bridge(server)


def test_the_bridge_accounts_log_in_as_soon_as_the_test_greycat_is_handed_over(tmp_path_factory):
    """run.sh sets the account passwords one after the other (automate, reader, writer) while GreyCat is already
    serving. A test GreyCat handed over as soon as `automate` can log in would let a bridge started straight away have
    `writer` refused (400, "login rejected"), and its first write would return 502. Here, each password setting takes
    three seconds longer: as soon as the test GreyCat is handed over, the bridge accounts log in."""
    slow = tmp_path_factory.mktemp("slow-curl")
    # the curl in run.sh that sets a password (the only one that sends a body) waits three seconds
    (slow / "curl").write_text(f'#!/bin/bash\ncase " $* " in *" --data-binary "*) sleep 3 ;; esac\nexec {shutil.which("curl")} "$@"\n')
    (slow / "curl").chmod(0o755)
    passwords = {"reader": READER_PASSWORD, "writer": WRITER_PASSWORD}
    started = running_greycat(tmp_path_factory, extra={"GC_WRITER_PASSWORD": WRITER_PASSWORD, "GC_READER_PASSWORD": passwords["reader"],
                                                       "PATH": f"{slow}:{os.environ['PATH']}"})
    client = next(started)
    try:
        for user, password in passwords.items():
            Fast(client.url, user=user, password=password)
    finally:
        started.close()


def sent(bridge, token, body, kind="application/sparql-update", path="/greycat/sparql"):
    request = urllib.request.Request(bridge["url"] + path, data=body.encode(), headers={"Content-Type": kind, "Authorization": f"Bearer {token}", "Accept": "application/sparql-results+json"})
    try:
        with urllib.request.urlopen(request, timeout=30) as answer:
            return answer.status, answer.read().decode()
    except urllib.error.HTTPError as refused:
        return refused.code, refused.read().decode()


def count(greycat, graph):
    text = greycat.call("sparql_api::query", [f"SELECT (COUNT(*) AS ?n) {{ GRAPH <{graph}> {{ ?s ?p ?o }} }}", False, None, None])
    return int(json.loads(text)["results"]["bindings"][0]["n"]["value"])


def test_a_token_bound_to_its_graph_cannot_drop_another_one_however_the_query_is_written(greycat, bridge):
    for graph in (ALICE, VICTIM):
        greycat.call("sparql_api::update", [f"DROP SILENT GRAPH <{graph}>", False, "j0", None, None])
    greycat.call("sparql_api::update", [f"INSERT DATA {{ GRAPH <{VICTIM}> {{ <urn:s> <urn:p> 'precious' }} }}", False, "j1", None, None])
    writer = bridge["token"]("write", 'reject if update("drop")', 'reject if update("clear")', f'reject if target_graph($g), $g != "{ALICE}"')
    # what the token allows passes
    assert sent(bridge, writer, f"INSERT DATA {{ GRAPH <{ALICE}> {{ <urn:a> <urn:b> 'c' }} }}")[0] == 200
    assert count(greycat, ALICE) == 1
    # what it forbids, written plainly, is refused
    assert sent(bridge, writer, f"DROP GRAPH <{VICTIM}>")[0] == 403
    assert sent(bridge, writer, f"INSERT DATA {{ GRAPH <{VICTIM}> {{ <urn:x> <urn:y> 'z' }} }}")[0] == 403
    # the attack: a comment ended by a carriage return, which two parsers could read differently.
    # GreyCat also ends the comment at the carriage return: for everyone, the DROP sits inside a long string, and the
    # update is just two INSERTs into the allowed graph
    attack = (f"INSERT DATA {{ GRAPH <{ALICE}> {{ <urn:a> <urn:b> 'd' }} }} #\r"
              f"; INSERT DATA {{ GRAPH <{ALICE}> {{ <urn:a> <urn:b> '''\n"
              f"; DROP GRAPH <{VICTIM}> #''' }} }}")
    status, text = sent(bridge, writer, attack)
    assert status == 200, text
    assert count(greycat, VICTIM) == 1, "the forbidden graph was touched"
    assert count(greycat, ALICE) == 3
    # variants of the same family: other line endings and other ways of hiding an operation
    for hidden in (f"INSERT DATA {{ GRAPH <{ALICE}> {{ <urn:a> <urn:b> 'e' }} }} # ; DROP GRAPH <{VICTIM}>",
                   f"INSERT DATA {{ GRAPH <{ALICE}> {{ <urn:a> <urn:b> 'e' }} }} #\x0c; DROP GRAPH <{VICTIM}>",
                   f"INSERT DATA {{ GRAPH <{ALICE}> {{ <urn:a> <urn:b> \"\"\"e\r\"\"\" }} }} ; DROP GRAPH <{VICTIM}>",
                   f"PREFIX g: <urn:g:> INSERT DATA {{ GRAPH g:alice {{ <urn:a> <urn:b> 'e' }} }} ; DROP GRAPH g:victim"):
        status, text = sent(bridge, writer, hidden)
        # whatever the text means, the forbidden graph is never touched
        assert count(greycat, VICTIM) == 1, (hidden, status, text)
    for graph in (ALICE, VICTIM):
        greycat.call("sparql_api::update", [f"DROP SILENT GRAPH <{graph}>", False, "j9", None, None])


def test_an_ask_only_token_never_gets_the_rows_of_a_select(greycat, bridge):
    greycat.call("sparql_api::update", [f"INSERT DATA {{ GRAPH <{ALICE}> {{ <urn:s> <urn:p> 'readable' }} }}", False, "j2", None, None])
    reader = bridge["token"]("read", 'check if form("ask")')
    status, text = sent(bridge, reader, f"ASK {{ GRAPH <{ALICE}> {{ ?s ?p ?o }} }}", "application/sparql-query")
    assert status == 200 and json.loads(text)["boolean"] is True
    assert sent(bridge, reader, f"SELECT ?o {{ GRAPH <{ALICE}> {{ ?s ?p ?o }} }}", "application/sparql-query")[0] == 403
    attack = "# \r ASK { FILTER('''\n SELECT ?s ?o { GRAPH ?g { ?s ?p ?o } } #''') }"
    status, text = sent(bridge, reader, attack, "application/sparql-query")
    assert status != 200 or "bindings" not in text, text
    greycat.call("sparql_api::update", [f"DROP SILENT GRAPH <{ALICE}>", False, "j3", None, None])


def test_a_token_reads_in_every_format_through_both_architectures(greycat, bridge):
    greycat.call("sparql_api::update", [f"INSERT DATA {{ GRAPH <{ALICE}> {{ <urn:s> <urn:p> 'a,b' }} }}", False, "j4", None, None])
    reader = bridge["token"]("read")
    query = f"SELECT ?o {{ GRAPH <{ALICE}> {{ ?s ?p ?o }} }}"
    for path in ("/greycat/sparql", "/sparql"):
        status, text = sent(bridge, reader, query, "application/sparql-query", path)
        assert status == 200 and json.loads(text)["results"]["bindings"][0]["o"]["value"] == "a,b", (path, text)
    # a reader does not write, through either architecture
    for path in ("/greycat/sparql", "/sparql"):
        assert sent(bridge, reader, f"DROP GRAPH <{ALICE}>", path=path)[0] == 403
    assert count(greycat, ALICE) == 1
    greycat.call("sparql_api::update", [f"DROP SILENT GRAPH <{ALICE}>", False, "j5", None, None])


def rows(greycat, graph):
    text = greycat.call("sparql_api::query", [f"SELECT ?s ?p ?o {{ GRAPH <{graph}> {{ ?s ?p ?o }} }}", False, None, None])
    return sorted((b["s"]["value"], b["p"]["value"], b["o"]["value"]) for b in json.loads(text)["results"]["bindings"])


def test_an_update_through_the_greycat_engine_follows_the_rights_and_limits_of_the_token(greycat, bridge):
    """Through the GreyCat-native architecture, an update receives the rights and limits of the token."""
    for graph in (ALICE, VICTIM):
        greycat.call("sparql_api::update", [f"DROP SILENT GRAPH <{graph}>", False, "k0", None, None])
    five = " . ".join(f"<urn:v{i}> <http://example.org/label> 'secret {i}'" for i in range(5))
    greycat.call("sparql_api::update", [f"INSERT DATA {{ GRAPH <{VICTIM}> {{ {five} }} }}", False, "k1", None, None])
    before = rows(greycat, VICTIM)
    assert len(before) == 5
    # attack 1: a word search through a computed predicate, under a token that forbids it. GreyCat refuses it.
    # Through the embedded Oxigraph architecture the search does not happen either: refused, or without result, it
    # writes nothing.
    no_words = bridge["token"]("write", 'reject if function("words")')
    by_words = f'INSERT {{ GRAPH <{ALICE}> {{ ?s <http://example.org/a> "computed" }} }} WHERE {{ BIND(IRI(CONCAT("urn:greycat:","words")) AS ?p) GRAPH <{VICTIM}> {{ ?s ?p "secret" }} }}'
    status, text = sent(bridge, no_words, by_words)
    assert status == 403, (status, text)
    assert count(greycat, ALICE) == 0
    status, text = sent(bridge, no_words, by_words, path="/sparql")
    assert status in (200, 403), (status, text)
    assert count(greycat, ALICE) == 0
    # attack 2: five triples copied under a one-triple limit
    one_row = bridge["token"]("write", narrow=("--limit", "triples=1"))
    copy = f"INSERT {{ GRAPH <{ALICE}> {{ ?s ?p ?o }} }} WHERE {{ GRAPH ?g {{ ?s ?p ?o }} }}"
    for path in ("/greycat/sparql", "/sparql"):
        status, text = sent(bridge, one_row, copy, path=path)
        assert status != 200, (path, text)
        assert count(greycat, ALICE) == 0, path
    # a token that only writes into its own graph: outside it, refused by GreyCat, for every form of write
    own = bridge["token"]("write", issue=("--write-graph", ALICE, "--read-graph", VICTIM))
    for refused in (f"INSERT DATA {{ GRAPH <{VICTIM}> {{ <urn:x> <urn:y> 'z' }} }}",
                    f"DELETE WHERE {{ GRAPH <{VICTIM}> {{ ?s ?p ?o }} }}",
                    f"DROP GRAPH <{VICTIM}>", f"CLEAR GRAPH <{VICTIM}>", f"MOVE <{VICTIM}> TO <{ALICE}>",
                    f"INSERT {{ GRAPH ?g {{ <urn:x> <urn:y> 'z' }} }} WHERE {{ VALUES ?g {{ <{VICTIM}> }} }}",
                    # refused as a whole: the first operation, which is allowed, writes nothing either
                    f"INSERT DATA {{ GRAPH <{ALICE}> {{ <urn:a> <urn:b> 'c' }} }} ; INSERT DATA {{ GRAPH <{VICTIM}> {{ <urn:x> <urn:y> 'z' }} }}"):
        status, text = sent(bridge, own, refused)
        assert status == 403, (refused, status, text)
        assert rows(greycat, VICTIM) == before, refused
        assert count(greycat, ALICE) == 0, refused
    # what it allows passes: writing into its own graph what it reads elsewhere
    assert sent(bridge, own, f"INSERT {{ GRAPH <{ALICE}> {{ ?s ?p ?o }} }} WHERE {{ GRAPH <{VICTIM}> {{ ?s ?p ?o }} }}")[0] == 200
    assert count(greycat, ALICE) == 5
    # a closed graph cannot be read in a WHERE: nothing is copied; a hidden predicate cannot be written
    closed = bridge["token"]("write", narrow=("--close-graph", VICTIM))
    greycat.call("sparql_api::update", [f"DROP SILENT GRAPH <{ALICE}>", False, "k2", None, None])
    assert sent(bridge, closed, f"INSERT {{ GRAPH <{ALICE}> {{ ?s ?p ?o }} }} WHERE {{ GRAPH <{VICTIM}> {{ ?s ?p ?o }} }}")[0] == 200
    assert count(greycat, ALICE) == 0
    hidden = bridge["token"]("write", narrow=("--hide-predicate", "http://example.org/label"))
    written = f"INSERT DATA {{ GRAPH <{ALICE}> {{ <urn:a> <http://example.org/label> 'c' }} }}"
    assert sent(bridge, hidden, written)[0] == 403
    assert sent(bridge, hidden, f"INSERT {{ GRAPH <{ALICE}> {{ ?s <urn:seen> ?o }} }} WHERE {{ GRAPH <{VICTIM}> {{ ?s ?p ?o }} }}")[0] == 200
    assert count(greycat, ALICE) == 0
    assert rows(greycat, VICTIM) == before
    for graph in (ALICE, VICTIM):
        greycat.call("sparql_api::update", [f"DROP SILENT GRAPH <{graph}>", False, "k9", None, None])


def uploaded(bridge, token, method, document, graph=None, kind="application/n-triples"):
    """An upload to `/greycat/store`: into `graph`, or, without one, into the graphs the document names."""
    target = f"?graph={graph}" if graph else ""
    request = urllib.request.Request(f"{bridge['url']}/greycat/store{target}", data=document.encode(), method=method,
                                     headers={"Content-Type": kind, "Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(request, timeout=30) as answer:
            return answer.status, answer.read().decode()
    except urllib.error.HTTPError as refused:
        return refused.code, refused.read().decode()


def test_an_upload_through_the_greycat_store_follows_the_graph_and_predicate_rights_of_the_token(greycat, bridge):
    """An upload to `/greycat/store` with a token limited to one graph, or with a hidden predicate, is checked change by
    change: outside its rights, 403, and nothing of the document is written."""
    for graph in (ALICE, VICTIM):
        greycat.call("sparql_api::update", [f"DROP SILENT GRAPH <{graph}>", False, "u0", None, None])
    greycat.call("sparql_api::update", [f"INSERT DATA {{ GRAPH <{VICTIM}> {{ <urn:v> <http://example.org/label> 'precious' }} }}", False, "u1", None, None])
    before = rows(greycat, VICTIM)
    own = bridge["token"]("write", issue=("--write-graph", ALICE, "--read-graph", VICTIM))
    document = "<urn:x> <urn:y> \"z\" .\n"
    # outside its writable graph: adding, replacing, deleting are refused, the graph keeps what it held
    for method in ("POST", "PUT", "DELETE"):
        status, text = uploaded(bridge, own, method, "" if method == "DELETE" else document, VICTIM)
        assert status == 403, (method, status, text)
        assert rows(greycat, VICTIM) == before, method
    # a dataset that names both graphs is refused whole: the allowed part is not written either
    quads = f"<urn:a> <urn:b> \"c\" <{ALICE}> .\n<urn:x> <urn:y> \"z\" <{VICTIM}> .\n"
    status, text = uploaded(bridge, own, "POST", quads, kind="application/n-quads")
    assert status == 403, (status, text)
    assert count(greycat, ALICE) == 0
    assert rows(greycat, VICTIM) == before
    # into its own graph, the upload passes
    assert uploaded(bridge, own, "POST", document, ALICE)[0] in (200, 201, 204)
    assert count(greycat, ALICE) == 1
    greycat.call("sparql_api::update", [f"DROP SILENT GRAPH <{ALICE}>", False, "u2", None, None])
    # a hidden predicate is never written, even mixed with allowed triples
    hidden = bridge["token"]("write", narrow=("--hide-predicate", "http://example.org/label"))
    mixed = "<urn:a> <urn:seen> \"c\" .\n<urn:a> <http://example.org/label> \"c\" .\n"
    for method in ("POST", "PUT"):
        status, text = uploaded(bridge, hidden, method, mixed, ALICE)
        assert status == 403, (method, status, text)
        assert count(greycat, ALICE) == 0, method
    assert rows(greycat, VICTIM) == before
    for graph in (ALICE, VICTIM):
        greycat.call("sparql_api::update", [f"DROP SILENT GRAPH <{graph}>", False, "u9", None, None])


def test_a_token_with_a_huge_time_limit_is_served_under_the_bridge_limit(greycat, bridge):
    """A token's `duration_seconds` limit is not sent raw to GreyCat, which would answer "duration overflow". A token can only
    lower a bridge limit: a huge value changes nothing."""
    huge = bridge["token"]("read", narrow=("--limit", "duration_seconds=9223372036854775807", "--limit", "triples=9223372036854775807"))
    status, text = sent(bridge, huge, "ASK {}", kind="application/sparql-query")
    assert status == 200, text
    assert "overflow" not in text


def test_a_write_into_a_graph_held_for_a_load_is_a_503_that_says_so_through_both_architectures(greycat, bridge):
    """The bulk loader holds a graph closed to writes for the duration of a reload. The bridge tells its clients with a
    503 and `Retry-After`, without GreyCat's raw message, through both architectures."""
    graph = "urn:tokens:held"
    greycat.call("sparql_api::update", [f"INSERT DATA {{ GRAPH <{graph}> {{ <urn:s> <urn:p> 'before' }} }}", False, "f0", None, None])
    writer = bridge["token"]("write")
    assert greycat.call("bulk_api::bulk_hold", [f"<{graph}>", 7, 1, 3600, False]) is True
    try:
        for path in ("/greycat/sparql", "/sparql"):
            body = f"INSERT DATA {{ GRAPH <{graph}> {{ <urn:s> <urn:p> 'during' }} }}".encode()
            request = urllib.request.Request(bridge["url"] + path, data=body, headers={"Content-Type": "application/sparql-update", "Authorization": f"Bearer {writer}"})
            with pytest.raises(urllib.error.HTTPError) as refused:
                urllib.request.urlopen(request, timeout=30)
            text = refused.value.read().decode()
            assert refused.value.code == 503, (path, text)
            # the bridge's message, and not GreyCat's
            assert "graph held by a bulk load" in text and "is held by a bulk load" not in text and "closed to writes" not in text, (path, text)
            assert refused.value.headers["Retry-After"] == "60", path
        assert count(greycat, graph) == 1
    finally:
        greycat.call("bulk_api::bulk_open", [f"<{graph}>"])
    # once the graph is reopened, the write passes
    assert sent(bridge, writer, f"INSERT DATA {{ GRAPH <{graph}> {{ <urn:s> <urn:p> 'after' }} }}")[0] == 200
    assert count(greycat, graph) == 2
    greycat.call("sparql_api::update", [f"DROP SILENT GRAPH <{graph}>", False, "f9", None, None])


def test_the_update_kinds_of_a_token_apply_to_the_graph_store_through_both_architectures(greycat, bridge):
    """A token's update-kind rules also apply to the Graph Store Protocol. A token with `reject if update("delete")`,
    `update("clear")` and `update("drop")` neither replaces a graph by `PUT` nor deletes it by `DELETE`. The bridge states what
    the request does: `PUT` clears then adds, `DELETE` deletes, `POST` adds."""
    graph = "urn:tokens:kinds"
    keeper = bridge["token"]("write", 'reject if update("delete")', 'reject if update("clear")', 'reject if update("drop")')
    free = bridge["token"]("write")

    def asked(method, path, token, document=""):
        request = urllib.request.Request(f"{bridge['url']}{path}?graph={graph}", data=document.encode(), method=method,
                                         headers={"Content-Type": "application/n-triples", "Authorization": f"Bearer {token}"})
        try:
            with urllib.request.urlopen(request, timeout=30) as answer:
                return answer.status
        except urllib.error.HTTPError as refused:
            return refused.code

    for path in ("/store", "/greycat/store"):
        greycat.call("sparql_api::update", [f"DROP SILENT GRAPH <{graph}>", False, "k0", None, None])
        greycat.call("sparql_api::update", [f"INSERT DATA {{ GRAPH <{graph}> {{ <urn:s> <urn:p> 'a', 'b', 'c' }} }}", False, "k1", None, None])
        # replacing, clearing with an empty document, deleting: refused, the graph keeps its three triples
        assert asked("PUT", path, keeper, "<urn:s> <urn:p> \"other\" .\n") == 403, path
        assert asked("PUT", path, keeper) == 403, path
        assert asked("DELETE", path, keeper) == 403, path
        assert count(greycat, graph) == 3, path
        # adding is still allowed for this token
        assert asked("POST", path, keeper, "<urn:s> <urn:p> \"d\" .\n") == 204, path
        assert count(greycat, graph) == 4, path
        # a write token without these rules replaces then deletes
        assert asked("PUT", path, free, "<urn:s> <urn:p> \"alone\" .\n") == 204, path
        assert count(greycat, graph) == 1, path
        assert asked("DELETE", path, free) == 204, path
        assert count(greycat, graph) == 0, path


def as_root(greycat, fn, *args):
    """Calls a GreyCat function with the root token, as run.sh does to create the accounts. The arguments go on the
    command line: only throwaway values, for a test GreyCat."""
    port = greycat.url.rsplit(":", 1)[1]
    done = subprocess.run([str(SERVER / "bin" / "greycat"), "call", fn, *args], cwd=greycat.home, env={**os.environ, "GREYCAT_PORT": port},
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def test_write_accounts_can_neither_revoke_nor_reinstate_a_token(greycat, bridge):
    """Someone who stole the bridge's write account must not be able to make a revoked token valid again. The bridge
    writes through the `writer` account (read, write, nothing else), and revoking or reinstating a token requires the
    `revoke` permission, held by administration alone. `automate` keeps writing and compaction."""
    identifier = "ab" * 64
    writer = Fast(greycat.url, user="writer", password=WRITER_PASSWORD)
    loader = greycat  # the loaders' `automate` account
    # the bridge account writes and reads; the loader writes, reads and compacts
    assert writer.call("load_api::apply_within", [["add"], ["<urn:g:written>"], ["<urn:s> <urn:p> \"v\" ."], 0, 1 << 20])
    assert "<urn:g:written>" in writer.call("sparql_api::graphs", [])
    loader.call("diagnostic::compact", [])
    # neither revokes nor reinstates a token. Both functions sit under `revoke` itself, not under `api`: GreyCat
    # refuses each of them (403) before the function runs.
    for account in (writer, loader):
        for fn in ("revocation_api::take_back", "revocation_api::give_back"):
            with pytest.raises(urllib.error.HTTPError) as refused:
                account.call(fn, [identifier])
            assert refused.value.code == 403, (account.user, fn)
    # the write account does not compact: without `maintenance`, GreyCat refuses it before the function
    with pytest.raises(urllib.error.HTTPError) as refused:
        writer.call("diagnostic::compact", [])
    assert refused.value.code == 403
    # administration (role `full_admin`) revokes and reinstates; the bridge reads the list. The root token lacks the
    # permissions declared by the project: it creates the account, throwaway test password included.
    as_root(greycat, "runtime::Identity::create", "test-admin", "full_admin")
    as_root(greycat, "runtime::Identity::set_password", "test-admin", "test-admin-local-longer-than-thirty-two-chars")
    admin = Fast(greycat.url, user="test-admin", password="test-admin-local-longer-than-thirty-two-chars")
    assert admin.call("revocation_api::take_back", [identifier]) == 1
    assert identifier in Fast(greycat.url, user="reader", password=READER_PASSWORD).call("revocation_api::taken_back", [])
    assert admin.call("revocation_api::give_back", [identifier]) is True
    assert writer.call("load_api::apply_within", [["drop"], ["<urn:g:written>"], [""], 0, 0])


def test_a_token_hiding_a_predicate_is_refused_on_a_graph_with_a_loose_key_through_both_architectures(greycat, bridge):
    """End to end: a real GreyCat, the real bridge. In a `host_lowercase` graph,
    `<HTTP://EXAMPLE.ORG/salary>` is the resource `<http://example.org/salary>`. A token that hides it reads, writes
    and deletes nothing through this other spelling, through both architectures; when the token closes the graph, the
    graph is no obstacle."""
    graph = "http://example.org/hr-hidden"
    greycat.call("load_api::drop_graph", [f"<{graph}>"])
    greycat.call("load_api::create_graph", [f"<{graph}>", 8, 64, "host_lowercase", None])
    greycat.call("load_api::ingest", [f"<{graph}>", ['<http://example.org/alice> <HTTP://EXAMPLE.ORG/salary> "50000" .', '<http://example.org/alice> <http://example.org/name> "Alice" .']])
    before = greycat.call("sparql_api::match", [f"<{graph}>", None, None, None, 0, 100])["rows"]
    hiding = bridge["token"]("write", narrow=("--hide-predicate", "http://example.org/salary"))
    for path in ("/sparql", "/greycat/sparql"):
        for body, kind in ((f"SELECT ?p ?o WHERE {{ GRAPH <{graph}> {{ ?s ?p ?o }} }}", "application/sparql-query"),
                           (f'INSERT DATA {{ GRAPH <{graph}> {{ <http://example.org/bob> <HTTP://EXAMPLE.ORG/salary> "999999" }} }}', "application/sparql-update"),
                           (f'DELETE DATA {{ GRAPH <{graph}> {{ <http://example.org/alice> <HTTP://EXAMPLE.ORG/salary> "50000" }} }}', "application/sparql-update")):
            status, text = sent(bridge, hiding, body, kind, path)
            # the refusal message of the bridge and GreyCat
            assert status == 403 and "whose key is loose" in text, (path, body, status, text)
            assert "50000" not in text
    assert greycat.call("sparql_api::match", [f"<{graph}>", None, None, None, 0, 100])["rows"] == before
    # with the graph closed in the token: the query passes, and sees nothing of it
    closing = bridge["token"]("write", narrow=("--hide-predicate", "http://example.org/salary", "--close-graph", graph))
    status, text = sent(bridge, closing, f"SELECT ?o WHERE {{ GRAPH ?g {{ ?s ?p ?o }} }}", "application/sparql-query", "/sparql")
    assert status == 200 and "50000" not in text and "Alice" not in text, text
    greycat.call("load_api::drop_graph", [f"<{graph}>"])
