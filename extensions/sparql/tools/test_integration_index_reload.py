"""Reloading the indexes of a live graph, end to end, against a real local GreyCat (free port).
RELOAD_VALUE_KEYS succeeds on a graph that keeps an address from an undone write, the words reload under ordinary
writes, a word reload cut anywhere ends right, a write during the proof is refused, a write of links is not refused
because of the background tidying, and a graph left held opens again.
No real data."""
import io
import json
import random
import threading
import time
import urllib.error

import pytest

import bulk_load
import bulk_sort
import common
from test_integration_out_of_order_runs import DATA, rows, sort, words_found
from test_integration_dataset_switch import final_verdict
from test_integration_service_procedure import (NEW_VALUE, SERVICE, StopBefore, graph_elsewhere, read_every_way, service_set,
                                                triples_of, word_gaps, words_sorted_again)
from test_integration_loading import CutAfter, fresh, greycat, holding, load, opener  # noqa: F401

# Each test reloads the indexes of a graph under writes, or cuts a word reload at every point: a test can take well over
# the suite's 30 s. Timeout of 300 s per test.
pytestmark = pytest.mark.timeout(300)


def sparql_count(greycat, graph):
    answer = json.loads(greycat.call("sparql_api::query", [f"SELECT ?s ?p ?o {{ GRAPH <urn:graph:{graph}> {{ ?s ?p ?o }} }}", True, None, None]))
    return len(answer["results"]["bindings"])


def attempt(run):
    """Runs `run` and returns None if it succeeds, otherwise what the loader would have written on its STOPPED line."""
    try:
        run()
    except urllib.error.HTTPError as e:
        return bulk_load.refusal(e)[:300]
    except CutAfter:
        raise
    except Exception as e:  # noqa: BLE001
        return str(e)[:300]
    return None


# --- RELOAD_VALUE_KEYS on a graph that keeps an address from an undone write -----------------------------------------

def test_the_value_index_of_a_graph_that_keeps_an_address_of_an_undone_write_can_be_loaded_again(greycat, tmp_path_factory, tmp_path):
    """The RELOAD_VALUE_KEYS path. A graph bulk loaded, finished, bound to its sorted set, live. A write
    adds a triple whose predicate is new, then removes it: the graph holds the same triples as its sorted set, and
    one more address (which is not a discrepancy). RELOAD_VALUE_KEYS is run. The
    loader must empty the index, reload it and finish. The fault to avoid: the loader stops on "terms pass: 8 lines
    written, the manifest announces 7" after emptying the index, every relaunch stops at the same point, and the graph
    stays "loading": SPARQL returns it empty, and writes are refused."""
    out, made = sort(tmp_path_factory, DATA, words=False)
    graph = "ri_leftover_keys"
    fresh(greycat, graph)
    load(greycat, graph, (out, made), tmp_path)
    undone = '<e:Lyon> <e:nickname> "Capitale des Gaules"@fr .'
    assert greycat.call("load_api::ingest", [graph, [undone]])["added"] == 1
    assert greycat.call("load_api::remove_triples", [graph, [undone]])["removed"] == 1
    before = greycat.call("load_api::stats", [graph])
    assert before["resources"] == made["addresses"] + 1 and before["triples"] == made["triples"]
    assert sparql_count(greycat, graph) == made["triples"]
    again = {**made, "value_key": 2}
    first = attempt(lambda: load(greycat, graph, (out, again), tmp_path, redo_keys=True))
    second = attempt(lambda: load(greycat, graph, (out, again), tmp_path, redo_keys=True))
    third = attempt(lambda: load(greycat, graph, (out, again), tmp_path))
    stats = greycat.call("load_api::stats", [graph])
    answered = sparql_count(greycat, graph)
    written = greycat.call("load_api::ingest", [graph, ['<e:Lyon> <e:label> "Lugdunum"@la .']])
    print("first run:", first)
    print("relaunch with RELOAD_VALUE_KEYS:", second)
    print("relaunch without RELOAD_VALUE_KEYS:", third)
    print("value index complete:", stats["values_indexed"], "; triples returned by SPARQL:", answered, "of", made["triples"],
          "; write:", written)
    blocked = stats["values_indexed"] is not True
    if blocked:
        # the manual way out, for the report: the slices of keys.gz sent one by one, then the end declared
        stamp = bulk_load.stamp_of(again)
        client = holding(greycat, graph, stamp)
        send = bulk_load.sender(client, graph, "keys", "bulk_api::bulk_value_keys", tmp_path, extra=(stamp,))
        bulk_load.load_pass("keys", bulk_sort.read_gz(out / "keys.gz"), send, [], lambda row: None, size=4000000,
                            held=greycat.call("bulk_api::bulk_progress", [graph])["value_keys"])
        client.call("bulk_api::bulk_finish", [graph, stamp])
        greycat.call("bulk_api::bulk_release", [graph, stamp, 1])
        print("manual way out (bulk_value_keys then bulk_finish): index complete:",
              greycat.call("load_api::stats", [graph])["values_indexed"], "; SPARQL:", sparql_count(greycat, graph))
    fresh(greycat, graph)
    assert first is None, "RELOAD_VALUE_KEYS emptied the value index and then stopped"
    assert not blocked, "graph left loading: no relaunch of the loader finishes it"


