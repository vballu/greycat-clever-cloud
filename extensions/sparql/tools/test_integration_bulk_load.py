"""End-to-end bulk load against a real local GreyCat: the real loader and the real verification tool.

- Concurrent slices on passes other than the values.
- A graph bound to another sorted set refuses a set of other data, an interrupted proof resumes, RELOAD_VALUE_KEYS and RELOAD_WORDS
  empty the index only once, the end of a load only declares complete what is held, and each value is found again by
  its words.
Same conditions as test_integration_loading.py: GreyCat in ../server/bin, port 8080 free. Fabricated sets.
"""
import contextlib
import io
import threading
import urllib.error

import pytest

import bulk_load
import common
import bulk_sort
import verify
from test_integration_loading import EXPECTED, NT, fresh, greycat, holding, load, opener, sorted_files, triples_of  # noqa: F401


# the stamp of the sorted set these test graphs are bound to before they receive a pass
STAMP = 7
# the stamp of another sorted set of the same data: a graph bound to it is proved before anything else
ELSEWHERE = 4242


def put(greycat, tmp_path, name, content):
    local = tmp_path / name
    local.write_bytes(content)
    with open(local, "rb") as f:
        return greycat.put_file(f"import/slices_{name}", f, size=local.stat().st_size)


def together(client, fn, graph, paths, before):
    outcomes = {}

    def send(path):
        try:
            outcomes[path] = client.call(fn, [graph, path, before, STAMP], 120)["lines"]
        except OSError as e:
            outcomes[path] = e
    threads = [threading.Thread(target=send, args=(p,)) for p in paths]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return outcomes


@pytest.mark.parametrize("round_", range(3))
def test_two_term_slices_at_the_same_instant_number_the_terms_once(greycat, tmp_path, round_):
    half, graph = 100_000, f"slices_terms_{round_}"
    fresh(greycat, graph)
    client = holding(greycat, graph, STAMP)
    client.call("bulk_api::bulk_stamp", [graph, STAMP], 60)
    first = put(greycat, tmp_path, f"t0_{round_}", b"<e:p>\n")
    assert client.call("bulk_api::bulk_terms", [graph, first, 0, STAMP], 120)["lines"] == 1
    paths = [put(greycat, tmp_path, f"t{k}_{round_}", b"".join(b"<e:s%d_%07d>\n" % (k, i) for i in range(half))) for k in (1, 2)]
    outcomes = together(client, "bulk_api::bulk_terms", graph, paths, 1)
    written = [o for o in outcomes.values() if o == half]
    assert len(written) == 1, outcomes
    progress = greycat.call("bulk_api::bulk_progress", [graph])
    assert progress["terms"] == half + 1
    fresh(greycat, graph)


@pytest.mark.parametrize("round_", range(3))
def test_two_word_slices_at_the_same_instant_are_not_both_written(greycat, tmp_path, round_):
    half, graph = 50_000, f"slices_words_{round_}"
    fresh(greycat, graph)
    client = holding(greycat, graph, STAMP)
    terms = b"".join(b"<e:s%07d>\n" % i for i in range(2 * half))
    client.call("bulk_api::bulk_stamp", [graph, STAMP], 60)
    assert client.call("bulk_api::bulk_terms", [graph, put(greycat, tmp_path, f"wt_{round_}", terms), 0, STAMP], 120)["lines"] == 2 * half
    paths = [put(greycat, tmp_path, f"w{k}_{round_}", b"".join(b"%d\t%d\n" % (1000 + i, k * half + i) for i in range(half))) for k in (0, 1)]
    outcomes = together(client, "bulk_api::bulk_words", graph, paths, 0)
    assert len([o for o in outcomes.values() if o == half]) == 1, outcomes
    assert greycat.call("bulk_api::bulk_progress", [graph])["words"] == half
    fresh(greycat, graph)


# --- sorted sets, proofs and reloads, end to end ---------------------------------------------------------------

