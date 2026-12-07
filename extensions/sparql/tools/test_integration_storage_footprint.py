"""The space that writes take in GreyCat's storage, end to end: a real GreyCat, restarted on its storage, and the real
bridge built for the embedded Oxigraph architecture.

GreyCat 8.4 stores the `node<T>` nodes of one type, created since it started, in blocks of 128, and rewrites a whole
block as soon as one of its nodes changes. The old copy of a block larger than about 4 MB is never given back: neither
at rest nor after a restart. With a node of its own for each long literal, a 7.9 MB upload followed by 10 writes of
600 bytes leaves 83 MB of storage for 8 MB of data, and an upload refused for lack of cache leaves a further 38 MB.
The engine therefore keeps every node under a few kilobytes (see the head of `model/graph.gcl`). These tests count
the bytes of the storage zone files, never a duration.

No test waits for a fixed duration: rest is observed through the size, with a short deadline (`REST_SECONDS`). Each
test has its own timeout (`TEST_TIMEOUT_SECONDS`, pytest-timeout), after which it fails.

Requirements: GreyCat in ../server/bin, and for the embedded Oxigraph architecture the bridge built in release mode
(`cargo build --release` in ../bridge); otherwise that test is skipped.
"""
import http.server
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import pytest

import bridge_binary
import common
import test_integration_loading as loading
from test_integration_recovery import Own

# The timeout of one test: each starts GreyCat twice (start, then restart on the same storage) and uploads
# up to 60 MB, beyond the suite's 30 s per test (pytest-timeout).
TEST_TIMEOUT_SECONDS = 120
pytestmark = pytest.mark.timeout(TEST_TIMEOUT_SECONDS)  # two GreyCat starts per test, and up to 60 MB uploaded
# the deadline for rest: the space of a rewritten block that must come back does so within a second
REST_SECONDS = 10
# an upload of 15 values of 512 KiB: enough to make a block larger than 4 MB with a node per long literal
VALUES, KIB = 15, 512
# the space allowed beyond the uploaded text: the indexes and the program (0.3 MB for a fresh storage)
MARGIN_MB = 6.0
WRITER_PASSWORD = loading.BRIDGE_PASSWORDS["writer"]
# The quota left, passed to each counted write: enough never to refuse it here. The `writer` account
# writes only through counted writes, like the bridge.
QUOTA_BYTES = 1 << 40

# Each test function sits in a class of its own (the two cases of the parametrised one share theirs): pytest-xdist
# (--dist loadscope, scripts/verify.sh) makes each class a unit of its own, which may run on another process. Each test
# starts its own GreyCat, in its own folder and on its own port: nothing is shared between two of them. On GreyCat
# 8.4.666 and a 16-core Linux x86_64 runner, the nine tests would take about 131 s in one unit, and over 200 s on a
# loaded runner: the longest unit of the tools step. test_spread_classes.py checks that no test
# is left in the module itself, where it would run apart from the classes, and that each class holds one test function.


def zone_files_mb(server):
    """The bytes of the storage zone files, in megabytes: the space the data takes."""
    store = server.root / "storage" / "gcdata"
    return sum(f.stat().st_size for f in store.glob("data_*.bin")) / 1048576


def start_server(tmp_path_factory, name, **settings):
    """A test GreyCat of its own, restartable on its storage, and a session of the writing account. Two workers and
    512 MB of cache, as in the readings: an HTTP call runs on a small worker, whose share of the cache (about
    110 MB) holds a 7.9 MB upload, which needs 32 MB. `settings`: extra settings for GreyCat."""
    if not (loading.SERVER / "bin" / "greycat").exists():
        pytest.fail("GreyCat is not installed in ../server/bin: a test that does not run is a failure, not a skip. In ../server: ./scripts/install_greycat.sh (on a Mac: GREYCAT_ARCH=arm64-apple ./scripts/install_greycat.sh)")
    extra = {"GC_READER_PASSWORD": loading.BRIDGE_PASSWORDS["reader"], "GC_WRITER_PASSWORD": WRITER_PASSWORD, "GC_CACHE": "512MB", "GREYCAT_WORKERS": "2", **settings}
    server = Own(tmp_path_factory.mktemp(name), extra)
    return server, start(server)