# --- ordinary writes do not prevent the words from being reloaded ----------------------------------------------

COMMON = " ".join(f"commun{j}" for j in range(30))


def test_the_words_are_loaded_again_while_ordinary_writes_keep_coming(greycat, tmp_path_factory, tmp_path):
    """RELOAD_WORDS, the words pass. "The slices of the word reload do not write the guard number: a slice lasts
    minutes, and any write finishing in that time would make it fail for nothing" (bulk_api.gcl). A write that puts a
    word in a list the slice is filling still makes the whole slice fail at its end ("fusion error"). The loader
    sends it again six times, then stops.
    Here: a set of 40,000 subjects, slices of about one second, and a write every 0.25 s of a value made of common
    words. The loader must finish in three runs at most while the writes keep coming."""
    subjects = 40000
    nt = "".join(f'<e:s{i:06d}> <e:label> "alpha {COMMON} rare{i % 40}"@fr .\n' for i in range(subjects)).encode()
    out, made = sort(tmp_path_factory, nt, words=True)
    graph = "ri_words_writes"
    fresh(greycat, graph)
    load(greycat, graph, (out, made), tmp_path, words=True, size=4000000)
    again = {**made, "word_split": 2}
    stop, accepted, refused, started = threading.Event(), [], [], threading.Event()

    def write():
        started.wait()
        i = 0
        while not stop.is_set():
            i += 1
            try:
                if greycat.call("load_api::ingest", [graph, [f'<e:s{i:06d}> <e:note> "nouveau{i} {COMMON}"@fr .']], 60)["added"] == 1:
                    accepted.append(i)
            except urllib.error.HTTPError as e:
                refused.append(bulk_load.refusal(e)[:100])
            time.sleep(0.25)

    writer = threading.Thread(target=write)
    writer.start()
    outcomes, slices = [], []

    def record(row):
        slices.append(row)

    class Started:
        """The writes start just after the index has been emptied."""

        def __init__(self, gc):
            self.gc = gc

        def call(self, fn, args=(), timeout=1800):
            result = self.gc.call(fn, args, timeout)
            if fn == "bulk_api::bulk_reset_words":
                started.set()
            return result

        def __getattr__(self, name):
            return getattr(self.gc, name)

    t0 = time.time()
    try:
        for _ in range(3):
            outcome = attempt(lambda: bulk_load.load(Started(greycat), graph, opener(out), [], record, tmp_path, again, size=300000,
                                                     log=lambda _: None, redo_words=True))
            outcomes.append(outcome)
            if outcome is None:
                break
    finally:
        started.set()
        stop.set()
        writer.join()
    during = time.time() - t0
    progress = greycat.call("bulk_api::bulk_progress", [graph])
    print(f"runs during the writes ({during:.0f} s):", outcomes)
    print("word slices written:", len(slices), "; lines of the pass:", progress["words"], "of", made["words"],
          "; writes accepted:", len(accepted), "; refused:", len(refused), refused[:1])
    # once the writes have stopped, the relaunch succeeds: that is the way out
    alone = attempt(lambda: bulk_load.load(greycat, graph, opener(out), [], record, tmp_path, again, size=300000, log=lambda _: None,
                                           redo_words=True))
    stats = greycat.call("load_api::stats", [graph])
    missing = [i for i in accepted[:40] if words_found(greycat, graph, f"nouveau{i}", "fr") != [f"e:s{i:06d}"]]
    print("relaunch without writes:", alone, "; index complete:", stats["words_indexed"], "; accepted values not found:", missing)
    fresh(greycat, graph)
    assert alone is None and stats["words_indexed"] is True and missing == []
    assert outcomes[-1] is None, "the word reload does not succeed while writes keep coming"


