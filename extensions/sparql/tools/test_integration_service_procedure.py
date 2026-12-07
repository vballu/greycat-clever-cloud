"""The reloads of an index on a live graph, end to end, against a real local GreyCat (free port). A cut load resumed
from another sorted set keeps right links and a right dictionary, a cut word reload can be replayed, writes made while
the words are reloaded stay in the index, a write that overlaps the proof or the emptying of an index is not lost, and a
loader still running with another sorted set cannot write into a graph bound to a new one. No real data."""
import contextlib
import gzip
import io
import threading
import urllib.error

import pytest

import bulk_load
import bulk_sort
from test_integration_out_of_order_runs import DATA, rows, sort, words_found, written
from test_integration_dataset_switch import cellar, final_verdict, folder_of, run_sort
from test_integration_loading import CutAfter, fresh, greycat, holding, load, opener, signed_client  # noqa: F401

# the stamp of another sorted set of the same data: a graph bound to it is proved before anything else
ELSEWHERE = 4242


def triples_of(nt):
    return sorted(tuple(x.decode() for x in t) for t in bulk_sort.triples(io.BytesIO(nt)))


def read_every_way(greycat, graph, nt):
    """Every expected triple, read by its subject, by its object (links) and as a whole. Returns the differences."""
    want = triples_of(nt)
    problems = []
    got = rows(greycat, graph, None, None, None)
    if got != want:
        problems.append(f"whole read: {len(got)} triples instead of {len(want)}")
    for s, p, o in want:
        if rows(greycat, graph, s, p, o) != [(s, p, o)]:
            problems.append(f"by subject: {s} {p} {o} -> {rows(greycat, graph, s, p, o)}")
    objects = sorted({o for _, _, o in want if not o.startswith('"')})
    for o in objects:
        expected = sorted(t for t in want if t[2] == o)
        found = rows(greycat, graph, None, None, o)
        if found != expected:
            problems.append(f"by object {o}: {found} instead of {expected}")
    return problems


def cut_load(greycat, graph, files, tmp_path, when, size=1):
    """The loader, cut dead just after the slice for which `when(log row)` is true."""
    def record(row):
        if when(row):
            raise CutAfter
    with pytest.raises(CutAfter):
        bulk_load.load(greycat, graph, opener(files[0]), [], record, tmp_path, files[1], size=size, log=lambda _: None)


# --- the proof on "the beginning of each file" of a cut load ----------------------------------------------------

# DATA, plus a link between addresses already there, which sorts at the end of links.gz: terms.gz and values.gz
# identical, the links.gz of DATA is the beginning of this one. incoming.gz, however, gets the line in the middle.
MORE_LINK = DATA + b"<e:Paris> <e:type> <e:France> .\n"
# DATA, plus a triple whose two addresses sort after all the others: the terms.gz, values.gz and links.gz of DATA
# are the beginning of these. dictionary.gz, sorted by hash, gets its lines in the middle.
MORE_TERMS = DATA + b'<e:zzz> <e:zzzp> "v" .\n<e:zzy> <e:zzzp> "w" .\n<e:zzx> <e:zzzp> "x" .\n'


def test_a_cut_load_resumed_from_a_set_that_shares_its_beginning_keeps_right_incoming_links(greycat, tmp_path_factory, tmp_path):
    """The load of set A is cut after its incoming links. The data are sorted again with one more link (set B): the
    addresses, values and links the graph holds are indeed the beginning of B, and the proof passes. But the incoming
    links already written are A's, sorted by object: a recovery that skipped the first lines of B's incoming.gz would
    skip lines other than the ones the graph holds. The resumed load is refused, or ends with exactly set B."""
    a = sort(tmp_path_factory, DATA, words=False)
    b = sort(tmp_path_factory, MORE_LINK, words=False)
    assert list(bulk_sort.read_gz(b[0] / "terms.gz")) == list(bulk_sort.read_gz(a[0] / "terms.gz"))
    assert list(bulk_sort.read_gz(b[0] / "links.gz"))[:a[1]["links"]] == list(bulk_sort.read_gz(a[0] / "links.gz"))
    graph = "sv_shared_start_incoming"
    fresh(greycat, graph)
    cut_load(greycat, graph, a, tmp_path, lambda row: row["pass"] == "predicates")
    logs = []
    refused = None
    try:
        load(greycat, graph, b, tmp_path, size=1, log=logs.append)
    except Exception as e:  # noqa: BLE001
        refused = e
    print("refusal:", refused)
    print("log:", [line for line in logs if "bound" in line or "incoming" in line])
    if refused is None:
        gaps, text = final_verdict(greycat, graph, b[1], False)
        problems = read_every_way(greycat, graph, MORE_LINK)
        print("differences seen by the loader:", gaps, "; message:", text)
        print("actual differences:", problems)
        assert problems == [], "graph made of two sorted sets, and reported as matching"
    fresh(greycat, graph)