def sort_set(nt, tmp_path_factory, name):
    out, work = tmp_path_factory.mktemp(name), tmp_path_factory.mktemp(f"{name}_work")
    manifest = bulk_sort.sort_all(bulk_sort.triples(io.BytesIO(nt)), out, work, log=lambda _: None)
    bulk_sort.words_into(manifest, out / "values.gz", out / "words.gz", work)
    return out, manifest


@pytest.fixture(scope="module")
def other_files(tmp_path_factory):
    """Another dataset, with the same counts as the first: Lyon becomes Brest there. Its addresses are not numbered
    the same way (Brest comes before City)."""
    return sort_set(NT.replace(b"Lyon", b"Brest"), tmp_path_factory, "other")


@pytest.fixture(scope="module")
def other_values(tmp_path_factory):
    """A set with the same addresses and the same counts as the first, where one value differs: "Paris"@fr becomes
    "Paname"@fr there."""
    return sort_set(NT.replace(b'"Paris"@fr', b'"Paname"@fr'), tmp_path_factory, "other_values")


def load_elsewhere(greycat, graph, sorted_files, tmp_path):
    """Loads a graph from its sorted set, bound to another sorted set (`ELSEWHERE`), its value index made with another
    key: the loader proves it before anything else, and RELOAD_VALUE_KEYS loads the value index again."""
    out, manifest = sorted_files
    fresh(greycat, graph)
    load(greycat, graph, (out, {**manifest, "value_key": manifest["value_key"] + 1}), tmp_path, stamp=ELSEWHERE)
    progress = greycat.call("bulk_api::bulk_progress", [graph])
    assert progress["finished"] and progress["sort"] == ELSEWHERE


def by_value(greycat, graph, value):
    return [r["s"] for r in greycat.call("sparql_api::match", [graph, None, "<e:label>", value, 0, 10])["rows"]]


def by_word(greycat, graph, word):
    return [r["s"] for r in greycat.call("sparql_api::scan", [graph, None, "<urn:greycat:words>", f'"{word}"', None, 10])["rows"]]


def test_a_graph_bound_to_another_set_refuses_a_set_of_other_data_before_anything_is_emptied(
        greycat, sorted_files, other_files, other_values, tmp_path):
    """The graph is bound to another sorted set. RELOAD_VALUE_KEYS is run from the sorted set of other data, with the
    same counts. The graph must not take that stamp, nor see its value index emptied and then reloaded with the other
    sort's numbers. A set with the same addresses and other values must not pass the proof. The loader is refused at
    the proof, on the addresses or on the values, and the value index is not touched."""
    graph, mine = "slices_elsewhere", sorted_files
    load_elsewhere(greycat, graph, sorted_files, tmp_path)
    counts = ("addresses", "values", "links", "keys", "predicate_pairs")
    assert [other_files[1][k] for k in counts] == [mine[1][k] for k in counts] == [other_values[1][k] for k in counts]
    assert other_values[1]["hashes"]["terms.gz"] == mine[1]["hashes"]["terms.gz"]
    for other, where in ((other_files, "term number"), (other_values, "does not hold the value")):
        with pytest.raises(common.TaskError, match=where):
            load(greycat, graph, other, tmp_path, redo_keys=True, redo_words=True)
        progress = greycat.call("bulk_api::bulk_progress", [graph])
        assert progress["finished"] and progress["sort"] == ELSEWHERE and progress["value_keys"] == mine[1]["keys"]
        assert by_value(greycat, graph, '"Paris"@fr') == ["<e:Paris>"]
    # GreyCat does not bind the graph on trust either, nor empty an index for another sorted set
    client = holding(greycat, graph, 424242)
    for fn, args in (("bulk_api::bulk_stamp", [graph, 424242]), ("bulk_api::bulk_reset_value_keys", [graph, 424242]),
                     ("bulk_api::bulk_reset_words", [graph, 424242]),
                     ("bulk_api::bulk_adopt", [graph, mine[1]["addresses"], mine[1]["values"], mine[1]["links"], 0, 424242])):
        with pytest.raises(urllib.error.HTTPError):
            client.call(fn, args, 60)
    assert greycat.call("bulk_api::bulk_release", [graph, 424242, 1]) is True
    assert by_value(greycat, graph, '"Paris"@fr') == ["<e:Paris>"]
    # its own sorted set: bound after comparing everything, index emptied, reloaded, declared complete.
    # The proof goes out in slices of 2 lines, cut between two subjects for the values.
    logs, rows = [], []
    stats, written = load(greycat, graph, mine, tmp_path, rows=rows, redo_keys=True, log=logs.append, size=2)
    assert any("bound to this sorted set after comparing 10 addresses, 5 values and 8 links" in line for line in logs)
    assert {r["pass"] for r in written} == {"terms_proof", "values_proof", "links_proof", "keys"}
    assert len([r for r in written if r["pass"] == "terms_proof"]) == 5
    assert bulk_load.check(stats, mine[1]) == [] and bulk_load.check_passes(greycat.call("bulk_api::bulk_progress", [graph]), mine[1]) == []
    assert by_value(greycat, graph, '"Paris"@fr') == ["<e:Paris>"]
    assert triples_of(greycat, graph) == EXPECTED
    # once bound, any other set goes through the same proof, and is refused there
    for other in (other_files, other_values):
        with pytest.raises(common.TaskError, match="not the sorted set it was loaded from"):
            load(greycat, graph, other, tmp_path, redo_keys=True)
    assert greycat.call("bulk_api::bulk_progress", [graph])["sort"] == bulk_load.stamp_of(mine[1])
    assert by_value(greycat, graph, '"Paris"@fr') == ["<e:Paris>"]
    fresh(greycat, graph)


