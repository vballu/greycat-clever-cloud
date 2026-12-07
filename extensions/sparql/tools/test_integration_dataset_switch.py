"""Switching sorted sets, end to end, against a real local GreyCat. A graph bound to another sorted set does not move
to a set of other data without a proof, a word index is not rebuilt from a file foreign to the manifest, an adoption in
any order never binds it to a wrong set, and a write at the same instant as the end of the proof never leaves a proved
graph that differs. No real data."""
import io
import json
import random

import pytest

import bulk_load
import common
import bulk_sort
from test_bulk_sort_manifest_and_settings import FakeS3
from test_integration_out_of_order_runs import DATA, rows, sort, whole, words_found, written
from test_integration_loading import CutAfter, fresh, greycat, holding, load  # noqa: F401

# the same counts as DATA, one value corrected
OTHER = DATA.replace(b'"Lyon la belle"@fr', b'"Lugdunum la belle"@fr')
# the stamp of another sorted set of the same data: a graph bound to it is proved before anything else
ELSEWHERE = 4242


def final_verdict(greycat, graph, manifest, words):
    """What the loader says at its end (bulk_load.main): the gaps it sees, and its closing message."""
    stats = greycat.call("load_api::stats", [graph])
    gaps, compared, skipped = bulk_load.comparison(greycat.call("bulk_api::bulk_progress", [graph]), manifest, words)
    gaps = bulk_load.check(stats, manifest, words) + gaps
    return gaps, bulk_load.final_message(0, compared, skipped, words)


def test_a_graph_bound_to_another_set_is_not_moved_to_a_set_of_other_data(greycat, tmp_path_factory, tmp_path):
    """A graph bound to another sorted set. A sorted set of other data with the same counts (one value corrected) must
    not bind it without a proof: otherwise the word index would be loaded from it, the graph's value would no longer
    be found by its words, and the loader would say nothing."""
    a = sort(tmp_path_factory, DATA)
    b = sort(tmp_path_factory, OTHER)
    graph = "ds_restamp"
    fresh(greycat, graph)
    load(greycat, graph, a, tmp_path, stamp=ELSEWHERE)
    assert rows(greycat, graph, "<e:Lyon>", "<e:label>", None) == [("<e:Lyon>", "<e:label>", '"Lyon la belle"@fr')]
    refused = None
    try:
        load(greycat, graph, b, tmp_path, words=True)
    except Exception as e:  # noqa: BLE001
        refused = e
    print("refusal:", refused)
    if refused is None:
        gaps, text = final_verdict(greycat, graph, b[1], True)
        print("gaps seen:", gaps, "; message:", text)
        print("'lyon' by its words:", words_found(greycat, graph, "lyon", "fr"),
              "; 'lugdunum':", words_found(greycat, graph, "lugdunum", "fr"),
              "; stored value:", rows(greycat, graph, "<e:Lyon>", "<e:label>", None))
        assert "e:Lyon" in words_found(greycat, graph, "lyon", "fr"), "the graph took the word index of another set"


def test_words_resorted_from_a_values_file_that_is_not_the_one_of_the_manifest(greycat, tmp_path_factory, tmp_path, monkeypatch):
    """The documented procedure for the word index ("sort again with SORT_WORDS_ONLY=1, then reload") on a Cellar whose
    values.gz is no longer the manifest's (sort redone in the same place, cut on the way).
    SORT_WORDS_ONLY checks that values.gz before building words.gz from it: the loader checks only words.gz."""
    out, manifest = sort(tmp_path_factory, DATA, words=False)
    other, _ = sort(tmp_path_factory, OTHER, words=False)
    graph = "ds_word_sort"
    fresh(greycat, graph)
    load(greycat, graph, (out, manifest), tmp_path)
    # the Cellar: the loaded set, except values.gz, written by another sort cut before its manifest
    bucket = {f"sort/{p.name}": p.read_bytes() for p in out.iterdir()}
    bucket["sort/manifest.json"] = json.dumps(manifest).encode()
    bucket["sort/values.gz"] = (other / "values.gz").read_bytes()
    s3 = FakeS3(bucket)
    monkeypatch.setattr(common, "s3_client", lambda: s3)
    monkeypatch.setenv("SORTED_SET_PREFIX", "sort")
    monkeypatch.setenv("WORK_DIR", str(tmp_path / "w"))
    monkeypatch.setenv("SORT_WORDS_ONLY", "1")
    refused = None
    try:
        # (the refusal comes from the sort itself: it is called inside the block that expects a refusal)
        bulk_sort.main()
        folder = tmp_path / "cellar"
        folder.mkdir()
        for key, body in s3.files.items():
            (folder / key.split("/", 1)[1]).write_bytes(body)
        resorted = json.loads(s3.files["sort/manifest.json"])
        load(greycat, graph, (folder, resorted), tmp_path, words=True)
    except Exception as e:  # noqa: BLE001
        refused = e
    print("refusal:", refused)
    if refused is None:
        gaps, text = final_verdict(greycat, graph, resorted, True)
        print("gaps seen:", gaps, "; message:", text)
        print("'lyon' by its words:", words_found(greycat, graph, "lyon", "fr"),
              "; stored value:", rows(greycat, graph, "<e:Lyon>", "<e:label>", None))
        assert "e:Lyon" in words_found(greycat, graph, "lyon", "fr"), "word index built from other values than the graph's"