def test_a_cut_load_resumed_from_a_set_that_shares_its_beginning_keeps_a_right_dictionary(greycat, tmp_path_factory, tmp_path):
    """The same path, cut during the values: A's dictionary is written in full. Set B has three more
    addresses, sorted after all the others. The proof passes, the addresses are added, and the dictionary pass
    resumes at line 11 of B's dictionary.gz, sorted by hash."""
    a = sort(tmp_path_factory, DATA, words=False)
    b = sort(tmp_path_factory, MORE_TERMS, words=False)
    terms_a = list(bulk_sort.read_gz(a[0] / "terms.gz"))
    assert list(bulk_sort.read_gz(b[0] / "terms.gz"))[:len(terms_a)] == terms_a
    graph = "sv_shared_start_dictionary"
    fresh(greycat, graph)
    cut_load(greycat, graph, a, tmp_path, lambda row: row["pass"] == "values")
    refused = None
    try:
        load(greycat, graph, b, tmp_path, size=1)
    except Exception as e:  # noqa: BLE001
        refused = e
    print("refusal:", refused)
    if refused is None:
        gaps, text = final_verdict(greycat, graph, b[1], False)
        problems = read_every_way(greycat, graph, MORE_TERMS)
        again = greycat.call("load_api::ingest", [graph, ['<e:zzz> <e:zzzp> "v" .', '<e:zzy> <e:zzzp> "w" .', '<e:zzx> <e:zzzp> "x" .']])
        print("differences seen by the loader:", gaps, "; message:", text)
        print("actual differences:", problems, "; the same triples added again:", again)
        assert problems == [] and again["added"] == 0, "graph addresses not found through the dictionary, load reported as matching"
    fresh(greycat, graph)


# --- The word index loaded again, on a graph bound to another sorted set ------------------------------------------

SERVICE = DATA + """<e:Nantes> <e:note> "Ville de l'Ouest, belle et verte"@fr .
<e:Lyon> <e:note> "Capitale des Gaules"@fr .
<e:Paris> <e:note> "City of light"@en .
<e:France> <e:note> "Hexagone"@fr .
""".encode()


def graph_elsewhere(greycat, graph, files, tmp_path):
    """A graph loaded from the sorted set `files`, bound to another sorted set (`ELSEWHERE`), its word index split
    differently from the set's words.gz: the loader proves it before anything else, and RELOAD_WORDS loads its word
    index again."""
    out, made = files
    fresh(greycat, graph)
    load(greycat, graph, (out, {**made, "word_split": made["word_split"] + 1}), tmp_path, words=True, stamp=ELSEWHERE)
    progress = greycat.call("bulk_api::bulk_progress", [graph])
    assert progress["finished"] and progress["words_finished"] and progress["sort"] == ELSEWHERE, progress
    return progress


def word_gaps(greycat, graph, triples):
    """The word index compared with a search done another way: for each word of each text value, the subjects that
    hold this word in a value of that language, computed here from the triples."""
    held = {}
    for s, _, o in triples:
        if o.startswith('"'):
            text, lang = bulk_sort.literal_text(o.encode())
            if text is not None:
                for word in bulk_sort.split_words(text, lang):
                    held.setdefault((word, lang), set()).add(s.strip("<>"))
    gaps = []
    for (word, lang), subjects in sorted(held.items()):
        if not lang or not word.isascii():
            continue
        found = words_found(greycat, graph, word, lang)
        if found != sorted(subjects):
            gaps.append(f"{word}@{lang}: {found} instead of {sorted(subjects)}")
    return gaps


def service_set(tmp_path_factory, tmp_path, monkeypatch, nt=SERVICE):
    """A sorted set with its word index, and the Cellar that holds it. Returns ((sort folder, manifest), Cellar)."""
    out, made = sort(tmp_path_factory, nt, words=True)
    return (out, made), cellar(out, made)


def words_sorted_again(monkeypatch, tmp_path, s3, name="cellar"):
    """The word index sorted again (SORT_WORDS_ONLY): a new words.gz for the same sorted set."""
    resorted = run_sort(monkeypatch, tmp_path, s3, SORT_WORDS_ONLY="1")
    return folder_of(s3, tmp_path, name), resorted


def test_service_the_whole_way_on_a_graph_bound_to_another_set(greycat, tmp_path_factory, tmp_path, monkeypatch):
    """The word index sorted again, then loaded again on a graph bound to another sorted set, without incident. At
    the end, the word index is compared with a search done another way, and the loader must report what it did
    without a difference."""
    files, s3 = service_set(tmp_path_factory, tmp_path, monkeypatch)
    graph = "sv_service"
    graph_elsewhere(greycat, graph, files, tmp_path)
    before = word_gaps(greycat, graph, triples_of(SERVICE))
    folder, resorted = words_sorted_again(monkeypatch, tmp_path, s3)
    logs = []
    stats, written = load(greycat, graph, (folder, resorted), tmp_path, redo_words=True, log=logs.append)
    gaps, text = final_verdict(greycat, graph, resorted, True)
    after = word_gaps(greycat, graph, triples_of(SERVICE))
    print("index before:", before, "; index after:", after)
    print("passes:", sorted({r["pass"] for r in written}), "; differences reported:", gaps, "; message:", text)
    assert after == [] and gaps == []
    assert read_every_way(greycat, graph, SERVICE) == []
    fresh(greycat, graph)