def test_an_interrupted_proof_resumes_and_an_edit_cancels_it(greycat, sorted_files, tmp_path):
    """The proof is as long as a load pass. Interrupted, it resumes where GreyCat stands.
    A triple added or removed in the meantime cancels it: it starts again from the first address."""
    from test_integration_loading import CutAfter
    graph, manifest = "slices_proof", sorted_files[1]
    load_elsewhere(greycat, graph, sorted_files, tmp_path)
    with pytest.raises(CutAfter):
        load(greycat, graph, sorted_files, tmp_path, size=3, cut_after=2)
    progress = greycat.call("bulk_api::bulk_progress", [graph])
    assert (progress["adopting"], progress["adopt_terms"], progress["sort"]) == (bulk_load.stamp_of(manifest), 9, ELSEWHERE)
    _, written = load(greycat, graph, sorted_files, tmp_path, size=3)
    assert [int(r["lines"]) for r in written if r["pass"] == "terms_proof"] == [1]
    assert greycat.call("bulk_api::bulk_progress", [graph])["sort"] == bulk_load.stamp_of(manifest)
    # again, with an edit of the graph in the middle of the proof
    load_elsewhere(greycat, graph, sorted_files, tmp_path)
    with pytest.raises(CutAfter):
        load(greycat, graph, sorted_files, tmp_path, size=3, cut_after=2)
    greycat.call("load_api::ingest", [graph, ['<e:Paris> <e:label> "Paname"@fr .']])
    assert greycat.call("bulk_api::bulk_progress", [graph])["adopting"] == 0
    # the graph is no longer that of the sorted set: the loader sees it from its counts, before sending the proof
    with pytest.raises(bulk_load.Stop, match="does not match this sorted set"):
        load(greycat, graph, sorted_files, tmp_path, size=3)
    assert greycat.call("bulk_api::bulk_progress", [graph])["sort"] == ELSEWHERE
    greycat.call("load_api::remove_triples", [graph, ['<e:Paris> <e:label> "Paname"@fr .']])
    _, written = load(greycat, graph, sorted_files, tmp_path, size=3)
    assert sum(int(r["lines"]) for r in written if r["pass"] == "terms_proof") == manifest["addresses"]
    assert greycat.call("bulk_api::bulk_progress", [graph])["sort"] == bulk_load.stamp_of(manifest)
    fresh(greycat, graph)