def start(server):
    """Starts `server` and returns a session of the writing account."""
    server.start()
    loading.bridge_accounts_ready(server.port, server.extra, time.time() + 90, server.root / "server.log")
    return common.GreyCat(f"http://127.0.0.1:{server.port}", user="writer", password=WRITER_PASSWORD)


def upload(gc, graph, values=VALUES, kib=KIB):
    """An upload of `values` long literals of `kib` KiB on one subject, in one transaction: what `/greycat/store` does.
    Returns the size of the uploaded text, in megabytes."""
    lines = [f'<urn:e:big> <urn:e:v{i}> "{i} {"zz " * (kib * 1024 // 3)}" .' for i in range(values)]
    gc.call("load_api::apply_within", [["add"], [graph], ["\n".join(lines)], 0, QUOTA_BYTES], timeout=120)
    return sum(len(line) for line in lines) / 1048576


def short_write(j):
    """A write of one 600-byte literal, in a graph other than the upload's."""
    return f'INSERT DATA {{ GRAPH <urn:e:other> {{ <urn:e:x{j}> <urn:e:p> "{j} {"ab " * 200}" }} }}'


def settles_under(server, limit):
    """The storage size once it is back under `limit` megabytes, or the last one read when the rest deadline passes."""
    deadline = time.time() + REST_SECONDS
    size = zone_files_mb(server)
    while size > limit and time.time() < deadline:
        time.sleep(0.2)
        size = zone_files_mb(server)
    return size


class TestAnUploadThenTenLongLiteralWrites:
    def test_an_upload_then_ten_long_literal_writes_keep_the_storage_to_the_written_text_at_rest_and_after_a_restart(self, tmp_path_factory):
        """Through the GreyCat-native architecture (a direct call to GreyCat, like `/greycat/sparql`). With a node per
        long literal: 83 MB, at rest and after a restart."""
        server, gc = start_server(tmp_path_factory, "footprint_native")
        try:
            text = upload(gc, "urn:e:upload")
            for j in range(10):
                update(gc, short_write(j))
            limit = text + MARGIN_MB
            at_rest = settles_under(server, limit)
            assert at_rest <= limit, f"storage at {at_rest:.1f} MB at rest for {text:.1f} MB uploaded (limit {limit:.1f})"
            server.stop()
            start(server)
            after = zone_files_mb(server)
            assert after <= limit, f"storage at {after:.1f} MB after a restart for {text:.1f} MB uploaded (limit {limit:.1f})"
            print(f"footprint: {text:.1f} MB uploaded, {at_rest:.1f} MB at rest, {after:.1f} MB after a restart")
        finally:
            server.stop()


def zone_files_bytes(server):
    """The bytes of the storage zone files."""
    return sum(f.stat().st_size for f in (server.root / "storage" / "gcdata").glob("data_*.bin"))


class TestTheSizeReadByTheBridge:
    def test_the_size_read_by_the_bridge_is_that_of_the_zone_files_and_follows_an_upload(self, tmp_path_factory):
        """The safety net against a full disk: the bridge reads `diagnostic::storage_bytes` with its read account
        and exposes it (`bridge_greycat_store_bytes`). That reading is the size of the zone files, including the copies
        GreyCat does not give back, and not `GC_STORE_SIZE`: it follows an upload. The files only grow during the test
        (the background rounds write): the reading falls between two readings of the folder, taken before and after it."""
        server, gc = start_server(tmp_path_factory, "storage_reading")
        try:
            reader = common.GreyCat(f"http://127.0.0.1:{server.port}", user="reader", password=loading.BRIDGE_PASSWORDS["reader"])

            def reading():
                before = zone_files_bytes(server)
                read = reader.call("diagnostic::storage_bytes", [], timeout=60)
                after = zone_files_bytes(server)
                assert isinstance(read, int) and before <= read <= after, (before, read, after)
                return read

            fresh = reading()
            text = upload(gc, "urn:e:reading", values=4)
            grown = reading()
            assert grown - fresh >= text * 1048576 * 0.9, f"{fresh} then {grown} bytes for {text:.1f} MB uploaded"
            print(f"reading: {fresh} bytes, then {grown} after {text:.1f} MB uploaded")
        finally:
            server.stop()