@pytest.mark.parametrize("cut_after", range(0, 9))
def test_service_reload_cut_anywhere_then_run_again(greycat, tmp_path_factory, tmp_path, monkeypatch, cut_after):
    """The reload cut after any slice (proof or words), then run again to the end."""
    files, s3 = service_set(tmp_path_factory, tmp_path, monkeypatch)
    graph = f"sv_service_cut_{cut_after}"
    graph_elsewhere(greycat, graph, files, tmp_path)
    folder, resorted = words_sorted_again(monkeypatch, tmp_path, s3)
    try:
        load(greycat, graph, (folder, resorted), tmp_path, redo_words=True, size=6, cut_after=cut_after)
    except CutAfter:
        pass
    stats, written = load(greycat, graph, (folder, resorted), tmp_path, redo_words=True, size=6)
    gaps, text = final_verdict(greycat, graph, resorted, True)
    after = word_gaps(greycat, graph, triples_of(SERVICE))
    print("differences reported:", gaps, "; index:", after, "; message:", text)
    assert after == [] and gaps == [] and stats["words_indexed"] is True
    fresh(greycat, graph)


class StopBefore:
    """The tools' client, cut dead just before the first call to `fn`."""

    def __init__(self, gc, fn):
        self.gc, self.fn = gc, fn

    def call(self, fn, args=(), timeout=1800):
        if fn == self.fn:
            raise CutAfter
        return self.gc.call(fn, args, timeout)

    def call_task(self, fn, args=(), task_class="large", **more):
        if fn == self.fn:
            raise CutAfter
        return self.gc.call_task(fn, args, task_class, **more)

    def __getattr__(self, name):
        return getattr(self.gc, name)


NEW_VALUE = '<e:Lyon> <e:note> "Confluence magnifique"@fr .'


def test_service_a_write_after_the_index_is_emptied_does_not_block_its_reload(greycat, tmp_path_factory, tmp_path, monkeypatch):
    """The graph is proved, the word index emptied, and the automation is cut before the first slice of words. A
    SPARQL write arrives (the graph is live). The reload is run again: it must load the index. Otherwise the graph
    stays without a word index, and every word search fails."""
    files, s3 = service_set(tmp_path_factory, tmp_path, monkeypatch)
    graph = "sv_service_write"
    graph_elsewhere(greycat, graph, files, tmp_path)
    folder, resorted = words_sorted_again(monkeypatch, tmp_path, s3)
    with pytest.raises(CutAfter):
        load(StopBefore(greycat, "bulk_api::bulk_words"), graph, (folder, resorted), tmp_path, redo_words=True)
    assert greycat.call("load_api::stats", [graph])["words_indexed"] is False
    assert greycat.call("load_api::ingest", [graph, [NEW_VALUE]])["added"] == 1
    refused = None
    try:
        load(greycat, graph, (folder, resorted), tmp_path, redo_words=True)
    except urllib.error.HTTPError as e:
        refused = bulk_load.refusal(e)
    except Exception as e:  # noqa: BLE001
        refused = str(e)
    stats = greycat.call("load_api::stats", [graph])
    try:
        search = words_found(greycat, graph, "belle", "fr")
    except urllib.error.HTTPError as e:
        search = "error: " + e.read().decode()[:200]
    print("restart:", refused, "; word index complete:", stats["words_indexed"], "; search for \"belle\":", search)
    assert refused is None and stats["words_indexed"] is True, "word index emptied, reload refused"
    assert word_gaps(greycat, graph, triples_of(SERVICE) + [("<e:Lyon>", "<e:note>", '"Confluence magnifique"@fr')]) == []
    fresh(greycat, graph)