# --- a word reload ends without a discrepancy after an accepted write ----------------------------------------------

def test_a_word_reload_ends_without_a_gap_when_a_write_was_accepted_while_the_words_were_loaded(greycat, tmp_path_factory, tmp_path, monkeypatch):
    """RELOAD_WORDS on a live graph. A write lands after the index has been emptied: it is accepted, and put in the
    index. The loader finishes the reload and the index is right. Its last line must state it, rather than compare the
    graph's counts with the manifest's, find one triple too many, and end in failure ("discrepancies with the
    manifest")."""
    files, s3 = service_set(tmp_path_factory, tmp_path, monkeypatch)
    graph = "ri_end_write"
    graph_elsewhere(greycat, graph, files, tmp_path)
    folder, resorted = words_sorted_again(monkeypatch, tmp_path, s3)
    with pytest.raises(CutAfter):
        load(StopBefore(greycat, "bulk_api::bulk_words"), graph, (folder, resorted), tmp_path, redo_words=True)
    assert greycat.call("load_api::ingest", [graph, [NEW_VALUE]])["added"] == 1
    load(greycat, graph, (folder, resorted), tmp_path, redo_words=True)
    now = triples_of(SERVICE) + [("<e:Lyon>", "<e:note>", '"Confluence magnifique"@fr')]
    index = word_gaps(greycat, graph, now)
    gaps, text = final_verdict(greycat, graph, resorted, True)
    print("word index, real gaps:", index, "; gaps reported by the loader:", gaps)
    fresh(greycat, graph)
    assert index == []
    assert gaps == [], "everything is done and right, and the loader ends in failure"


# --- every emptying has a new launch that succeeds: the procedure cut anywhere, with a write at the cut, relaunched ---

CUTS = [("after", n) for n in range(0, 9)] + [("before", fn) for fn in (
    "bulk_api::bulk_adopt", "bulk_api::bulk_reset_words", "bulk_api::bulk_expect", "bulk_api::bulk_words", "bulk_api::bulk_words_finish")]
GONE = '<e:Lyon> <e:note> "Capitale des Gaules"@fr .'
NEW_TERM = '<e:Brest> <e:motto> "Tonnerre de Brest"@fr .'
WRITES = {
    "nothing": ([], []),
    "add": ([("add", NEW_VALUE)], [("<e:Lyon>", "<e:note>", '"Confluence magnifique"@fr')]),
    "add_new_address": ([("add", NEW_TERM)], [("<e:Brest>", "<e:motto>", '"Tonnerre de Brest"@fr')]),
    "remove": ([("remove", GONE)], []),
    "add_then_remove": ([("add", NEW_VALUE), ("remove", NEW_VALUE)], []),
    "new_address_then_remove": ([("add", NEW_TERM), ("remove", NEW_TERM)], []),
    "remove_then_add": ([("remove", GONE), ("add", GONE)], []),
}