def elsewhere(manifest):
    """The manifest of the same set as another sort made it: its value index built with another key and its word index
    with another word splitting, which RELOAD_VALUE_KEYS and RELOAD_WORDS build again."""
    return {**manifest, "value_key": manifest["value_key"] + 1, "word_split": manifest.get("word_split", 0) + 1}


X_VALUE = '<e:Paris> <e:label> "Paname la belle"@fr .'
X_LINK = "<e:Lyon> <e:type> <e:City> ."
T_VALUE = '<e:Paris> <e:label> "Paris"@fr .'
T_LINK = "<e:Nantes> <e:country> <e:France> ."


@pytest.fixture(scope="module")
def both(tmp_path_factory):
    return sort(tmp_path_factory, DATA), sort(tmp_path_factory, OTHER)


# The long test of the module sits in a class: pytest-xdist (--dist loadscope, scripts/verify.sh) makes it a unit of its
# own, which may run on another process than the rest of the module, where the GreyCat of the module is started again,
# or on the same one. Each case loads its own graph. In the module, its 30 cases take about 93 s on GreyCat 8.4.666 and
# a 16-core Linux x86_64 runner.
class TestAdoptionInAnyOrder:
    @pytest.mark.parametrize("seed", range(30))
    def test_adoption_in_any_order_never_binds_a_wrong_set_nor_leaves_a_wrong_index(self, greycat, both, tmp_path, seed):
        adoption_in_any_order(greycat, both, tmp_path, seed)