def test_service_writes_while_the_words_are_loaded_leave_a_right_index(greycat, tmp_path_factory, tmp_path, monkeypatch):
    """During the word pass: a value added, a value of the sorted set removed. The index at the end must reflect what
    the graph holds."""
    files, s3 = service_set(tmp_path_factory, tmp_path, monkeypatch)
    graph = "sv_service_during"
    graph_elsewhere(greycat, graph, files, tmp_path)
    folder, resorted = words_sorted_again(monkeypatch, tmp_path, s3)
    try:
        load(greycat, graph, (folder, resorted), tmp_path, redo_words=True, size=6, cut_after=5)
    except CutAfter:
        pass
    progress = greycat.call("bulk_api::bulk_progress", [graph])
    print("cut at:", {k: progress[k] for k in ("words", "words_finished", "sort")})
    assert greycat.call("load_api::ingest", [graph, [NEW_VALUE]])["added"] == 1
    gone = '<e:Lyon> <e:note> "Capitale des Gaules"@fr .'
    assert greycat.call("load_api::remove_triples", [graph, [gone]])["removed"] == 1
    refused = None
    try:
        load(greycat, graph, (folder, resorted), tmp_path, redo_words=True, size=6)
    except Exception as e:  # noqa: BLE001
        refused = e
    now = [t for t in triples_of(SERVICE) if t[2] != '"Capitale des Gaules"@fr'] + [("<e:Lyon>", "<e:note>", '"Confluence magnifique"@fr')]
    gaps, text = final_verdict(greycat, graph, resorted, True)
    print("restart:", refused, "; differences reported:", gaps, "; message:", text)
    index = word_gaps(greycat, graph, now)
    print("index:", index, "; \"capitale\":", words_found(greycat, graph, "capitale", "fr"))
    assert index == [] and words_found(greycat, graph, "capitale", "fr") == []
    fresh(greycat, graph)


@pytest.mark.parametrize("change", ["more", "fewer"])
def test_service_a_graph_with_one_triple_more_or_less_is_refused_and_keeps_its_index(greycat, tmp_path_factory, tmp_path, monkeypatch, change):
    files, s3 = service_set(tmp_path_factory, tmp_path, monkeypatch)
    graph = f"sv_service_{change}"
    graph_elsewhere(greycat, graph, files, tmp_path)
    if change == "more":
        greycat.call("load_api::ingest", [graph, [NEW_VALUE]])
    else:
        greycat.call("load_api::remove_triples", [graph, ['<e:France> <e:note> "Hexagone"@fr .']])
    folder, resorted = words_sorted_again(monkeypatch, tmp_path, s3)
    with pytest.raises(bulk_load.Stop) as refused:
        load(greycat, graph, (folder, resorted), tmp_path, redo_words=True)
    print("refusal:", refused.value)
    stats = greycat.call("load_api::stats", [graph])
    assert stats["words_indexed"] is True and "e:Lyon" in words_found(greycat, graph, "belle", "fr")
    fresh(greycat, graph)


def test_service_a_graph_with_terms_left_by_undone_writes_ends_without_a_gap(greycat, tmp_path_factory, tmp_path, monkeypatch):
    """The live graph received then lost triples whose addresses were new (here 99,999 addresses, just
    under EXTRA_MAX). It holds the same triples as its sorted set: the proof accepts it. At the end of the reload, the
    loader must report that everything is done."""
    files, s3 = service_set(tmp_path_factory, tmp_path, monkeypatch)
    graph = "sv_service_leftovers"
    graph_elsewhere(greycat, graph, files, tmp_path)
    extra = [f"<e:xa{i}> <e:xb{i}> <e:xc{i}> ." for i in range(33333)]
    assert greycat.call("load_api::ingest", [graph, extra], 600)["added"] == 33333
    # (The background tidying of incoming links may overlap this removal. Merged silently, the two would leave the
    # graph with incoming links of removed triples, and the proof would fail. GreyCat refuses one of the two; a
    # refused removal is replayed.)
    for attempt in range(10):
        try:
            assert greycat.call("load_api::remove_triples", [graph, extra], 600)["removed"] == 33333
            break
        except urllib.error.HTTPError as e:
            refusal = e.read().decode()
            assert "fusion" in refusal and attempt < 9, refusal
            print("removal overlapped by the background tidying, replayed:", refusal[:120])
    while greycat.call("load_api::stats", [graph])["pending"] > 0:
        # (the tidying requested here and the background tidying write the same queue: one is refused, replayed)
        written(greycat, "load_api::tidy", [graph])
    folder, resorted = words_sorted_again(monkeypatch, tmp_path, s3)
    refused = None
    try:
        load(greycat, graph, (folder, resorted), tmp_path, redo_words=True)
    except Exception as e:  # noqa: BLE001
        refused = e
    progress = greycat.call("bulk_api::bulk_progress", [graph])
    gaps, text = final_verdict(greycat, graph, resorted, True)
    print("refusal:", refused, "; bound:", progress["sort"] == bulk_load.stamp_of(resorted), "; graph addresses:", progress["terms"],
          "; sorted set addresses:", resorted["addresses"])
    print("differences reported at the end:", gaps)
    assert refused is None and word_gaps(greycat, graph, triples_of(SERVICE)) == []
    assert gaps == [], "everything is done and right, yet the loader ends in failure"
    fresh(greycat, graph)


# --- A long write straddling the proof ----------------------------------------------------------------------------