@pytest.mark.parametrize("seed", range(28))
def test_a_word_reload_cut_anywhere_with_a_write_at_the_cut_ends_with_a_right_index_or_an_untouched_one(
        greycat, tmp_path_factory, tmp_path, monkeypatch, seed):
    """RELOAD_WORDS (proof, emptying, words) cut at a random point, with a random write at the cut, then three relaunches
    at most. At the end, one of the two:
    - the loader has finished, and the word index says what the graph holds;
    - the loader refuses (the graph no longer matches its sorted set), and the previous index is intact and
      still serves.
    Never a graph without a word index that the relaunch can no longer finish. An undone write (an add then a
    removal) must not prevent anything."""
    rng = random.Random(600 + seed)
    cut, kind = CUTS[seed % len(CUTS)], rng.choice(sorted(WRITES))
    changes, added = WRITES[kind]
    files, s3 = service_set(tmp_path_factory, tmp_path, monkeypatch)
    graph = f"ri_cut_{seed}"
    graph_elsewhere(greycat, graph, files, tmp_path)
    folder, resorted = words_sorted_again(monkeypatch, tmp_path, s3)
    was_cut = True
    try:
        if cut[0] == "after":
            load(greycat, graph, (folder, resorted), tmp_path, redo_words=True, size=6, cut_after=cut[1])
        else:
            load(StopBefore(greycat, cut[1]), graph, (folder, resorted), tmp_path, redo_words=True, size=6)
        was_cut = False
    except CutAfter:
        pass
    at_cut = greycat.call("bulk_api::bulk_progress", [graph])
    for action, line in changes:
        if action == "add":
            assert greycat.call("load_api::ingest", [graph, [line]])["added"] == 1
        else:
            assert greycat.call("load_api::remove_triples", [graph, [line]])["removed"] == 1
    held = [t for t in triples_of(SERVICE) if not (kind == "remove" and t[2] == '"Capitale des Gaules"@fr')] + added
    outcomes = []
    for _ in range(3):
        outcomes.append(attempt(lambda: load(greycat, graph, (folder, resorted), tmp_path, redo_words=True, size=6)))
        if outcomes[-1] is None:
            break
    stats = greycat.call("load_api::stats", [graph])
    index = word_gaps(greycat, graph, held) if stats["words_indexed"] else ["word index missing"]
    whole = sorted(rows(greycat, graph, None, None, None)) == sorted(held)
    print(f"cut {cut}, cut off: {was_cut}, write \"{kind}\", state at the cut: sort={at_cut['sort'] != 0}, "
          f"words={at_cut['words']}, words finished={at_cut['words_finished']}")
    print("relaunches:", outcomes, "; index complete:", stats["words_indexed"], "; index gaps:", index, "; triples right:", whole)
    fresh(greycat, graph)
    assert whole, "the graph does not hold what was written"
    assert stats["words_indexed"] is True and index == [], "graph without a right word index after three relaunches"
    if kind in ("nothing", "add_then_remove", "new_address_then_remove", "remove_then_add"):
        assert outcomes[-1] is None, "an undone write prevents the word reload from finishing"


# --- resuming a load cut in any pass, from another sorted set ---------------------------------------------------

MORE_LINK = DATA + b"<e:Paris> <e:type> <e:France> .\n"
MORE_TERMS = DATA + b'<e:zzz> <e:zzzp> "v la belle"@fr .\n<e:zzy> <e:zzzp> "w" .\n<e:zzx> <e:zzzp> <e:zzz> .\n'
OTHER_VALUE = DATA.replace(b'"Lyon la belle"@fr', b'"Lugdunum la belle"@fr')
SETS = {"one_more_link": MORE_LINK, "more_addresses": MORE_TERMS, "one_value_changed": OTHER_VALUE}
PASS_NAMES = ["terms", "dictionary", "values", "links", "incoming", "predicates", "keys", "words"]


def every_index(greycat, graph, nt):
    """Everything a finished graph must return for the set `nt`: by subject, by object, by value, by predicate, by
    words, and a triple of the set added again must be recognised. Returns the discrepancies."""
    want = triples_of(nt)
    problems = read_every_way(greycat, graph, nt)
    for s, p, o in want:
        if o.startswith('"'):
            expected = sorted(t for t in want if t[1] == p and t[2] == o)
            if rows(greycat, graph, None, p, o) != expected:
                problems.append(f"value index {p} {o}: {rows(greycat, graph, None, p, o)}")
    for p in sorted({t[1] for t in want}):
        if rows(greycat, graph, None, p, None) != sorted(t for t in want if t[1] == p):
            problems.append(f"predicate index {p}")
    problems += [f"words: {gap}" for gap in word_gaps(greycat, graph, want)]
    lines = [f"{s} {p} {o} ." for s, p, o in want]
    again = greycat.call("load_api::ingest", [graph, lines])
    if again["added"] != 0:
        problems.append(f"{again['added']} triples of the set added a second time: the dictionary does not find them")
        greycat.call("load_api::remove_triples", [graph, lines])
    return problems


# The 48 cases of the test below, about 280 s in all on GreyCat 8.4.666 and a 16-core Linux x86_64 runner, dealt into
# four classes: pytest-xdist (--dist loadscope, scripts/verify.sh) makes each class a unit of its own, which may run on
# another process than the rest of the module, where the GreyCat of the module is started again; two classes may also
# share a process. Each case loads its own graph. In one unit, they would run for about 6 min on that runner, the
# longest of the tools-store step.
CUT_CASES = [(name, cut_pass, size) for size in (1, 3) for cut_pass in PASS_NAMES for name in sorted(SETS)]
CUT_PARTS = 4