class TestTheSameThroughTheEmbeddedOxigraphArchitecture:
    def test_the_same_through_the_embedded_oxigraph_architecture(self, tmp_path_factory):
        """The ten writes through the bridge's `/sparql`, which computes the update and sends it to GreyCat."""
        bridge_binary.ready(bridge_binary.BRIDGE)
        server, gc = start_server(tmp_path_factory, "footprint_embedded")
        bridge = None
        try:
            environment = {
                "PATH": os.environ["PATH"], "GREYCAT_URL": f"http://127.0.0.1:{server.port}",
                "GREYCAT_USER": "reader", "GREYCAT_PASSWORD": loading.BRIDGE_PASSWORDS["reader"], "GREYCAT_WRITE_USER": "writer", "GREYCAT_WRITE_PASSWORD": WRITER_PASSWORD,
                "BRIDGE_PUBLIC_URL": "http://bridge.test/sparql", "BRIDGE_TRUSTED_PROXIES": "1", "BRIDGE_TRUSTED_PROXY_ADDRESSES": "127.0.0.1", "BRIDGE_TEST_LOCAL_TRUSTED_PROXIES": "1",
            }
            bridge, port = loading.start_bridge([str(bridge_binary.BRIDGE)], environment)
            assert port, "the bridge stopped before listening"
            text = upload(gc, "urn:e:upload")
            for j in range(10):
                status, answer = through_the_bridge(port, short_write(j))
                assert status == 204 or status == 200, f"write {j} through the bridge: {status} {answer[:200]}"
            limit = text + MARGIN_MB
            at_rest = settles_under(server, limit)
            assert at_rest <= limit, f"storage at {at_rest:.1f} MB at rest for {text:.1f} MB uploaded (limit {limit:.1f})"
            bridge.kill()
            bridge.wait(timeout=30)
            bridge = None
            server.stop()
            start(server)
            after = zone_files_mb(server)
            assert after <= limit, f"storage at {after:.1f} MB after a restart for {text:.1f} MB uploaded (limit {limit:.1f})"
        finally:
            if bridge is not None:
                bridge.kill()
                bridge.wait(timeout=30)
            server.stop()


def through_the_bridge(port, sparql_update):
    """A SPARQL update sent to the bridge (embedded Oxigraph architecture). Returns (status, text)."""
    request = urllib.request.Request(f"http://127.0.0.1:{port}/sparql", data=sparql_update.encode(), method="POST",
                                     headers={"Content-Type": "application/sparql-update", "X-Forwarded-For": "10.30.0.1"})
    try:
        with urllib.request.urlopen(request, timeout=60) as answer:
            return answer.status, answer.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


class TestAnUploadRefusedForLackOfCache:
    def test_an_upload_refused_for_lack_of_cache_does_not_grow_the_storage(self, tmp_path_factory):
        """Eight 7.9 MB uploads into separate graphs: each takes its text or, refused by GreyCat for lack of cache
        (the bridge answers 503, "not enough cache"), takes nothing. With a node per long literal: refused from the
        sixth onwards, 38 MB more each, the block of long literals growing larger than a worker's cache. Then a 73 MB
        upload, too large for that cache: refused, taking nothing."""
        server, gc = start_server(tmp_path_factory, "footprint_refused")
        try:
            uploaded, refusals = 0.0, 0
            for k in range(8):
                before = zone_files_mb(server)
                try:
                    uploaded += upload(gc, f"urn:e:upload{k}")
                except Exception as e:  # noqa: BLE001: the refusal is expected, its text is checked
                    read = getattr(e, "read", lambda: b"")().decode(errors="replace")
                    assert "ran out of cache" in read, f"upload {k} refused for another reason: {read[:300] or e!r}"
                    refusals += 1
                    after = zone_files_mb(server)
                    assert after <= before + 0.5, f"upload {k} refused for lack of cache: storage from {before:.1f} to {after:.1f} MB"
            # the last upload, too large for a worker's cache, is refused and takes nothing
            before = zone_files_mb(server)
            with pytest.raises(Exception) as refused:
                upload(gc, "urn:e:too_big", values=140)
            read = getattr(refused.value, "read", lambda: b"")().decode(errors="replace")
            assert "ran out of cache" in read, f"the large upload was refused for another reason: {read[:300] or refused.value!r}"
            after = settles_under(server, before + 0.5)
            assert after <= before + 0.5, f"large upload refused for lack of cache: storage from {before:.1f} to {after:.1f} MB"
            limit = uploaded + MARGIN_MB
            assert after <= limit, f"storage at {after:.1f} MB for {uploaded:.1f} MB uploaded and {refusals} refusals (limit {limit:.1f})"
            print(f"refusals: {uploaded:.1f} MB uploaded, {refusals} uploads refused, storage at {after:.1f} MB")
        finally:
            server.stop()