def test_a_long_write_begun_before_the_proof_never_leaves_a_proved_graph_that_differs(greycat, tmp_path_factory, tmp_path, monkeypatch):
    """A long update starts before the proof and ends during or after it: it removes a value of the sorted set and
    adds another (same counts). Its transaction started when no proof was under way. What must hold at the end:
    if the graph is bound to the sorted set and differs from it, it knows (emptying refused), or else its
    word index reflects what it holds."""
    files, s3 = service_set(tmp_path_factory, tmp_path, monkeypatch)
    graph = "sv_long_write"
    graph_elsewhere(greycat, graph, files, tmp_path)
    folder, resorted = words_sorted_again(monkeypatch, tmp_path, s3)
    padding = "\n".join(f'<e:pad> <e:padp> "value {i}" .' for i in range(40000))
    gone, new = '<e:Lyon> <e:note> "Capitale des Gaules"@fr .', NEW_VALUE
    outcome = {}

    def write():
        try:
            outcome["write"] = greycat.call("load_api::apply", [["add", "remove", "remove", "add"], [graph] * 4, [padding, padding, gone, new]], 600)
        except urllib.error.HTTPError as e:
            outcome["write"] = "refused: " + e.read().decode()[:200]

    import time
    writer = threading.Thread(target=write)
    t0 = time.time()
    writer.start()
    # Deliberate offset: the long write must be under way in GreyCat when the proof starts. Its open transaction
    # cannot be seen from outside; what the test checks holds whatever the actual order of the two.
    time.sleep(0.3)
    try:
        load(greycat, graph, (folder, resorted), tmp_path, redo_words=True)
        outcome["load"] = f"finished in {time.time() - t0:.1f} s"
    except urllib.error.HTTPError as e:
        outcome["load"] = "refused: " + bulk_load.refusal(e)[:200]
    except Exception as e:  # noqa: BLE001
        outcome["load"] = f"refused: {e}"[:240]
    writer.join()
    outcome["write_seconds"] = round(time.time() - t0, 1)
    print(outcome)
    progress = greycat.call("bulk_api::bulk_progress", [graph])
    bound = progress["sort"] == bulk_load.stamp_of(resorted)
    held = rows(greycat, graph, "<e:Lyon>", "<e:note>", None)
    stats = greycat.call("load_api::stats", [graph])
    print("bound:", bound,"; values of Lyon:", held, "; word index complete:", stats["words_indexed"])
    differs = ("<e:Lyon>", "<e:note>", '"Confluence magnifique"@fr') in held
    if bound and differs and stats["words_indexed"]:
        found = words_found(greycat, graph, "confluence", "fr")
        print("\"confluence\" through the words:", found)
        assert found == ["e:Lyon"], "graph proved, different from its sorted set, and word index reloaded without the written value"
    fresh(greycat, graph)


def test_service_the_way_out_after_a_blocked_reload(greycat, tmp_path_factory, tmp_path, monkeypatch):
    """The way out of the previous block, if it exists: run again with LOAD_WORDS=1, without RELOAD_WORDS. The index must
    then be complete and right, including the value written in the meantime."""
    files, s3 = service_set(tmp_path_factory, tmp_path, monkeypatch)
    graph = "sv_service_way_out"
    graph_elsewhere(greycat, graph, files, tmp_path)
    folder, resorted = words_sorted_again(monkeypatch, tmp_path, s3)
    with pytest.raises(CutAfter):
        load(StopBefore(greycat, "bulk_api::bulk_words"), graph, (folder, resorted), tmp_path, redo_words=True)
    assert greycat.call("load_api::ingest", [graph, [NEW_VALUE]])["added"] == 1
    stats, written = load(greycat, graph, (folder, resorted), tmp_path, words=True)
    index = word_gaps(greycat, graph, triples_of(SERVICE) + [("<e:Lyon>", "<e:note>", '"Confluence magnifique"@fr')])
    print("LOAD_WORDS=1 without RELOAD_WORDS:", sorted({r["pass"] for r in written}), "; index complete:", stats["words_indexed"], "; differences:", index)
    assert stats["words_indexed"] is True and index == []
    fresh(greycat, graph)


@pytest.mark.parametrize("links", [10000, 20000, 40000])
def test_the_proof_of_a_subject_with_many_links_takes_about_as_long_as_its_load(greycat, tmp_path_factory, tmp_path, links):
    """"As long as three load passes" (bulk_load.py). The proof looks up each line in the subject's list, reading
    it again from the start: for a subject that carries many links or values, the time grows as the square.
    Measured on a single subject."""
    import time
    nt = "".join(f'<e:hub> <e:p> <e:o{i:06d}> .\n<e:hub> <e:v> "value {i}" .\n' for i in range(links)).encode()
    files = sort(tmp_path_factory, nt, words=False)
    graph = f"sv_hub_{links}"
    fresh(greycat, graph)
    t0 = time.time()
    load(greycat, graph, files, tmp_path, size=4000000, stamp=ELSEWHERE)
    loaded = time.time() - t0
    written = []
    t0 = time.time()
    bulk_load.load(greycat, graph, opener(files[0]), [], written.append, tmp_path, files[1], size=4000000, log=lambda _: None)
    proved = time.time() - t0
    took = {r["pass"]: r["seconds"] for r in written}
    print(f"{links} links and {links} values on one subject: full load {loaded:.1f} s, proof {proved:.1f} s, {took}")
    fresh(greycat, graph)
    assert proved < 5 * loaded, "the proof takes far longer than the load"