class TestALoadCutPart1:
    @pytest.mark.parametrize("name, cut_pass, size", CUT_CASES[0::CUT_PARTS])
    def test_a_load_cut_in_any_pass_then_resumed_from_another_set_is_right_or_refused(self, greycat, tmp_path_factory, tmp_path, name, cut_pass, size):
        load_cut_then_resumed(greycat, tmp_path_factory, tmp_path, name, cut_pass, size)


class TestALoadCutPart2:
    @pytest.mark.parametrize("name, cut_pass, size", CUT_CASES[1::CUT_PARTS])
    def test_a_load_cut_in_any_pass_then_resumed_from_another_set_is_right_or_refused(self, greycat, tmp_path_factory, tmp_path, name, cut_pass, size):
        load_cut_then_resumed(greycat, tmp_path_factory, tmp_path, name, cut_pass, size)


class TestALoadCutPart3:
    @pytest.mark.parametrize("name, cut_pass, size", CUT_CASES[2::CUT_PARTS])
    def test_a_load_cut_in_any_pass_then_resumed_from_another_set_is_right_or_refused(self, greycat, tmp_path_factory, tmp_path, name, cut_pass, size):
        load_cut_then_resumed(greycat, tmp_path_factory, tmp_path, name, cut_pass, size)


class TestALoadCutPart4:
    @pytest.mark.parametrize("name, cut_pass, size", CUT_CASES[3::CUT_PARTS])
    def test_a_load_cut_in_any_pass_then_resumed_from_another_set_is_right_or_refused(self, greycat, tmp_path_factory, tmp_path, name, cut_pass, size):
        load_cut_then_resumed(greycat, tmp_path_factory, tmp_path, name, cut_pass, size)


def load_cut_then_resumed(greycat, tmp_path_factory, tmp_path, name, cut_pass, size):
    """On every path: the load of set A (with its words) is cut after the first slice of the pass `cut_pass`. The
    set is sorted again differently (B). The loader is relaunched with B, three times at most. Either it finishes and
    the graph returns B through all its indexes, or it refuses with a message giving the reason. Never "compliant" by mistake."""
    a = sort(tmp_path_factory, DATA, words=True)
    b = sort(tmp_path_factory, SETS[name], words=True)
    graph = f"ri_resume_{name}_{cut_pass}_{size}"
    fresh(greycat, graph)

    def record(row):
        if row["pass"] == cut_pass:
            raise CutAfter
    with pytest.raises(CutAfter):
        bulk_load.load(greycat, graph, opener(a[0]), [], record, tmp_path, a[1], words=True, size=size, log=lambda _: None)
    outcomes = []
    for _ in range(3):
        outcomes.append(attempt(lambda: load(greycat, graph, b, tmp_path, words=True, size=size)))
        if outcomes[-1] is None:
            break
    print("relaunches:", outcomes)
    if outcomes[-1] is None:
        gaps, text = final_verdict(greycat, graph, b[1], True)
        problems = every_index(greycat, graph, SETS[name])
        print("reported gaps:", gaps, "; real gaps:", problems)
        fresh(greycat, graph)
        assert problems == [], "graph made of two sorted sets"
        assert gaps == []
    else:
        fresh(greycat, graph)
        assert "sorted set" in outcomes[-1], outcomes


# --- a few writes, even undone ones, during the proof do not stop the loader -------------------------------------

class WritesDuringTheProof:
    """The tools' client; an undone write (an add then its removal) lands during each of the first `count` proofs,
    after the addresses have been compared and before the values are.
    (Two possible ways: succeed under the writes, or have the loader hold the graph against writes itself. The second
    is taken: a proof lasts hours on a large graph and any write cancels it, so it cannot succeed under ordinary
    writes. The write attempted during the proof must therefore be refused at once, saying why, instead of
    being accepted.)"""

    def __init__(self, gc, graph, count):
        self.gc, self.graph, self.left, self.refused = gc, graph, count, []

    def call_task(self, fn, args=(), task_class="large", **more):
        if fn == "bulk_api::bulk_adopt_values" and args[2] == 0 and self.left > 0:
            self.left -= 1
            for write, line in (("load_api::ingest", NEW_VALUE), ("load_api::remove_triples", "<e:Lyon> <e:label> \"Lyon\"@fr .")):
                with pytest.raises(urllib.error.HTTPError) as refused:
                    self.gc.call(write, [self.graph, [line]])
                self.refused.append(bulk_load.refusal(refused.value))
        return self.gc.call_task(fn, args, task_class, **more)

    def __getattr__(self, name):
        return getattr(self.gc, name)