def test_a_setting_left_on_empties_the_index_only_once(greycat, sorted_files, tmp_path):
    """RELOAD_VALUE_KEYS and RELOAD_WORDS left at 1 do not empty the index on every run: only once."""
    graph = "slices_redo"
    fresh(greycat, graph)
    load(greycat, graph, sorted_files, tmp_path, words=True)
    # the load told GreyCat how its indexes are built: nothing to rebuild
    logs = []
    _, written = load(greycat, graph, sorted_files, tmp_path, redo_keys=True, redo_words=True, log=logs.append)
    assert written == [] and sum("nothing is emptied" in line for line in logs) == 2
    # a words.gz split differently: the word index is rebuilt once, not twice
    changed = (sorted_files[0], {**sorted_files[1], "word_split": sorted_files[1]["word_split"] + 1})
    _, written = load(greycat, graph, changed, tmp_path, redo_keys=True, redo_words=True)
    assert {r["pass"] for r in written} == {"words"}
    _, written = load(greycat, graph, changed, tmp_path, redo_keys=True, redo_words=True)
    assert written == []
    assert by_word(greycat, graph, "nantes") == ["<e:Nantes>"] and by_value(greycat, graph, '"Paris"@fr') == ["<e:Paris>"]
    fresh(greycat, graph)


def test_reload_words_without_load_words_reloads_the_index(greycat, sorted_files, tmp_path):
    """RELOAD_WORDS=1 without LOAD_WORDS=1 empties the word index and reloads it."""
    graph = "slices_redo_words"
    load_elsewhere(greycat, graph, sorted_files, tmp_path)
    stats, written = load(greycat, graph, sorted_files, tmp_path, redo_words=True)
    assert {r["pass"] for r in written} == {"terms_proof", "values_proof", "links_proof", "words"} and stats["words_indexed"] is True
    assert by_word(greycat, graph, "nantes") == ["<e:Nantes>"]
    progress = greycat.call("bulk_api::bulk_progress", [graph])
    assert progress["words"] == sorted_files[1]["words"] and progress["words_made"] == sorted_files[1]["word_split"]
    fresh(greycat, graph)


def test_greycat_declares_nothing_complete_that_does_not_hold_what_was_announced(greycat, sorted_files, tmp_path):
    """bulk_finish does not declare complete an index whose passes wrote nothing, and bulk_words_finish only declares
    the word index complete if it holds what was announced."""
    from test_integration_loading import CutAfter
    graph, manifest = "slices_end", sorted_files[1]
    stamp = bulk_load.stamp_of(manifest)
    fresh(greycat, graph)
    with pytest.raises(CutAfter):
        # interrupted during the incoming links: neither index is written
        load(greycat, graph, sorted_files, tmp_path, rows=[], cut_after=10)
    assert greycat.call("bulk_api::bulk_progress", [graph])["predicates"] == 0
    client = holding(greycat, graph, stamp)
    with pytest.raises(urllib.error.HTTPError):
        client.call("bulk_api::bulk_finish", [graph, stamp], 60)
    assert greycat.call("bulk_api::bulk_progress", [graph])["finished"] is False
    assert greycat.call("bulk_api::bulk_release", [graph, stamp, 1]) is True
    stats, _ = load(greycat, graph, sorted_files, tmp_path, rows=[])
    assert bulk_load.check(stats, manifest) == []
    # the word index: nothing written, then only part of what the manifest announces
    client = holding(greycat, graph, stamp)
    with pytest.raises(urllib.error.HTTPError):
        client.call("bulk_api::bulk_words_finish", [graph, stamp], 60)
    client.call("bulk_api::bulk_expect", [graph, stamp, "words", manifest["words"], manifest["word_split"]], 60)
    first = list(bulk_sort.read_gz(sorted_files[0] / "words.gz"))[:2]
    assert bulk_load.sender(client, graph, "words", "bulk_api::bulk_words", tmp_path, extra=(stamp,))(0, iter(first), 0) == 2
    with pytest.raises(urllib.error.HTTPError):
        client.call("bulk_api::bulk_words_finish", [graph, stamp], 60)
    assert greycat.call("load_api::stats", [graph])["words_indexed"] is False
    assert greycat.call("bulk_api::bulk_release", [graph, stamp, 1]) is True
    # the loader resumes the pass where it stands and finishes it
    stats, written = load(greycat, graph, sorted_files, tmp_path, rows=[], words=True)
    assert sum(int(r["lines"]) for r in written) == manifest["words"] - 2
    assert bulk_load.check(stats, manifest, words=True) == []
    gaps, compared, skipped = bulk_load.comparison(greycat.call("bulk_api::bulk_progress", [graph]), manifest, words=True)
    assert (gaps, skipped) == ([], []) and compared[-1] == "words (word index splitting)"
    fresh(greycat, graph)