def test_a_write_that_overlaps_the_emptying_of_the_index_is_not_lost_from_it(greycat, tmp_path_factory, tmp_path, monkeypatch):
    """No proof here: the graph is already bound to its sorted set. An update starts, RELOAD_WORDS
    empties the index and reloads it while the update runs, then the update ends. It adds a value: that value must
    be found through its words, or else one of the two operations must be refused."""
    import time
    files, s3 = service_set(tmp_path_factory, tmp_path, monkeypatch)
    graph = "sv_emptying_write"
    graph_elsewhere(greycat, graph, files, tmp_path)
    folder, resorted = words_sorted_again(monkeypatch, tmp_path, s3)
    load(greycat, graph, (folder, resorted), tmp_path)   # the proof alone: the graph is bound, nothing is emptied
    assert greycat.call("bulk_api::bulk_progress", [graph])["sort"] == bulk_load.stamp_of(resorted)
    padding = "\n".join(f'<e:pad> <e:padp> "value {i}" .' for i in range(40000))
    outcome = {}

    def write():
        try:
            outcome["write"] = greycat.call("load_api::apply", [["add", "remove", "add"], [graph] * 3, [padding, padding, NEW_VALUE]], 600)
        except urllib.error.HTTPError as e:
            outcome["write"] = "refused: " + e.read().decode()[:200]

    writer = threading.Thread(target=write)
    t0 = time.time()
    writer.start()
    # Deliberate offset: the long write must be under way in GreyCat when the emptying of the word index starts.
    # Its open transaction cannot be seen from outside; what the test checks holds whatever the actual order of the two.
    time.sleep(0.3)
    try:
        load(greycat, graph, (folder, resorted), tmp_path, redo_words=True)
        outcome["load"] = f"finished in {time.time() - t0:.1f} s"
    except Exception as e:  # noqa: BLE001
        outcome["load"] = f"refused: {e}"[:240]
    gaps, text = final_verdict(greycat, graph, resorted, True)
    outcome["reported before the write ended"] = (gaps, text[:60])
    writer.join()
    outcome["write_seconds"] = round(time.time() - t0, 1)
    print(outcome)
    held = rows(greycat, graph, "<e:Lyon>", "<e:note>", None)
    stats = greycat.call("load_api::stats", [graph])
    found = words_found(greycat, graph, "confluence", "fr")
    print("values of Lyon:", held, "; word index complete:", stats["words_indexed"], "; \"confluence\" through the words:", found)
    if ("<e:Lyon>", "<e:note>", '"Confluence magnifique"@fr') in held and stats["words_indexed"]:
        assert found == ["e:Lyon"], "value written during the emptying: stored, and missing from the word index"
    fresh(greycat, graph)


def test_short_writes_while_the_words_are_loaded_are_all_in_the_index(greycat, tmp_path_factory, tmp_path, monkeypatch):
    """Short writes, continuously, while the word pass runs (after the emptying). Every value whose insertion was
    accepted must be found through its words at the end, and the reload must succeed or say why."""
    files, s3 = service_set(tmp_path_factory, tmp_path, monkeypatch)
    graph = "sv_short_writes"
    graph_elsewhere(greycat, graph, files, tmp_path)
    folder, resorted = words_sorted_again(monkeypatch, tmp_path, s3)
    stop, accepted, refused, started = threading.Event(), [], [], threading.Event()

    def write():
        started.wait()
        i = 0
        while not stop.is_set() and i < 400:
            i += 1
            try:
                if greycat.call("load_api::ingest", [graph, [f'<e:Lyon> <e:note> "mot{i} belle"@fr .']], 60)["added"] == 1:
                    accepted.append(i)
            except urllib.error.HTTPError as e:
                refused.append((i, e.read().decode()[:120]))

    writer = threading.Thread(target=write)
    writer.start()
    rows_written = []

    def record(row):
        rows_written.append(row)
        if row["pass"] == "words":
            started.set()

    outcome = None
    runs = 0
    try:
        while runs < 30:
            runs += 1
            try:
                bulk_load.load(greycat, graph, opener(folder), [], record, tmp_path, resorted, size=1, log=lambda _: None, redo_words=True)
                outcome = "finished"
                break
            except Exception as e:  # noqa: BLE001
                outcome = (bulk_load.refusal(e) if isinstance(e, urllib.error.HTTPError) else str(e))[:200]
                if not started.is_set():
                    break
    finally:
        started.set()
        stop.set()
        writer.join()
    stats = greycat.call("load_api::stats", [graph])
    missing = [i for i in accepted if words_found(greycat, graph, f"mot{i}", "fr") != ["e:Lyon"]]
    belle = words_found(greycat, graph, "belle", "fr")
    print("loader:", outcome, "after", runs, "runs; writes accepted:", len(accepted), "; refused:", len(refused), refused[:2])
    print("index complete:", stats["words_indexed"], "; accepted values not found by their word:", missing[:20], "; \"belle\":", belle)
    assert stats["words_indexed"] is True and missing == [] and word_gaps(greycat, graph, triples_of(SERVICE)) == [] or not accepted
    fresh(greycat, graph)