@pytest.mark.parametrize("writes", [2, 3])
def test_a_few_undone_writes_during_the_proof_do_not_stop_the_word_reload(greycat, tmp_path_factory, tmp_path, monkeypatch, writes):
    """RELOAD_WORDS on a live graph. The loader restarts the proof from the first address, three times at most. An
    undone write (an add then a removal: the graph still matches its sorted set) lands during each proof. The writes
    are refused at once, saying why, and cancel no proof: the reload ends at its first launch."""
    files, s3 = service_set(tmp_path_factory, tmp_path, monkeypatch)
    graph = f"ri_proof_{writes}"
    graph_elsewhere(greycat, graph, files, tmp_path)
    folder, resorted = words_sorted_again(monkeypatch, tmp_path, s3)
    logs = []
    client = WritesDuringTheProof(greycat, graph, writes)
    outcome = attempt(lambda: load(client, graph, (folder, resorted), tmp_path, redo_words=True, log=logs.append))
    progress = greycat.call("bulk_api::bulk_progress", [graph])
    print("writes refused during the proof:", len(client.refused), client.refused[:1])
    assert len(client.refused) == 2 and all("closed to writes" in text and "bulk_open" in text for text in client.refused)
    assert not any("cancelled" in line for line in logs), "a refused write cancelled the proof"
    assert greycat.call("load_api::stats", [graph])["closed"] == 0, "the loader did not open the graph again"
    print(f"{writes} undone writes, one per proof:", outcome, "; proofs cancelled:", sum("cancelled" in line for line in logs),
          "; graph bound:", progress["sort"] != 0, "; addresses already compared and kept:", progress["adopt_terms"] if progress["adopting"] else 0)
    alone = attempt(lambda: load(greycat, graph, (folder, resorted), tmp_path, redo_words=True))
    index = word_gaps(greycat, graph, triples_of(SERVICE))
    fresh(greycat, graph)
    assert alone is None and index == []
    assert outcome is None, "three undone writes stopped the word reload"


# --- a write of links is not refused because the background tidying ran during it ---------------------------------

def test_a_write_of_links_is_not_refused_because_the_background_tidying_ran_meanwhile(greycat):
    """The background tidying of incoming links runs every five seconds, on any graph with pending links. If it wrote
    the count of pending links, as every write that adds a link does, GreyCat would refuse whichever of the two
    transactions finishes second: a SPARQL update that adds links and lasts longer than the time left before the next
    tidying would be refused at its end ("incompatible fusion, pending_count"), with no other write in conflict with
    it. The tidying writes a count of its own (`filed`). Here the tidying is requested by hand during the write, so as
    not to depend on the clock."""
    graph = "ri_tidying_write"
    fresh(greycat, graph)
    greycat.call("load_api::begin_load", [graph])      # the background tidying does not run on its own: it is requested below
    assert greycat.call("load_api::ingest", [graph, ["<e:a> <e:p> <e:b> ."]])["added"] == 1     # one link pending
    big = "\n".join(f"<e:s{i}> <e:p> <e:o{i}> ." for i in range(120000))
    outcome = {}

    def write():
        try:
            outcome["write"] = greycat.call("load_api::apply", [["add"], [graph], [big]], 600)["added"]
        except urllib.error.HTTPError as e:
            outcome["write"] = "refused: " + bulk_load.refusal(e)[:160]

    writer = threading.Thread(target=write)
    t0 = time.time()
    writer.start()
    # Deliberate offset: the long write must be under way in GreyCat when the tidying starts. Its open
    # transaction cannot be seen from outside; what the test checks holds whatever the real order of the two.
    time.sleep(0.5)
    outcome["tidy"] = greycat.call("load_api::tidy", [graph], 60)
    writer.join()
    print(outcome, f"; write of {time.time() - t0:.1f} s")
    stats = greycat.call("load_api::stats", [graph])
    fresh(greycat, graph)
    assert outcome["tidy"] == 1, "the tidying did not run during the write: test to run again"
    assert outcome["write"] == 120000, "legitimate write refused by the background tidying"
    assert stats["links"] == 120001


