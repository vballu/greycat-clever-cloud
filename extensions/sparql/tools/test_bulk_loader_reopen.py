"""Bulk loader and bulk sort, without GreyCat: reopening a graph by hand (RELEASE_HOLD=1), a sort mode set to 0, a graph
named by an address with slashes, a link written just after the reopening."""
import bulk_load
import common
import bulk_sort
from test_bulk_sort_manifest_and_settings import A, FakeS3, sort
from test_bulk_load import FINISHED, STATS, Target


# --- RELEASE_HOLD=1, the way out after a loader was killed outright -------------------------------------------------

def test_reopening_a_graph_by_hand_needs_nothing_but_the_graph(monkeypatch, tmp_path, capsys):
    """"RELEASE_HOLD=1 only reopens": the loader reads no other setting first. Reading SORTED_SET_PREFIX would end on a
    Python traceback (KeyError) instead of the reopening. Releasing a graph left held depends on the graph name only."""
    gc = Target(FINISHED)
    for name in ("LOAD_WORDS", "RELOAD_WORDS", "RELOAD_VALUE_KEYS", "DISTRICT_SIZE", "RESULTS_SUBFOLDER", "SORTED_SET_PREFIX", "TARGET_NAME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TARGET_GRAPH", "g")
    monkeypatch.setenv("RELEASE_HOLD", "1")
    monkeypatch.setattr(common, "target", lambda: gc)
    lines = []
    code = bulk_load.cli(out=lines.append)
    print("code:", code, "; said:", lines, capsys.readouterr().out.strip())
    assert code == 0 and gc.args.get("bulk_api::bulk_open") == [["g"]]


def test_the_loader_says_when_the_graph_it_meant_to_open_was_not_held():
    """`bulk_open` answers false when the graph was not held, or no longer exists under that name (renamed, deleted,
    reopened by another loader). `reopen` then does not log "reopened": the operator learns that the hold was undone by
    someone other than this loader."""
    class Gone(Target):
        def call(self, fn, args=(), timeout=0):
            if fn == "bulk_api::bulk_open":
                return False
            return super().call(fn, args, timeout)
    logs = []
    bulk_load.reopen(Gone(FINISHED), "g", logs.append)
    print(logs)
    assert not any("reopened to writes" in line for line in logs),"\"reopened\" although GreyCat answered there was nothing to reopen"


# --- a sort switch set to 0 does not count as a mode asked for -------------------------------------------------

def test_a_sort_mode_set_to_0_is_not_counted_as_a_mode(monkeypatch, tmp_path):
    """`common.switch`: "1 sets it, empty or 0 leaves it". The bulk sort reads the modes before counting them:
    SORT_WORDS_ONLY=0 with SORT_DICTIONARY_ONLY=1 is accepted (only one partial mode at a time), since the first
    one is not asked for. The scan of the sources (test_bulk_loader_switches.py) only sees comparisons with "1"."""
    out, manifest = sort(tmp_path, "a", A)
    import json
    files = {f"sort/{p.name}": p.read_bytes() for p in out.iterdir() if p.name != "manifest.json"}
    files["sort/manifest.json"] = json.dumps(manifest).encode()
    monkeypatch.setattr(common, "s3_client", lambda: FakeS3(files))
    monkeypatch.setenv("SORTED_SET_PREFIX", "sort")
    monkeypatch.setenv("WORK_DIR", str(tmp_path / "sort_work"))
    monkeypatch.delenv("SORT_INDEXES_ONLY", raising=False)
    monkeypatch.setenv("SORT_WORDS_ONLY", "0")
    monkeypatch.setenv("SORT_DICTIONARY_ONLY", "1")
    refused = None
    try:
        bulk_sort.main()
    except bulk_sort.SortError as e:
        refused = str(e)
    print("refusal:", refused)
    assert refused is None, "a mode set to 0 is counted as asked for"


# --- a graph named by an address with slashes -------------------------------------------------------------------

def test_a_graph_named_by_an_address_with_slashes_takes_its_slices(tmp_path):
    """"The loader names a SPARQL graph with its angle brackets." The slice file, local and uploaded, takes a name
    without the slashes of `<http://example.org/g>`: with them, it would point into folders that do not exist, and the
    first slice would fail on a file error reported as "GreyCat or the Cellar is not answering"."""
    class Files(Target):
        def put_file(self, path, data, size=None):
            return path

        def delete_file(self, path):
            pass

        def call_task(self, fn, args=(), task_class="large", **more):
            return {"lines": 1}
    send = bulk_load.sender(Files(FINISHED), "<http://example.org/g>", "words", "bulk_api::bulk_words", tmp_path, extra=(1,))
    failed = None
    try:
        send(0, iter([b"1\t2"]), 0)
    except OSError as e:
        failed = f"{type(e).__name__}: {e}"
    print("first slice:", failed)
    assert failed is None


# --- a link written just after the reopening does not make the loader end in failure --------------------------

def test_a_link_written_right_after_the_graph_reopens_is_not_a_gap():
    """The counts of a graph written to since it was bound are not a gap: triples, values, links, tidied and
    resources, and `pending` too. A link written between the reopening of the graph and the reading of the counts
    waits for its tidying (the background task runs every 5 s): counted as a gap, it would end the load on "pending: 1
    instead of 0" with a correct and complete index. Writes held back at the door during the load come back
    precisely at the reopening."""
    manifest = {"addresses": 9, "triples": 9, "values": 3, "links": 6}
    stats = {**STATS, "resources": 11, "triples": 10, "values": 3, "links": 7, "tidied": 6, "pending": 1, "edited": True,
             "predicates_indexed": True, "values_indexed": True, "words_indexed": True}
    gaps = bulk_load.check(stats, manifest, True)
    print("gaps reported:", gaps)
    assert gaps == []