NT_WORDS = """<e:film> <e:label> "Il"@it .
<e:film> <e:label> "Il nome della rosa"@it .
<e:band> <e:label> "The Who" .
<e:verb> <e:label> "Il est" .
<e:greek> <e:label> "xͅy ᾳ" .
<e:arabic> <e:label> "a؀b مُحَمَّد"@ar .
<e:hangul> <e:label> "aㅤb 한국어"@ko .
<e:recent> <e:label> "a₝b ᫞ x"@fr .
<e:recent> <e:type> <e:Thing> .
""".encode()


def test_every_bulk_loaded_value_is_found_by_its_own_words(greycat, tmp_path_factory, tmp_path):
    """End to end: values whose words the sort could split differently from GreyCat (Greek iota subscript, Arabic
    number sign, Hangul filler, recent characters), and values made of another language's stop words. The real sort,
    the real loader, then the probing of the real verification tool: none is missing."""
    graph, files = "slices_word_values", sort_set(NT_WORDS, tmp_path_factory, "words")
    fresh(greycat, graph)
    stats, _ = load(greycat, graph, files, tmp_path, words=True)
    assert bulk_load.check(stats, files[1], words=True) == []
    with contextlib.closing(io.BytesIO(NT_WORDS)) as source:
        sample = list(verify.source_triples(source, ""))
    probed, absent, skipped = verify.by_words(sample, graph, lambda g, s, w, lang: verify.holds_words(greycat, g, s, w, lang))
    assert absent == []
    # "Il est", without a language: filed under two French stop words, which no question without a language keeps
    assert (probed, skipped) == (7, 1)
    # a question without a language does not find "Il"@it; with its language, it does
    assert verify.holds_words(greycat, graph, "<e:film>", ["il"]) is False
    assert verify.holds_words(greycat, graph, "<e:film>", ["il"], "it") is True
    fresh(greycat, graph)


def test_a_new_graph_asked_for_with_its_words_is_loaded_with_them_in_one_run(greycat, sorted_files, tmp_path):
    """A new graph reports its word index as "complete" as long as it has received no address. The loader reads the
    state of the word index again after the other passes: decided before them, with LOAD_WORDS=1 on a new graph, the
    word pass would not be sent, and the load would end on a difference."""
    graph = "slices_new_words"
    fresh(greycat, graph)
    stats, written = load(greycat, graph, sorted_files, tmp_path, words=True)
    assert "words" in {r["pass"] for r in written} and stats["words_indexed"] is True
    assert bulk_load.check(stats, sorted_files[1], words=True) == []
    assert bulk_load.comparison(greycat.call("bulk_api::bulk_progress", [graph]), sorted_files[1], words=True)[::2] == ([], [])
    assert by_word(greycat, graph, "nantes") == ["<e:Nantes>"]
    fresh(greycat, graph)