# --- loader killed outright, graph held by hand, simultaneous writes, clear during a write ------------------------

def closed_refusal(greycat, graph, line=NEW_VALUE):
    """What GreyCat answers to a write, or None if it is accepted."""
    try:
        greycat.call("load_api::ingest", [graph, [line]])
    except urllib.error.HTTPError as e:
        return bulk_load.refusal(e)
    return None


def test_a_loader_killed_outright_leaves_the_graph_held_and_the_relaunch_ends_and_opens_it(greycat, tmp_path_factory, tmp_path, monkeypatch):
    """The caveat of the hold: a loader killed outright (not stopped) opens nothing. The graph then refuses every
    write, with the reason and the way out; it can still be read, by words too. The loader's relaunch finishes and
    opens it. A write accepted afterwards is put in the reloaded index."""
    files, s3 = service_set(tmp_path_factory, tmp_path, monkeypatch)
    graph = "ri_killed_outright"
    graph_elsewhere(greycat, graph, files, tmp_path)
    folder, resorted = words_sorted_again(monkeypatch, tmp_path, s3)
    with pytest.raises(CutAfter):
        load(StopBefore(greycat, "bulk_api::bulk_words"), graph, (folder, resorted), tmp_path, redo_words=True)
    # the loader cut by an error opened the graph again; killed outright, it would have left it held: redone here
    assert greycat.call("load_api::stats", [graph])["closed"] == 0
    stamp = bulk_load.stamp_of(resorted)
    assert greycat.call("bulk_api::bulk_hold", [graph, stamp, 1, 5, False]) is True
    said_closed = closed_refusal(greycat, graph)
    assert said_closed and "closed to writes" in said_closed and str(stamp) in said_closed and "bulk_open" in said_closed
    with pytest.raises(urllib.error.HTTPError):
        greycat.call("load_api::apply", [["add"], [graph], [NEW_VALUE]])
    with pytest.raises(urllib.error.HTTPError):
        greycat.call("load_api::remove_triples", [graph, [GONE]])
    assert sorted(rows(greycat, graph, None, None, None)) == sorted(triples_of(SERVICE))
    assert greycat.call("load_api::stats", [graph])["closed"] == stamp
    # (The hold belongs to the launch that took it, with a lease of 5 s, and that launch is dead. The relaunch waits for
    # the end of the lease, takes the hold over without the graph opening, then finishes and opens it.)
    load(greycat, graph, (folder, resorted), tmp_path, redo_words=True)
    stats = greycat.call("load_api::stats", [graph])
    assert stats["closed"] == 0 and stats["words_indexed"] is True
    assert closed_refusal(greycat, graph) is None
    now = triples_of(SERVICE) + [("<e:Lyon>", "<e:note>", '"Confluence magnifique"@fr')]
    gaps = word_gaps(greycat, graph, now)
    fresh(greycat, graph)
    assert gaps == []


def test_a_graph_held_by_hand_is_opened_by_hand(greycat, tmp_path_factory, tmp_path):
    """The manual way out: bulk_open (RELEASE_HOLD=1 for the loader). Writes resume, and the loader's relaunch reports
    right despite the write accepted in the meantime (through the path of opening by hand)."""
    out, made = sort(tmp_path_factory, DATA, words=True)
    graph = "ri_opened_again"
    fresh(greycat, graph)
    load(greycat, graph, (out, made), tmp_path, words=True)
    assert greycat.call("bulk_api::bulk_hold", [graph, bulk_load.stamp_of(made), 1, 3600, False]) is True
    assert closed_refusal(greycat, graph, '<e:Lyon> <e:note> "Confluence magnifique"@fr .') is not None
    assert greycat.call("bulk_api::bulk_open", [graph]) is True
    assert greycat.call("bulk_api::bulk_open", [graph]) is False
    assert closed_refusal(greycat, graph, '<e:Lyon> <e:note> "Confluence magnifique"@fr .') is None
    load(greycat, graph, (out, made), tmp_path, words=True)
    gaps, text = final_verdict(greycat, graph, made, True)
    found = words_found(greycat, graph, "confluence", "fr")
    fresh(greycat, graph)
    assert gaps == [] and found == ["e:Lyon"]