def adoption_in_any_order(greycat, both, tmp_path, seed):
    """A graph bound to another sorted set, its indexes built another way, then launches drawn at random: writes one by one, an adoption
    proof cut after any number of slices, slices of various sizes, RELOAD_VALUE_KEYS and RELOAD_WORDS, and launches with
    another set with the same counts, which must all be refused.
    At the end, the graph is put back as its sorted set, reloaded, and read again in full."""
    files, other = both
    rng = random.Random(4000 + seed)
    graph = f"ds_adopt_{seed}"
    fresh(greycat, graph)
    load(greycat, graph, (files[0], elsewhere(files[1])), tmp_path, stamp=ELSEWHERE)
    assert greycat.call("bulk_api::bulk_progress", [graph])["sort"] == ELSEWHERE
    held = {X_VALUE: False, X_LINK: False, T_VALUE: True, T_LINK: True}
    variant, story = 0, []
    out, manifest = files
    for _ in range(rng.randint(2, 8)):
        roll = rng.random()
        if roll < 0.35:
            line = rng.choice(list(held))
            fn = "load_api::remove_triples" if held[line] else "load_api::ingest"
            written(greycat, fn, [graph, [line]])
            held[line] = not held[line]
            story.append((fn.split("::")[1], line))
        elif roll < 0.5:
            try:
                load(greycat, graph, other, tmp_path, words=rng.random() < 0.5, redo_keys=rng.random() < 0.5,
                     size=rng.choice([1, 2, 5]), cut_after=rng.choice([None, 1, 3]))
                story.append("other set: accepted")
                pytest.fail(f"another set with the same counts was accepted: {story}")
            except CutAfter:
                story.append("other set: cut")
            except Exception as e:  # noqa: BLE001
                story.append(f"other set: refused ({type(e).__name__})")
        else:
            if rng.random() < 0.4:
                variant += 1
            m = {**manifest, "value_key": 1 + variant, "word_split": manifest["word_split"] + variant}
            settings = {"words": rng.random() < 0.5, "redo_keys": rng.random() < 0.5, "redo_words": rng.random() < 0.5,
                        "size": rng.choice([1, 2, 3, 100]), "cut_after": rng.choice([None, None, 0, 1, 2, 5, 9])}
            story.append((variant, settings))
            try:
                load(greycat, graph, (out, m), tmp_path, **settings)
                # the loader said nothing: what it loaded must be right, for whatever does not differ from the set
                if all(held[line] == start for line, start in ((X_VALUE, False), (X_LINK, False), (T_VALUE, True), (T_LINK, True))):
                    # the loader reports the gaps to the manifest itself (bulk_load.main): only the data counts here,
                    # so the lookups of `whole` (an IRI follows the index name), not the gaps such as "value index key"
                    complete = greycat.call("bulk_api::bulk_progress", [graph])["words_finished"]
                    problems = [p for p in whole(greycat, graph, (out, m))
                                if p.startswith(("triples", "value index <", "predicate index <")) or (complete and p.startswith("words:"))]
                    assert problems == [], story
            except CutAfter:
                story.append("cut")
            except AssertionError:
                raise
            except Exception as e:  # noqa: BLE001
                story.append(f"refused: {type(e).__name__}")
    for line, start in ((X_VALUE, False), (X_LINK, False), (T_VALUE, True), (T_LINK, True)):
        if held[line] != start:
            written(greycat, "load_api::remove_triples" if held[line] else "load_api::ingest", [graph, [line]])
    written(greycat, "load_api::tidy", [graph])
    variant += 1
    m = {**manifest, "value_key": 1 + variant, "word_split": manifest["word_split"] + variant}
    try:
        load(greycat, graph, (out, m), tmp_path, words=True, redo_keys=True, redo_words=True)
    except Exception as e:  # noqa: BLE001, a graph changed for good refuses the emptying: that is right
        story.append(f"last launch refused: {e}")
        print(story)
        assert rows(greycat, graph, None, "<e:label>", '"Lyon la belle"@fr') == [("<e:Lyon>", "<e:label>", '"Lyon la belle"@fr')]
        return
    problems = [p for p in whole(greycat, graph, (out, m)) if not p.startswith("pass ")]
    assert problems == [], story
    written(greycat, "load_api::ingest", [graph, [X_VALUE]])
    assert rows(greycat, graph, None, "<e:label>", '"Paname la belle"@fr') == [("<e:Paris>", "<e:label>", '"Paname la belle"@fr')], story


# the same addresses and the same values as DATA, one link whose object changes: same counts
LINKS_OTHER = DATA.replace(b"<e:Nantes> <e:country> <e:France> .", b"<e:Nantes> <e:country> <e:City> .")