# --- Two loaders, two sorted sets -----------------------------------------------------------------------------------

def test_a_loader_still_running_with_the_former_set_cannot_write_into_a_graph_bound_to_another(greycat, tmp_path_factory, tmp_path):
    """The data are sorted again (one value corrected, same counts) while a loader is still running with the former
    sorted set (an old instance of the automation during a redeployment: it reads its local copies). The new loader
    proves the beginning of the graph and binds it to the new set. The old one sends its next slice, signed with the
    mark of its launch, which no longer holds the graph. The graph must remain that of a single set, or the load be
    refused."""
    from test_integration_dataset_switch import OTHER
    a = sort(tmp_path_factory, DATA, words=False)
    b = sort(tmp_path_factory, OTHER, words=False)
    graph = "sv_two_sets"
    fresh(greycat, graph)
    # the old loader: cut here after its first slice of values (2 lines), it is "still running"
    cut_load(greycat, graph, a, tmp_path, lambda row: row["pass"] == "values", size=2)
    values_a = list(bulk_sort.read_gz(a[0] / "values.gz"))

    class Meanwhile:
        """The new loader; just before its first slice of values, the old one writes its own."""
        done = False
        accepted = False

        def __init__(self, gc):
            self.gc = gc

        def call_task(self, fn, args=(), task_class="large", **more):
            if fn == "bulk_api::bulk_values" and not Meanwhile.done:
                Meanwhile.done = True
                # (the old loader signs its slice with the mark of its launch, and the number of the old sorted
                # set: GreyCat must refuse it)
                old = signed_client(greycat, graph, bulk_load.stamp_of(a[1]), 99)
                send = bulk_load.sender(old, graph, "values", "bulk_api::bulk_values", tmp_path, token="old",
                                        extra=(bulk_load.stamp_of(a[1]),))
                try:
                    print("slice of the old loader accepted:", send(1, iter(values_a[2:4]), 2), "lines")
                    Meanwhile.accepted = True
                except Exception as e:  # noqa: BLE001
                    print("slice of the old loader refused:", str(e)[:160])
            return self.gc.call_task(fn, args, task_class, **more)

        def __getattr__(self, name):
            return getattr(self.gc, name)

    outcomes = []
    for _ in range(3):
        try:
            load(Meanwhile(greycat), graph, b, tmp_path, size=2)
            outcomes.append("finished")
            break
        except Exception as e:  # noqa: BLE001
            outcomes.append(str(e)[:160])
    print("runs of the new loader:", outcomes)
    assert not Meanwhile.accepted, "a slice from a loader of the old sorted set entered a graph bound to the new one"
    if outcomes[-1] == "finished":
        gaps, text = final_verdict(greycat, graph, b[1], False)
        held = rows(greycat, graph, "<e:Lyon>", "<e:label>", None)
        by_value = [rows(greycat, graph, None, "<e:label>", o) for _, _, o in held]
        print("differences reported:", gaps, "; message:", text[:70], "; stored value:", held, "; found by its value:", by_value)
        assert by_value == [held], "graph made of two sorted sets: the stored value is not found by its value"
    fresh(greycat, graph)


# --- writes that overlap the emptying of the value index or a slice of the proof ------------------------------------