def test_four_clients_writing_at_once_keep_the_counts_right(greycat):
    """Four clients write to one graph at the same time, and part of their writes is refused ("fusion"). What this
    test guards: the accepted writes are all counted. Two overlapping writes of the same size write the same counters
    (triples + 1): GreyCat would merge them silently if each did not write a number of its own (`Graph.guard`), and
    the graph would count one triple for two. The refusal is therefore kept: it is what keeps the counts right. The
    client sends again."""
    graph = "ri_four_clients"
    fresh(greycat, graph)
    greycat.call("load_api::ingest", [graph, ['<e:a> <e:label> "x" .']])
    accepted, refused = [], []

    def run(k):
        for i in range(40):
            line = f'<e:w{k}_{i}> <e:label> "value {k} {i}" .'
            for attempt in range(2000):
                try:
                    if greycat.call("load_api::ingest", [graph, [line]], 60)["added"] == 1:
                        accepted.append(line)
                    break
                except urllib.error.HTTPError as e:
                    # whole: a cut text could not be compared with the whole text of the conflicting write
                    refused.append(bulk_load.refusal(e))
                    # a random wait: without it, four clients that send again at once refuse each other endlessly
                    time.sleep(random.Random(k * 100000 + i * 100 + attempt).uniform(0, 0.02 * min(attempt + 1, 10)))
    writers = [threading.Thread(target=run, args=(k,)) for k in range(4)]
    for writer in writers:
        writer.start()
    for writer in writers:
        writer.join()
    stats = greycat.call("load_api::stats", [graph])
    held = len(rows(greycat, graph, None, "<e:label>", None))
    print(f"accepted: {len(accepted)}; refused then sent again: {len(refused)}; counter: {stats['triples']}; read: {held}")
    print("refusals:", {text: [t[:60] for t in refused].count(text) for text in sorted({t[:60] for t in refused})})
    fresh(greycat, graph)
    assert all(text.startswith(common.CONFLICTING_TEXT) for text in refused), refused[:3]
    assert len(accepted) == 160, "a write sent again never got through"
    assert stats["triples"] == 161 == held and stats["values"] == 161


@pytest.mark.parametrize("kind", ["clear", "drop"])
def test_a_write_acknowledged_after_a_clear_of_its_graph_is_stored(greycat, kind):
    """A CLEAR or a DROP lands in the middle of a long write to the same graph. If both succeeded, the write,
    acknowledged after the clear, would be lost: it would have written to the detached graph. The clear writes the
    guard number of the graph that goes: GreyCat refuses whichever of the two transactions finishes second. A write
    acknowledged after the clear must be stored."""
    graph = f"ce_cleared_{kind}"
    fresh(greycat, graph)
    assert greycat.call("load_api::ingest", [graph, ['<e:a> <e:p> "x" .']])["added"] == 1
    big = "\n".join(f"<e:s{i}> <e:p> <e:o{i}> ." for i in range(120000))
    outcome = {}

    def write():
        try:
            outcome["write"] = greycat.call("load_api::apply", [["add"], [graph], [big]], 600)["added"]
        except urllib.error.HTTPError as e:
            outcome["write"] = "refused: " + bulk_load.refusal(e)[:200]
        outcome["write_end"] = time.time()

    writer = threading.Thread(target=write)
    writer.start()
    # Deliberate offset: the long write must be under way in GreyCat when the clear starts. Its open
    # transaction cannot be seen from outside; what the test checks holds whatever the real order of the two.
    time.sleep(0.3)
    try:
        greycat.call("load_api::apply", [[kind], [graph], [""]], 600)
        outcome["clear"] = "done"
    except urllib.error.HTTPError as e:
        outcome["clear"] = "refused: " + bulk_load.refusal(e)[:200]
    cleared_at = time.time()
    writer.join()
    stats = greycat.call("load_api::stats", [graph])
    stored = stats["triples"] if stats else 0
    print(outcome, "; triples stored:", stored)
    fresh(greycat, graph)
    assert outcome["write_end"] > cleared_at, "the write finished before the clear: test to run again"
    if outcome["clear"] == "done":
        assert isinstance(outcome["write"], str), "write acknowledged after its graph was cleared"
        assert common.CONFLICTING_TEXT in outcome["write"] and "fusion" in outcome["write"]
        assert stored == 0
    else:
        assert outcome["write"] == 120000 and stored == 120001