def test_a_proof_that_ignores_links_does_not_resume_a_load_from_another_set(greycat, tmp_path_factory, tmp_path):
    """The adoption proof compares addresses, values and links. A graph bound to another sorted set, with the pass
    counts, cut during the link pass: the proof must not pass with a set that differs only by one link, nor the link
    pass resume from it."""
    a = sort(tmp_path_factory, DATA, words=False)
    b = sort(tmp_path_factory, LINKS_OTHER, words=False)
    graph = "ds_link_proof"
    fresh(greycat, graph)
    written = []

    def record(row):
        if row["pass"] == "links" and sum(1 for r in written if r["pass"] == "links") == 2:
            raise CutAfter
        written.append(row)

    with pytest.raises(CutAfter):
        bulk_load.load(greycat, graph, lambda f: __import__("contextlib").nullcontext(a[0] / f), [], record, tmp_path,
                       a[1], size=1, log=lambda _: None, stamp=ELSEWHERE)
    progress = greycat.call("bulk_api::bulk_progress", [graph])
    print("graph cut:", {k: progress[k] for k in ("links", "stamped", "finished")})
    refused = None
    try:
        load(greycat, graph, b, tmp_path, size=1)
    except Exception as e:  # noqa: BLE001
        refused = e
    if refused is not None:
        # (Refused, the load stays in progress and the graph cannot be read yet: it is not read back here. It resumes
        # from its own set, and can then be read in full.)
        print("refusal:", refused)
        assert greycat.call("bulk_api::bulk_progress", [graph])["sort"] == ELSEWHERE
        load(greycat, graph, a, tmp_path, size=1)
        assert rows(greycat, graph, None, None, None) == sorted(tuple(x.decode() for x in t) for t in bulk_sort.triples(io.BytesIO(DATA)))
        return
    got = rows(greycat, graph, None, None, None)
    want = [sorted(tuple(x.decode() for x in t) for t in bulk_sort.triples(io.BytesIO(nt))) for nt in (DATA, LINKS_OTHER)]
    # every link reads the same from its subject and from its object
    by_object = sorted({r for o in ("<e:France>", "<e:City>", "<e:Paris>", "<e:Country>") for r in rows(greycat, graph, None, None, o)})
    from_subject = sorted(r for r in got if not r[2].startswith('"'))
    assert got in want and by_object == from_subject, "graph made of two sorted sets"


def test_a_graph_bound_to_another_set_keeps_a_right_value_index(greycat, tmp_path_factory, tmp_path):
    """The same path as `test_a_graph_bound_to_another_set_is_not_moved_to_a_set_of_other_data`, through the value
    index: RELOAD_VALUE_KEYS for a value index keyed differently from `keys.gz` would reload the index from the other
    set."""
    a = sort(tmp_path_factory, DATA)
    b = sort(tmp_path_factory, OTHER)
    graph = "ds_restamp_keys"
    fresh(greycat, graph)
    load(greycat, graph, a, tmp_path, stamp=ELSEWHERE)
    other = (b[0], {**b[1], "value_key": 2})
    refused = None
    try:
        load(greycat, graph, other, tmp_path, redo_keys=True)
    except Exception as e:  # noqa: BLE001
        refused = e
    print("refusal:", refused)
    if refused is None:
        gaps, text = final_verdict(greycat, graph, other[1], False)
        found = rows(greycat, graph, None, "<e:label>", '"Lyon la belle"@fr')
        print("gaps seen:", gaps, "; message:", text, "; 'Lyon la belle' by its value:", found,
              "; 'Lugdunum la belle':", rows(greycat, graph, None, "<e:label>", '"Lugdunum la belle"@fr'))
        assert found == [("<e:Lyon>", "<e:label>", '"Lyon la belle"@fr')], "a value of the graph cannot be found by its value"


# --- from a live graph to a proved graph, writes during the proof ----------------------------------------------------

def cellar(out, manifest):
    bucket = {f"sort/{p.name}": p.read_bytes() for p in out.iterdir() if p.name != "manifest.json"}
    bucket["sort/manifest.json"] = json.dumps(manifest).encode()
    return FakeS3(bucket)


def run_sort(monkeypatch, tmp_path, s3, **modes):
    monkeypatch.setattr(common, "s3_client", lambda: s3)
    monkeypatch.setenv("SORTED_SET_PREFIX", "sort")
    monkeypatch.setenv("WORK_DIR", str(tmp_path / "sort_work"))
    for name in ("SORT_WORDS_ONLY", "SORT_INDEXES_ONLY", "SORT_DICTIONARY_ONLY"):
        monkeypatch.delenv(name, raising=False)
    for name, value in modes.items():
        monkeypatch.setenv(name, value)
    bulk_sort.main()
    return json.loads(s3.files["sort/manifest.json"])


def folder_of(s3, tmp_path, name):
    folder = tmp_path / name
    folder.mkdir()
    for key, body in s3.files.items():
        (folder / key.split("/", 1)[1]).write_bytes(body)
    return folder


