"""The word index outside the write, on a real GreyCat: the word queue survives a restart.

A write records each text literal in the word queue of its graph; the background indexing then lists them, in turns.
The queue is kept in the storage: a GreyCat stopped and started again on the same storage finds it again, the search
still finds the literals that wait in it, and the background indexing resumes.

The turn budget is set to 0 (`TRIPLESTORE_WORD_INDEX_TURN_MILLISECONDS`): one literal per second, so that the queue is not empty when
the server stops, whatever the load of the machine. No duration threshold.
Conditions: those of test_integration_loading.py (GreyCat in ../server/bin).
"""
import json
import time

import pytest

from test_integration_loading import (BRIDGE_PASSWORDS, STARTED, TEST_SERVER_WORKERS, Fast, end_server, launch, launch_owned,
                                      own_home, server_environment, SERVER, volume)

GRAPH = "<urn:background-words>"
LITERALS = 300
WORDS = 1000
PASSWORD = "local-test-password-of-more-than-32-chars"


def word(n):
    """Word number `n`: five letters, each word distinct."""
    return "".join("abcdefghijklmnopqrstuvwxyz"[(n // 26 ** k) % 26] for k in range(5))


def line(i):
    return f'<urn:s{i}> <urn:p> "{" ".join(word(i * WORDS + j) for j in range(WORDS))}" .'


def waiting(client):
    stats = client.call("load_api::stats", [GRAPH])
    return stats["words_waiting"]


def holders(client, w):
    """How many subjects the word search returns for `w`, through GreyCat's engine."""
    answer = client.call("sparql_api::query", [f'SELECT (COUNT(*) AS ?n) {{ GRAPH {GRAPH} {{ ?s <urn:greycat:words> "{w}" }} }}', False, None, None])
    return int(json.loads(answer)["results"]["bindings"][0]["n"]["value"])


def test_the_word_queue_survives_a_restart(tmp_path_factory):
    if not (SERVER / "bin" / "greycat").exists():
        pytest.fail("GreyCat is not installed in ../server/bin: a test that does not run is a failure, not a skip")
    store = tmp_path_factory.mktemp("storage")
    home = own_home(store)
    env = {**server_environment(), "GC_STORE_DIR": str(volume(store)), "GC_CACHE": "1GB", "GC_STORE_SIZE": "2GB",
           "GC_AUTOMATE_PASSWORD": PASSWORD, "GC_READER_PASSWORD": BRIDGE_PASSWORDS["reader"],
           "GC_WRITER_PASSWORD": BRIDGE_PASSWORDS["writer"], "GC_START_TIMEOUT_SECONDS": "60", **TEST_SERVER_WORKERS,
           "TRIPLESTORE_WORD_INDEX_TURN_MILLISECONDS": "0"}

    def start(port):
        server = launch(["bash", str(home / "scripts" / "run.sh")], {**env, "GC_PORT": str(port)}, home, store / "server.log",
                        f"server of the word queue test, storage {store}")
        STARTED.append((server.pid, str(store)))
        return server

    def connected(port):
        deadline = time.time() + 90
        while True:
            try:
                return Fast(f"http://127.0.0.1:{port}", password=PASSWORD)
            except OSError:
                if time.time() > deadline:
                    raise
                time.sleep(0.5)

    server, port = launch_owned(start, lambda stopped: end_server(stopped, home))
    try:
        client = connected(port)
        written = client.call("load_api::ingest", [GRAPH, [line(i) for i in range(LITERALS)]])
        assert written["added"] == LITERALS and written["errors"] == 0, written
        before = waiting(client)
        # one literal per turn of one second: most still wait
        assert before > LITERALS // 2, f"{before} literals queued just after writing {LITERALS}"
    finally:
        end_server(server, home)
    server, port = launch_owned(start, lambda stopped: end_server(stopped, home), port=port)
    try:
        client = connected(port)
        after = waiting(client)
        print(f"word queue: {before} literals before the stop, {after} at the restart")
        assert 0 < after <= before
        # the last literal waits in the queue, and the search finds it there; the first one is found, listed or not
        assert holders(client, word((LITERALS - 1) * WORDS + WORDS - 1)) == 1
        assert holders(client, word(WORDS - 1)) == 1
        # the background indexing goes on from where it was
        deadline = time.time() + 60
        while waiting(client) >= after and time.time() < deadline:
            time.sleep(1)
        assert waiting(client) < after, "the background indexing does not resume after the restart"
    finally:
        end_server(server, home)