BIG_SUBJECT = ([f'<urn:e:big> <urn:e:v{i % 50}> "{i} {"y" * 200}" .' for i in range(40000)],
               lambda j: f'INSERT DATA {{ GRAPH <urn:e:upload> {{ <urn:e:big> <urn:e:w> "short {j}" }} }}')
# The highest IRI length limit allowed (TRIPLESTORE_IRI_MAX_BYTES), to hold 7 MB of long IRIs in one upload.
HIGHEST_IRI_LIMIT = 16384
LONG_IRIS = ([f'<urn:e:{i}/{"i" * 16000}> <urn:e:p> "v" .' for i in range(480)],
             lambda j: f'INSERT DATA {{ GRAPH <urn:e:upload> {{ <urn:e:0/{"i" * 16000}> <urn:e:w> "short {j}" }} }}')


class TestABigSubjectOrLongIris:
    @pytest.mark.parametrize("shape", ["big_subject", "long_iris"])
    def test_a_big_subject_or_long_iris_do_not_have_their_block_copied_on_every_write(self, tmp_path_factory, shape):
        """The same block copy, through the resources: a subject with 40,000 short values (8 MB), or 480 subjects with 16 KB IRIs
        (7 MB, under the highest IRI length limit), uploaded at once, then 5 short writes on one of them and 5 on
        new subjects of the same graph. With unbounded resource nodes, each write would copy the resource's block, 7 to
        8 MB more each time (from 25 to 108 MB, and from 7 to 77 MB with 120 IRIs of 60 KB)."""
        lines, on_it = {"big_subject": BIG_SUBJECT, "long_iris": LONG_IRIS}[shape]
        server, gc = start_server(tmp_path_factory, f"footprint_{shape}", TRIPLESTORE_IRI_MAX_BYTES=str(HIGHEST_IRI_LIMIT))
        try:
            gc.call("load_api::apply_within", [["add"], ["urn:e:upload"], ["\n".join(lines)], 0, QUOTA_BYTES], timeout=120)
            uploaded = zone_files_mb(server)
            for j in range(5):
                update(gc, on_it(j))
                update(gc, f'INSERT DATA {{ GRAPH <urn:e:upload> {{ <urn:e:new{j}> <urn:e:w> "c" }} }}')
            limit = uploaded + 2.0
            at_rest = settles_under(server, limit)
            assert at_rest <= limit, f"{shape}: storage from {uploaded:.1f} MB after the upload to {at_rest:.1f} MB after 10 short writes"
            server.stop()
            start(server)
            after = zone_files_mb(server)
            assert after <= limit, f"{shape}: storage at {after:.1f} MB after a restart, {uploaded:.1f} MB after the upload"
            print(f"{shape}: {uploaded:.1f} MB after the upload, {at_rest:.1f} MB at rest, {after:.1f} MB after a restart")
        finally:
            server.stop()


# The default IRI length limit, in GreyCat (TRIPLESTORE_IRI_MAX_BYTES) and in the bridge (BRIDGE_IRI_MAX_BYTES).
# A graph name lives in the `Graph` node, stored in blocks of 128 and rewritten whole on every write to the graph and
# by the background rounds. Without a limit, 100 graphs with 60,000-byte names, then 10 small writes from another
# account, take the storage of GreyCat 8.4.666 from 21 to 90 MB for good; and 73 SPARQL creations of such graphs,
# 337 MB at the peak.
IRI_LIMIT = 4096
TOO_LONG = 60000
# The space allowed beyond the names written: the indexes of 128 graphs (about 15 KB each) and the block copies
# GreyCat has not given back yet. 128 graphs at the limit take 1.4 MB at rest; 10 writes into one of them then take
# 6.7 MB at the time and 2.5 MB at rest, and 60 writes 33 MB at the time and 3.0 MB at rest. The same graphs with
# 64-byte names take 0.45 MB.
NAMES_MARGIN_MB = 3.0


def graph_name(i, size):
    """A graph name of exactly `size` bytes, without angle brackets, distinct for each `i`."""
    start = f"urn:e:g{i:03d}/"
    return start + "n" * (size - len(start))