def test_a_graph_bound_to_another_set_gets_its_words_sorted_and_loaded_again(greycat, tmp_path_factory, tmp_path, monkeypatch):
    """A live graph bound to another sorted set, from a set sorted without its word index. SORT_WORDS_ONLY, then the
    loader with RELOAD_WORDS: adoption proof (addresses, values, links), emptying, reload."""
    out, made = sort(tmp_path_factory, DATA, words=False)
    graph = "ds_service"
    fresh(greycat, graph)
    load(greycat, graph, (out, made), tmp_path, stamp=ELSEWHERE)
    # a SPARQL write undone since: the graph holds its sorted set again
    greycat.call("load_api::ingest", [graph, [X_VALUE]])
    greycat.call("load_api::remove_triples", [graph, [X_VALUE]])
    s3 = cellar(out, made)
    resorted = run_sort(monkeypatch, tmp_path, s3, SORT_WORDS_ONLY="1")
    assert "words.gz" in resorted["hashes"]
    folder = folder_of(s3, tmp_path, "cellar")
    logs = []
    stats, written = load(greycat, graph, (folder, resorted), tmp_path, redo_words=True, log=logs.append)
    assert {r["pass"] for r in written} == {"terms_proof", "values_proof", "links_proof", "words"}
    assert any("bound to this sorted set after comparing" in line for line in logs)
    assert stats["words_indexed"] is True and words_found(greycat, graph, "belle", "fr") == ["e:Lyon", "e:Nantes"]
    progress = greycat.call("bulk_api::bulk_progress", [graph])
    assert progress["sort"] == bulk_load.stamp_of(resorted) and progress["words"] == resorted["words"]
    # launched again with the setting left in place: nothing is proved or emptied again
    _, written = load(greycat, graph, (folder, resorted), tmp_path, redo_words=True)
    assert written == []
    fresh(greycat, graph)


@pytest.mark.parametrize("round_", range(12))
def test_a_write_at_the_same_instant_as_the_end_of_the_proof_never_leaves_a_proved_graph_that_differs(
        greycat, both, tmp_path, round_):
    """A SPARQL write sent at the same time as `bulk_adopt`, which runs under the hold of its launch. Merged, two
    transactions that remove the same key would let the proof succeed although the graph had just changed, and wipe
    the list of its changes with it. Each writes a number of its own under one key: one of the two is refused. What
    must stay true: a bound graph that differs from its set knows it, and refuses to have its indexes emptied."""
    import threading
    import urllib.error
    files, _ = both
    out, manifest = files
    graph = f"ds_instant_{round_}"
    fresh(greycat, graph)
    load(greycat, graph, files, tmp_path, stamp=ELSEWHERE)
    stamp = bulk_load.stamp_of(manifest)
    client = holding(greycat, graph, stamp)
    # the whole proof, except its end
    for name, file, fn, cut in (("t", "terms.gz", "bulk_api::bulk_adopt_terms", bulk_load.slices),
                                ("v", "values.gz", "bulk_api::bulk_adopt_values", bulk_load.subject_slices),
                                ("l", "links.gz", "bulk_api::bulk_adopt_links", bulk_load.subject_slices)):
        send = bulk_load.sender(client, graph, name, fn, tmp_path, extra=(stamp,))
        bulk_load.load_pass(name, bulk_sort.read_gz(out / file), send, [], lambda row: None, size=1000, held=0, cut=cut)
    outcome = {}

    def adopt():
        try:
            outcome["adopt"] = client.call("bulk_api::bulk_adopt", [graph, manifest["addresses"], manifest["values"], manifest["links"], 0, stamp], 60)
        except urllib.error.HTTPError as e:
            outcome["adopt"] = e

    def write():
        try:
            outcome["write"] = greycat.call("load_api::ingest", [graph, [X_VALUE]], 60)["added"]
        except urllib.error.HTTPError as e:
            outcome["write"] = e

    threads = [threading.Thread(target=fn) for fn in ((adopt, write) if round_ % 2 else (write, adopt))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    bound = greycat.call("bulk_api::bulk_progress", [graph])["sort"] == stamp
    differs = rows(greycat, graph, "<e:Paris>", "<e:label>", '"Paname la belle"@fr') != []
    if bound and differs:
        # the proof succeeded, then the write went through: the graph knows it differs from its set
        with pytest.raises(urllib.error.HTTPError):
            client.call("bulk_api::bulk_reset_value_keys", [graph, stamp], 60)
    assert bound or isinstance(outcome["adopt"], Exception), outcome
    assert rows(greycat, graph, None, "<e:label>", '"Lyon la belle"@fr') != []
    fresh(greycat, graph)
