"""The native safety net: GreyCat's timeout (GREYCAT_REQUEST_TTL) cuts a computation the engine does not stop.

The SPARQL engine has its own timeout (`TRIPLESTORE_QUERY_TIMEOUT_SECONDS`): a clean stop, with a clear message, wherever
it reads its clock. The hard guarantee comes from GreyCat: its timeout cuts a running call wherever it is, and
rolls back its transaction. This test proves it on a real server:

- the engine timeout is put out of reach (600 s), the native timeout at 2 s;
- a long computation is cut at the native timeout, not at the engine timeout;
- a long write that is cut leaves nothing in the graph;
- the server answers afterwards.

Conditions: GreyCat installed in ../server/bin. The server listens on a free port, never 8080.
"""
import time
import urllib.error
from pathlib import Path

import pytest

import common

SERVER = Path(__file__).resolve().parent.parent / "server"
NATIVE_S = 2
ENGINE_S = 600


@pytest.fixture(scope="module")
def short_lived(tmp_path_factory):
    # The shared setup of the integration tests, with this module's two timeouts. It checks that the whole process
    # group of the server is gone before it removes the `gcdata` link: otherwise the server could stay alive as an
    # orphan.
    from test_integration_loading import running_greycat
    yield from running_greycat(tmp_path_factory, client_class=common.GreyCat,
                               extra={"GREYCAT_REQUEST_TTL": f"{NATIVE_S}s", "TRIPLESTORE_QUERY_TIMEOUT_SECONDS": str(ENGINE_S)})


def timed(client, fn, args):
    """(duration in seconds, answer or None, error or None) of a call."""
    started = time.time()
    try:
        return time.time() - started, client.call(fn, args, timeout=120), None
    except urllib.error.HTTPError as error:
        return time.time() - started, None, f"HTTP {error.code} {error.read().decode(errors='replace')[:200]}"
    except Exception as error:  # the server may cut the connection
        return time.time() - started, None, f"{type(error).__name__} {error}"


def alive(client):
    spent, answer, error = timed(client, "sparql_api::query", ["ASK {}", False, None, None])
    assert error is None and "true" in str(answer), f"the server no longer answers: {error}"
    assert spent < NATIVE_S


def back(client, within=3.0):
    """The server answers again, in less than NATIVE_S, within `within` seconds of a cut: the cut worker is given
    back. Fails at the deadline with the last answer."""
    deadline = time.time() + within
    while True:
        spent, answer, error = timed(client, "sparql_api::query", ["ASK {}", False, None, None])
        if error is None and "true" in str(answer) and spent < NATIVE_S:
            return
        if time.time() > deadline:
            pytest.fail(f"the server does not answer again {within:.0f} s after the cut: {error or answer} in {spent:.1f} s")
        time.sleep(0.1)


def doubled(name, seed, times):
    """Chained BINDs: `?{name}{times}` is `seed` repeated 2^times times."""
    return f'BIND("{seed}" AS ?{name}0) ' + " ".join(f"BIND(CONCAT(?{name}{i}, ?{name}{i}) AS ?{name}{i + 1})" for i in range(times))


def test_a_long_computation_is_cut_at_the_native_timeout(short_lived):
    alive(short_lived)
    # a hundred pattern searches over a 512 KiB text: more than a minute of computation, far from the engine timeout (600 s)
    rows = " ".join(str(i) for i in range(100))
    query = f'SELECT (COUNT(*) AS ?n) {{ {doubled("t", "a", 19)} VALUES ?i {{ {rows} }} FILTER(REGEX(CONCAT(?t19, STR(?i)), "(a|b)*c")) }}'
    spent, answer, error = timed(short_lived, "sparql_api::query", [query, False, None, None])
    assert answer is None and error is not None, f"the computation answered in {spent:.1f} s: {str(answer)[:120]}"
    # cut at the native timeout (2 s), give or take a few seconds: not after a minute, nor at the engine timeout
    assert spent < NATIVE_S + 6, f"cut after {spent:.1f} s, the native timeout is {NATIVE_S} s"
    # the engine's own timeout message (a GreyCat string)
    assert "deadline exceeded" not in error, "the engine timeout answered, not GreyCat's"
    # GreyCat's error form, which the bridge reads as GreyCat's own refusal of a write (`greycat_said`): a JSON
    # object with its message and its call stack
    assert error.startswith("HTTP 503 ") and '"stack":[' in error, error
    alive(short_lived)


def test_a_long_write_that_is_cut_leaves_nothing(short_lived):
    alive(short_lived)
    # 150 triples with a 512 KiB object: the graph hashes and splits every value, more than ten seconds of writing
    subjects = " ".join(f"<native:s{i}>" for i in range(150))
    update = f'INSERT {{ GRAPH <urn:native> {{ ?s <native:p> ?b16 }} }} WHERE {{ {doubled("b", "abcdefg ", 16)} VALUES ?s {{ {subjects} }} }}'
    spent, answer, error = timed(short_lived, "sparql_api::update", [update, False, "native", None, None])
    assert answer is None and error is not None, f"the write answered in {spent:.1f} s"
    assert spent < NATIVE_S + 6, f"cut after {spent:.1f} s, the native timeout is {NATIVE_S} s"
    # a write cut by GreyCat's timeout answers its error form too: the bridge counts it as nothing written
    assert error.startswith("HTTP 503 ") and '"stack":[' in error, error
    back(short_lived)
    # nothing is kept: the graph does not exist, or it is empty. Read twice, a few seconds apart.
    for wait in (0.0, 4.0):
        time.sleep(wait)
        spent, answer, error = timed(short_lived, "sparql_api::query", ["SELECT (COUNT(*) AS ?n) { GRAPH <urn:native> { ?s ?p ?o } }", False, None, None])
        assert error is None, error
        assert '"value":"0"' in str(answer).replace(" ", ""), f"the cut write left triples behind: {str(answer)[:200]}"
    # a short write still goes through
    spent, answer, error = timed(short_lived, "sparql_api::update", ["INSERT DATA { GRAPH <urn:native> { <native:a> <native:p> 1 } }", False, "native2", None, None])
    assert error is None, error
    spent, answer, error = timed(short_lived, "sparql_api::query", ["SELECT (COUNT(*) AS ?n) { GRAPH <urn:native> { ?s ?p ?o } }", False, None, None])
    assert '"value":"1"' in str(answer).replace(" ", "")