def test_a_long_write_that_overlaps_the_emptying_of_the_value_index_is_not_lost_from_it(greycat, tmp_path_factory, tmp_path, monkeypatch):
    """The same mechanism as the write straddling the proof, for `bulk_reset_value_keys`: a long update starts,
    RELOAD_VALUE_KEYS empties the value index and reloads it while the update runs, then the update ends. Its
    transaction started before the emptying: what it stores goes into the discarded index. It must be refused (or
    the emptying be): at the end, every value the graph holds is found by its value."""
    import time
    out, made = sort(tmp_path_factory, SERVICE, words=False)
    graph = "sv_emptying_keys"
    fresh(greycat, graph)
    load(greycat, graph, (out, made), tmp_path)
    again = {**made, "value_key": 2}
    padding = "\n".join(f'<e:pad> <e:padp> "value {i}" .' for i in range(40000))
    outcome = {}

    def write():
        try:
            outcome["write"] = greycat.call("load_api::apply", [["add", "remove", "add"], [graph] * 3, [padding, padding, NEW_VALUE]], 600)
        except urllib.error.HTTPError as e:
            outcome["write"] = "refused: " + e.read().decode()[:200]

    writer = threading.Thread(target=write)
    writer.start()
    # Deliberate offset: the long write must be under way in GreyCat when the emptying of the value index starts.
    # Its open transaction cannot be seen from outside; what the test checks holds whatever the actual order of the two.
    time.sleep(0.3)
    try:
        load(greycat, graph, (out, again), tmp_path, redo_keys=True)
        outcome["load"] = "finished"
    except Exception as e:  # noqa: BLE001
        outcome["load"] = f"refused: {e}"[:240]
    writer.join()
    print(outcome)
    if not outcome["load"].startswith("finished"):
        # the emptying was overlapped until it ran out of attempts: run again on its own, it succeeds
        load(greycat, graph, (out, again), tmp_path, redo_keys=True)
    assert greycat.call("load_api::stats", [graph])["values_indexed"] is True
    held = rows(greycat, graph, "<e:Lyon>", "<e:note>", None)
    for s, p, o in held:
        assert rows(greycat, graph, None, p, o) == [(s, p, o)], "value stored, not found by its value"
    written = ("<e:Lyon>", "<e:note>", '"Confluence magnifique"@fr') in held
    assert written == (not str(outcome["write"]).startswith("refused")), outcome
    fresh(greycat, graph)


@pytest.mark.parametrize("delay", [0.0, 0.02, 0.05, 0.1, 0.2, 0.4])
def test_a_short_write_inside_a_slice_of_the_proof_fails_the_slice_or_cancels_the_proof(greycat, tmp_path_factory, tmp_path, delay):
    """The proof slice runs under the hold of its launch, and a short write starts and ends while it runs (or just
    before, or just after, depending on the delay). Whatever the order in which they end: the write is refused, or the
    slice is, or the proof under way no longer counts. Never a proof that still holds although the graph changed
    beneath it."""
    import time
    values = 30000
    nt = "".join(f'<e:hub> <e:v> "value {i}" .\n' for i in range(values)).encode() + b'<e:hub> <e:p> <e:other> .\n'
    out, made = sort(tmp_path_factory, nt, words=False)
    graph = f"sv_overlap_{int(delay * 100)}"
    fresh(greycat, graph)
    load(greycat, graph, (out, made), tmp_path, size=4000000, stamp=ELSEWHERE)
    stamp = bulk_load.stamp_of(made)
    client = holding(greycat, graph, stamp)
    bulk_load.load_pass("t", bulk_sort.read_gz(out / "terms.gz"), bulk_load.sender(client, graph, "t", "bulk_api::bulk_adopt_terms", tmp_path, extra=(stamp,)),
                        [], lambda row: None, size=4000000, held=0)
    path = greycat.put_file(f"import/{graph}_values", b"".join(line + b"\n" for line in bulk_sort.read_gz(out / "values.gz")))
    outcome = {}

    def slice_():
        try:
            outcome["slice"] = client.call("bulk_api::bulk_adopt_values", [graph, path, 0, stamp], 600)["lines"]
        except urllib.error.HTTPError as e:
            outcome["slice"] = "refused: " + e.read().decode()[:160]

    def write():
        time.sleep(delay)
        try:
            outcome["write"] = greycat.call("load_api::apply", [["remove", "add"], [graph] * 2,
                                                                ['<e:hub> <e:v> "value 7" .', '<e:hub> <e:v> "value other" .']], 60)
        except urllib.error.HTTPError as e:
            outcome["write"] = "refused: " + e.read().decode()[:160]

    threads = [threading.Thread(target=slice_), threading.Thread(target=write)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    progress = greycat.call("bulk_api::bulk_progress", [graph])
    changed = rows(greycat, graph, "<e:hub>", "<e:v>", '"value other"') != []
    print(f"delay {delay}:", outcome, "; proof under way:", progress["adopting"] == stamp, progress["adopt_values"], "; graph changed:", changed)
    assert changed == (not str(outcome["write"]).startswith("refused"))
    if changed:
        # the graph is no longer the one the slice compared: the proof no longer holds, and its end is refused
        assert progress["adopting"] == 0, "proof still under way on a graph that has changed"
        with pytest.raises(urllib.error.HTTPError):
            client.call("bulk_api::bulk_adopt", [graph, made["addresses"], made["values"], made["links"], 0, stamp], 60)
        assert greycat.call("bulk_api::bulk_release", [graph, stamp, 1]) is True
        # and the loader sees it in its counts or in the proof, without emptying anything
        with pytest.raises(Exception):  # noqa: B017, PT011
            load(greycat, graph, (out, made), tmp_path, size=4000000, redo_keys=True)
        assert greycat.call("load_api::stats", [graph])["values_indexed"] is True
    else:
        assert outcome["slice"] == values and progress["adopting"] == stamp
    fresh(greycat, graph)