def upload_graphs(gc, count, size):
    """An upload in one transaction (what an N-Quads document does through `/greycat/store`): one short triple in
    each of `count` graphs with names of `size` bytes. Returns the size of the names, in megabytes."""
    graphs = [f"<{graph_name(i, size)}>" for i in range(count)]
    gc.call("load_api::apply_within", [["add"] * count, graphs, [f"<urn:e:s{i}> <urn:e:p> <urn:e:o> ." for i in range(count)], 0, QUOTA_BYTES], timeout=120)
    return count * size / 1048576


def refusal(call):
    """The text of GreyCat's refusal for this call, which must be refused."""
    with pytest.raises(Exception) as refused:  # noqa: PT011: the caller checks the refusal text
        call()
    return getattr(refused.value, "read", lambda: b"")().decode(errors="replace") or repr(refused.value)


def update(gc, text):
    """A counted SPARQL update, sent straight to GreyCat."""
    gc.call("sparql_api::update_counted", [text, False, "e9", None, None, QUOTA_BYTES], timeout=60)


class TestAHundredGraphsWithNamesTooLong:
    def test_a_hundred_graphs_with_names_too_long_are_refused_and_at_the_limit_the_space_stays_with_the_data(self, tmp_path_factory):
        """The block copy through graph names. The upload of 100 graphs with 60,000-byte names is refused whole:
        no graph, nothing more in the storage. At the limit: 128 graphs (a whole block of `Graph` nodes), then 10 short
        writes into a new graph, then 10 into the first graph at the limit, after a restart: the storage stays with the
        data written, within a margin, at rest and after a restart. Without the limit: from 21 to 90 MB, then 166 MB."""
        server, gc = start_server(tmp_path_factory, "names_upload")
        try:
            before = zone_files_mb(server)
            graphs = len(gc.call("sparql_api::graphs", []))
            read = refusal(lambda: upload_graphs(gc, 100, TOO_LONG))
            assert "IRI too long: 60000 bytes" in read and "TRIPLESTORE_IRI_MAX_BYTES" in read, read[:300]
            assert len(gc.call("sparql_api::graphs", [])) == graphs, "a graph with a name too long was created"
            after_refusal = settles_under(server, before + 0.5)
            assert after_refusal <= before + 0.5, f"upload refused: storage from {before:.1f} to {after_refusal:.1f} MB"
            names = upload_graphs(gc, 128, IRI_LIMIT)
            for j in range(10):
                update(gc, f'INSERT DATA {{ GRAPH <urn:e:other> {{ <urn:e:x{j}> <urn:e:p> "short {j}" }} }}')
            limit = before + names + NAMES_MARGIN_MB
            at_rest = settles_under(server, limit)
            assert at_rest <= limit, f"storage at {at_rest:.1f} MB at rest for {names:.1f} MB of names (limit {limit:.1f})"
            server.stop()
            gc = start(server)
            for j in range(10):
                update(gc, f'INSERT DATA {{ GRAPH <{graph_name(0, IRI_LIMIT)}> {{ <urn:e:a> <urn:e:l{j}> <urn:e:b> }} }}')
            after = settles_under(server, limit)
            assert after <= limit, f"storage at {after:.1f} MB after a restart and 10 writes (limit {limit:.1f})"
            assert len(gc.call("sparql_api::graphs", [])) == graphs + 129
            print(f"names: {after_refusal:.1f} MB after the refusal, {names:.2f} MB of names at the limit, {at_rest:.1f} MB at rest, {after:.1f} MB after a restart")
        finally:
            server.stop()


class TestAHundredAndTwentyEightSparqlCreations:
    def test_a_hundred_and_twenty_eight_sparql_creations_at_the_limit_keep_the_storage_linear(self, tmp_path_factory):
        """The same block copy without an upload: each graph created by its own SPARQL update. A 60,000-byte name is
        refused, nothing written; 128 creations at the limit keep the storage to the names written, within a margin, at
        rest and after a restart. Without the limit, on GreyCat 8.4.666: 73 creations of 60,000-byte names, 337 MB at
        the peak, 157 MB kept."""
        server, gc = start_server(tmp_path_factory, "names_sparql")
        try:
            before = zone_files_mb(server)
            graphs = len(gc.call("sparql_api::graphs", []))
            read = refusal(lambda: update(gc, f'INSERT DATA {{ GRAPH <{graph_name(0, TOO_LONG)}> {{ <urn:e:s> <urn:e:p> <urn:e:o> }} }}'))
            assert "IRI too long: 60000 bytes" in read, read[:300]
            assert len(gc.call("sparql_api::graphs", [])) == graphs, "a graph with a name too long was created"
            for i in range(128):
                update(gc, f'INSERT DATA {{ GRAPH <{graph_name(i, IRI_LIMIT)}> {{ <urn:e:s> <urn:e:p> <urn:e:o> }} }}')
            limit = before + 128 * IRI_LIMIT / 1048576 + NAMES_MARGIN_MB
            at_rest = settles_under(server, limit)
            assert at_rest <= limit, f"storage at {at_rest:.1f} MB at rest after 128 creations (limit {limit:.1f})"
            server.stop()
            gc = start(server)
            after = zone_files_mb(server)
            assert after <= limit, f"storage at {after:.1f} MB after a restart (limit {limit:.1f})"
            assert len(gc.call("sparql_api::graphs", [])) == graphs + 128
            print(f"creations: {at_rest:.1f} MB at rest, {after:.1f} MB after a restart")
        finally:
            server.stop()


def send(port, path, body, content_type, method="POST"):
    """A request to the bridge: returns (status, text)."""
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=body.encode(), method=method,
                                     headers={"Content-Type": content_type, "X-Forwarded-For": "10.31.0.1"})
    try:
        with urllib.request.urlopen(request, timeout=60) as answer:
            return answer.status, answer.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


class Documents(http.server.BaseHTTPRequestHandler):
    """Serves the documents for `LOAD`, in Turtle: `/short` holds a short triple, `/long` a subject that is too long."""
    bodies = {}

    def do_GET(self):  # noqa: N802: name required by http.server
        text = self.bodies.get(self.path)
        if text is None:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/turtle")
        self.send_header("Content-Length", str(len(text.encode())))
        self.end_headers()
        self.wfile.write(text.encode())

    def log_message(self, *args):
        pass


class TestAnIriOrAGraphNameTooLong:
    def test_an_iri_or_a_graph_name_too_long_is_refused_by_every_write_route_of_the_bridge(self, tmp_path_factory):
        """Every write route of the bridge, through both architectures: SPARQL (INSERT DATA, WITH, GRAPH, CREATE, COPY, MOVE,
        ADD, LOAD … INTO GRAPH, computed IRI), `/store` and `/greycat/store` in N-Quads, TriG and Turtle. A graph name or an
        IRI one byte over the limit: 400, nothing written (no extra graph, no triple). At exactly the limit: written."""
        bridge_binary.ready(bridge_binary.BRIDGE)
        server, gc = start_server(tmp_path_factory, "names_routes")
        documents = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Documents)
        threading.Thread(target=documents.serve_forever, daemon=True).start()
        bridge = None
        try:
            too_long, exact = graph_name(1, IRI_LIMIT + 1), graph_name(2, IRI_LIMIT)
            Documents.bodies = {"/short": "<urn:e:s> <urn:e:p> <urn:e:o> .\n", "/long": f"<{too_long}> <urn:e:p> <urn:e:o> .\n"}
            doc = f"http://127.0.0.1:{documents.server_address[1]}"
            environment = {
                "PATH": os.environ["PATH"], "GREYCAT_URL": f"http://127.0.0.1:{server.port}",
                "GREYCAT_USER": "reader", "GREYCAT_PASSWORD": loading.BRIDGE_PASSWORDS["reader"], "GREYCAT_WRITE_USER": "writer", "GREYCAT_WRITE_PASSWORD": WRITER_PASSWORD,
                "BRIDGE_PUBLIC_URL": "http://bridge.test/sparql", "BRIDGE_TRUSTED_PROXIES": "1", "BRIDGE_TRUSTED_PROXY_ADDRESSES": "127.0.0.1", "BRIDGE_TEST_LOCAL_TRUSTED_PROXIES": "1",
                "BRIDGE_TEST_PRIVATE_LOAD_TARGETS": "1",
            }
            bridge, port = loading.start_bridge([str(bridge_binary.BRIDGE)], environment)
            assert port, "the bridge stopped before listening"
            update(gc, 'INSERT DATA { GRAPH <urn:e:src> { <urn:e:s> <urn:e:p> <urn:e:o> } }')
            graphs, triples = len(gc.call("sparql_api::graphs", [])), gc.call("load_api::count", ["<urn:e:src>"])
            writes = [
                f'INSERT DATA {{ GRAPH <{too_long}> {{ <urn:e:s> <urn:e:p> "v" }} }}',
                f'INSERT DATA {{ GRAPH <urn:e:src> {{ <{too_long}> <urn:e:p> "v" }} }}',
                f'INSERT DATA {{ GRAPH <urn:e:src> {{ <urn:e:s> <urn:e:p> "v"^^<{too_long}> }} }}',
                f'WITH <{too_long}> INSERT {{ <urn:e:s> <urn:e:p> "v" }} WHERE {{ }}',
                f'CREATE GRAPH <{too_long}>',
                f'COPY <urn:e:src> TO <{too_long}>',
                f'MOVE <urn:e:src> TO <{too_long}>',
                f'ADD <urn:e:src> TO <{too_long}>',
                f'INSERT {{ GRAPH <urn:e:src> {{ ?s <urn:e:p> "v" }} }} WHERE {{ BIND(IRI(CONCAT("{too_long[:9]}", "{too_long[9:]}")) AS ?s) }}',
            ]
            answers = []
            for path in ("/sparql", "/greycat/sparql"):
                for text in writes:
                    answers.append((path, text[:40], *send(port, path, text, "application/sparql-update")))
            answers.append(("/sparql", "LOAD INTO", *send(port, "/sparql", f"LOAD <{doc}/short> INTO GRAPH <{too_long}>", "application/sparql-update")))
            answers.append(("/sparql", "LOAD long", *send(port, "/sparql", f"LOAD <{doc}/long> INTO GRAPH <urn:e:src>", "application/sparql-update")))
            for path in ("/store", "/greycat/store"):
                answers.append((path, "N-Quads", *send(port, path, f"<urn:e:s> <urn:e:p> <urn:e:o> <{too_long}> .\n", "application/n-quads")))
                answers.append((path, "TriG", *send(port, path, f"<{too_long}> {{ <urn:e:s> <urn:e:p> <urn:e:o> . }}\n", "application/trig")))
                answers.append((path, "Turtle", *send(port, f"{path}?graph={urllib.parse.quote(too_long, safe='')}", "<urn:e:s> <urn:e:p> <urn:e:o> .\n", "text/turtle", "PUT")))
                answers.append((path, "Turtle, subject", *send(port, f"{path}?graph=urn%3Ae%3Asrc", f"<{too_long}> <urn:e:p> <urn:e:o> .\n", "text/turtle")))
            faults = [f"{path} {shape}: {status} {text[:200]}" for path, shape, status, text in answers
                      if status != 400 or "Nothing was written" not in text or too_long in text]
            assert not faults, "\n".join(faults)
            assert len(gc.call("sparql_api::graphs", [])) == graphs, "a graph with a name too long was created"
            assert gc.call("load_api::count", ["<urn:e:src>"]) == triples, "a refused write left triples behind"
            # at exactly the limit: every route writes
            accepted = [
                send(port, "/sparql", f'INSERT DATA {{ GRAPH <{exact}> {{ <{exact}> <urn:e:p> "v"^^<{exact}> }} }}', "application/sparql-update"),
                send(port, "/greycat/sparql", f'INSERT DATA {{ GRAPH <{exact}> {{ <{exact}> <urn:e:q> "v" }} }}', "application/sparql-update"),
                send(port, "/store", f"<{exact}> <urn:e:r> <urn:e:o> <{exact}> .\n", "application/n-quads"),
                send(port, "/greycat/store", f"<{exact}> {{ <{exact}> <urn:e:t> <urn:e:o> . }}\n", "application/trig"),
                send(port, f"/store?graph={urllib.parse.quote(exact, safe='')}", f"<{exact}> <urn:e:u> <urn:e:o> .\n", "text/turtle", "POST"),
            ]
            assert all(200 <= status < 300 for status, _ in accepted), [(status, text[:200]) for status, text in accepted]
            assert gc.call("load_api::count", [f"<{exact}>"]) == 5
        finally:
            documents.shutdown()
            if bridge is not None:
                bridge.kill()
                bridge.wait(timeout=30)
            server.stop()
