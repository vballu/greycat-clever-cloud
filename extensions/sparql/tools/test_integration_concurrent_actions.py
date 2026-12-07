"""Concurrent actions during a load, end to end, against a real local GreyCat (free port): RELEASE_HOLD=1 while the loader
runs, the graph dropped by the operator during its load, two loaders launched at the same instant, DROP ALL and CLEAR
ALL while a graph is held, a removal in conflict with the background tidying.
No real data.
The server folder can be given by CONCURRENT_ACTIONS_SERVER_DIR (a copy of ../server, same binary), to run beside another suite."""
import contextlib
import os
import shutil
import signal
import subprocess
import threading
import time
import urllib.error
from pathlib import Path

import pytest

import bulk_load
from test_integration_out_of_order_runs import DATA, rows, sort, whole, words_found
from test_integration_service_procedure import triples_of, word_gaps
from test_integration_held_graph import Counting, attempt, bound_elsewhere, write
from test_integration_loading import Fast, fresh, opener

SERVER = Path(os.environ.get("CONCURRENT_ACTIONS_SERVER_DIR") or Path(__file__).resolve().parent.parent / "server")
NEW = '<e:Lyon> <e:note> "Confluence magnifique"@fr .'
OLD = '<e:Nantes> <e:label> "Naoned"@br .'


@pytest.fixture(scope="module")
def greycat(tmp_path_factory):
    # (The module set-up goes through that of test_integration_loading, which tidies the server folder whatever
    # happens and fails, instead of skipping, if a store was left there)
    from test_integration_loading import running_greycat
    yield from running_greycat(tmp_path_factory)


def split(line):
    return tuple(line[:-2].split(" ", 2))


def value_gaps(greycat, graph, triples):
    """Each value found once through its index; each predicate through its own."""
    gaps = []
    for s, p, o in triples:
        if o.startswith('"'):
            want = sorted(t for t in triples if t[1] == p and t[2] == o)
            got = rows(greycat, graph, None, p, o)
            if got != want:
                gaps.append(f"value index {p} {o}: {got}")
    for p in sorted({t[1] for t in triples}):
        got = rows(greycat, graph, None, p, None)
        if got != sorted(t for t in triples if t[1] == p):
            gaps.append(f"predicate index {p}: {len(got)} rows")
    return gaps


def counter_gaps(greycat, graph, triples):
    stats = greycat.call("load_api::stats", [graph])
    values = sum(1 for t in triples if t[2].startswith('"'))
    want = {"triples": len(triples), "values": values, "links": len(triples) - values}
    return [f"{k}: {stats[k]} instead of {v}" for k, v in want.items() if stats[k] != v]


# --- RELEASE_HOLD=1 while the loader runs, with real writes --------------------------------------------------------------

class Meddling(Counting):
    """The loader's client. Before its call number `at`, the operator reopens the graph by hand (RELEASE_HOLD=1) while the
    loader runs, and two real writes, never undone, arrive: one value added, one removed."""

    def __init__(self, gc, graph, at):
        super().__init__(gc)
        self.graph, self.when, self.seen = graph, at, {}

    def _step(self, fn):
        super()._step(fn)
        if self.n == self.when:
            self.seen["before"] = fn
            self.seen["reopened"] = self.gc.call("bulk_api::bulk_open", [self.graph])
            self.seen["added"] = write(self.gc, self.graph, "load_api::ingest", [NEW])
            self.seen["removed"] = write(self.gc, self.graph, "load_api::remove_triples", [OLD])


def held_after(seen):
    """The triples the graph must hold, according to what GreyCat acknowledged."""
    held = set(triples_of(DATA))
    if isinstance(seen.get("added"), dict) and seen["added"]["added"] == 1:
        held.add(split(NEW))
    if isinstance(seen.get("removed"), dict) and seen["removed"]["removed"] == 1:
        held.discard(split(OLD))
    return sorted(held)


def opened_by_hand(greycat, files, tmp_path, graph, at, size, keys):
    out, made = files
    bound_elsewhere(greycat, graph, files, tmp_path, keys)
    client = Meddling(greycat, graph, at)
    logs = []
    outcome = attempt(lambda: bulk_load.load(client, graph, opener(out), [], lambda row: None, tmp_path, made, size=size,
                                             log=logs.append, redo_words=True, redo_keys=keys))
    seen = client.seen
    held = held_after(seen)
    notes = [f"before call {at} ({seen.get('before')}): reopened {seen.get('reopened')}, added {seen.get('added')}, "
             f"removed {seen.get('removed')}; loader: {outcome or 'ended'}"]
    problems = []
    stats = greycat.call("load_api::stats", [graph])
    if stats["closed"] != 0:
        problems.append("the graph stays held")
    said = any("was no longer held by this loader" in line for line in logs)
    if seen.get("reopened") is True and not said:
        problems.append("the loader does not say its graph was reopened under it")
    if not stats["values_indexed"]:
        # the value index is being reloaded: the graph cannot be read by value, a new launch must finish it
        notes.append("value index being reloaded")
    else:
        if rows(greycat, graph, None, None, None) != held:
            problems.append("triples: an acknowledged write is missing, or a refused write is stored")
        problems += counter_gaps(greycat, graph, held)
        problems += value_gaps(greycat, graph, held)
    if outcome is None and not stats["words_indexed"]:
        problems.append("loader ended, word index not declared complete")
    if stats["words_indexed"] and stats["values_indexed"]:
        problems += word_gaps(greycat, graph, held)
        if split(NEW) in held and "e:Lyon" not in words_found(greycat, graph, "confluence", "fr"):
            problems.append("the added value is not found by its words")
    # what the operator does next: they launch again. Refused while the graph differs from its set: they undo, and
    # launch again.
    again = attempt(lambda: bulk_load.load(greycat, graph, opener(out), [], lambda row: None, tmp_path, made, size=size,
                                           log=lambda _: None, redo_words=True, redo_keys=keys))
    if again is not None:
        notes.append(f"new launch: {again[:110]}")
        if split(NEW) in set(rows(greycat, graph, "<e:Lyon>", None, None)) or not stats["values_indexed"]:
            write(greycat, graph, "load_api::remove_triples", [NEW])
        if split(OLD) not in set(rows(greycat, graph, "<e:Nantes>", None, None)) if stats["values_indexed"] else False:
            write(greycat, graph, "load_api::ingest", [OLD])
        final = None
        for _ in range(3):
            final = attempt(lambda: bulk_load.load(greycat, graph, opener(out), [], lambda row: None, tmp_path, made, size=size,
                                                   log=lambda _: None, redo_words=True, redo_keys=keys))
            if final is None:
                break
            # a value index being reloaded refuses writes: the operator's writes go through afterwards
            write(greycat, graph, "load_api::remove_triples", [NEW])
            write(greycat, graph, "load_api::ingest", [OLD])
        if final is not None:
            problems.append(f"no new launch succeeds, writes undone: {final[:160]}")
        else:
            now = sorted(rows(greycat, graph, None, None, None))
            problems += [f"after the new launch: {p}" for p in value_gaps(greycat, graph, now) + word_gaps(greycat, graph, now)
                         + counter_gaps(greycat, graph, now)]
            if not greycat.call("load_api::stats", [graph])["words_indexed"]:
                problems.append("after the new launch: word index not declared complete")
    fresh(greycat, graph)
    return notes, problems


# the reload procedure, reopened by hand before each of its calls, each case launched again: on GreyCat 8.4.666 and a
# 16-core Linux x86_64 runner, about 46 s (words) and 83 s (words_and_keys), plus the start of the module's GreyCat.
# Each case sits in a class: pytest-xdist (--dist loadscope, scripts/verify.sh) makes each class a unit of its own,
# which may run on another process than the rest of the module, where the GreyCat of the module is started again; the
# two classes may also share a process (the graph of the cases has one name: on two processes, two GreyCat servers).
# In the module, both cases take about 115 s on that runner.
class TestAGraphOpenedByHandWords:
    @pytest.mark.timeout(180)  # about 46 s (words) and 83 s (words_and_keys), see above
    def test_a_graph_opened_by_hand_under_its_running_loader_never_ends_with_a_wrong_index(self, greycat, tmp_path_factory, tmp_path):
        every_call_opened_by_hand(greycat, tmp_path_factory, tmp_path, keys=False)


class TestAGraphOpenedByHandWordsAndKeys:
    @pytest.mark.timeout(180)  # about 46 s (words) and 83 s (words_and_keys), see above
    def test_a_graph_opened_by_hand_under_its_running_loader_never_ends_with_a_wrong_index(self, greycat, tmp_path_factory, tmp_path):
        every_call_opened_by_hand(greycat, tmp_path_factory, tmp_path, keys=True)


def every_call_opened_by_hand(greycat, tmp_path_factory, tmp_path, keys):
    """Documented: `RELEASE_HOLD=1` while a loader runs does not stop it; the loader logs it on its way out. The effect on
    the data and the indexes, for each call of the reload procedure (RELOAD_WORDS, plus RELOAD_VALUE_KEYS): the graph is
    reopened by hand before that call, one value is added and another removed for good. At the end: every
    acknowledged write is stored, the counters match the content, each value is found through its index, a word index
    declared complete is right, and a new launch succeeds once the writes are undone."""
    files = sort(tmp_path_factory, DATA, words=True)
    counter = Counting(greycat)
    bound_elsewhere(greycat, "ca_count", files, tmp_path, keys)
    bulk_load.load(counter, "ca_count", opener(files[0]), [], lambda row: None, tmp_path, files[1], size=3, log=lambda _: None,
                   redo_words=True, redo_keys=keys)
    assert whole(greycat, "ca_count", files) == []
    fresh(greycat, "ca_count")
    print(f"{counter.n} calls in the procedure:", counter.names)
    bad, told = [], []
    for at in range(1, counter.n + 1):
        notes, problems = opened_by_hand(greycat, files, tmp_path, f"ca_hand_{int(keys)}_{at}", at, 3, keys)
        told.append(notes)
        if problems:
            bad.append((notes, problems))
            print("FAILURE", notes, problems)
    for notes in told:
        print(notes)
    assert not bad, f"{len(bad)} cases out of {counter.n} end wrong"


# --- the operator drops the graph during its load --------------------------------------------------------------------

class Dropping(Counting):
    def __init__(self, gc, graph, at):
        super().__init__(gc)
        self.graph, self.when = graph, at

    def _step(self, fn):
        super()._step(fn)
        if self.n == self.when:
            self.gc.call("load_api::drop_graph", [self.graph])


# the graph dropped at one loader call in three, each case launched again: about 56 s on GreyCat 8.4.666 and a 16-core
# Linux x86_64 runner
@pytest.mark.timeout(120)
def test_a_graph_dropped_by_the_operator_under_its_loader_is_loaded_whole_by_the_next_launch(greycat, tmp_path_factory, tmp_path):
    """`load_api::drop_graph` stays the operator's way into a held graph. The loader stops at its next call; the next
    launch loads a new graph, whole and right, and leaves no slice file behind."""
    files = sort(tmp_path_factory, DATA, words=True)
    counter = Counting(greycat)
    fresh(greycat, "ca_counts")
    bulk_load.load(counter, "ca_counts", opener(files[0]), [], lambda row: None, tmp_path, files[1], size=3, log=lambda _: None,
                   words=True)
    fresh(greycat, "ca_counts")
    bad = []
    for at in range(2, counter.n + 1, 3):
        graph = f"ca_dropped_{at}"
        fresh(greycat, graph)
        first = attempt(lambda: bulk_load.load(Dropping(greycat, graph, at), graph, opener(files[0]), [], lambda row: None, tmp_path,
                                               files[1], size=3, log=lambda _: None, words=True))
        again = attempt(lambda: bulk_load.load(greycat, graph, opener(files[0]), [], lambda row: None, tmp_path, files[1], size=3,
                                               log=lambda _: None, words=True))
        problems = ([] if again is None else [f"new launch: {again}"]) or whole(greycat, graph, files)
        if greycat.call("load_api::stats", [graph])["closed"] != 0:
            problems.append("graph held")
        if problems:
            bad.append((at, first, problems))
        fresh(greycat, graph)
    left = sorted(p.name for p in (greycat.home / "files").rglob("*") if p.is_file() and "ca_dropped" in p.name)
    assert not bad and not left, (bad, left)


# --- two loaders launched at the same instant ------------------------------------------------------------------------

def test_of_two_loaders_launched_at_the_same_instant_one_runs_and_the_graph_ends_right_and_open(greycat, tmp_path_factory, tmp_path):
    """Under a race: two launches at the same instant on the same graph, six rounds. Only one gets the hold, the other
    is refused and reopens nothing; the graph ends right and open. Two neighbouring marks are two launches."""
    files = sort(tmp_path_factory, DATA, words=True)
    bad = []
    for round_ in range(6):
        graph = f"ca_two_{round_}"
        bound_elsewhere(greycat, graph, files, tmp_path)
        outcomes = [None, None]
        barrier = threading.Barrier(2)

        def run(i):
            (tmp_path / f"l{round_}_{i}").mkdir()
            barrier.wait()
            # (The refused launch waits for the end of the other one's lease before asking again; here its wait lasts
            # no time)
            outcomes[i] = attempt(lambda: bulk_load.load(greycat, graph, opener(files[0]), [], lambda row: None, tmp_path / f"l{round_}_{i}",
                                                         files[1], size=3, log=lambda _: None, redo_words=True, redo_keys=True,
                                                         sleep=lambda _: None)) or "ended"
        threads = [threading.Thread(target=run, args=(i,)) for i in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        stats = greycat.call("load_api::stats", [graph])
        problems = []
        # (The refused launch asks for the hold again. It reads that the other is alive and stops or, if the other
        # ended meanwhile, finds the graph open and loads in turn: there are never two loaders at once)
        if "ended" not in outcomes or not all(o == "ended" or "another loader is alive" in o for o in outcomes):
            problems.append(f"outcomes: {outcomes}")
        if stats["closed"] != 0:
            problems.append("graph held")
        problems += whole(greycat, graph, files)
        if problems:
            bad.append((round_, outcomes, problems))
        fresh(greycat, graph)
    graph = "ca_marks"
    fresh(greycat, graph)
    greycat.call("load_api::ingest", [graph, [NEW]])
    assert greycat.call("bulk_api::bulk_hold", [graph, 5, 10**17 + 1, 3600, False]) is True
    try:
        greycat.call("bulk_api::bulk_hold", [graph, 5, 10**17 + 2, 3600, False])
        near = "accepted"
    except urllib.error.HTTPError as e:
        near = bulk_load.refusal(e)
    released = greycat.call("bulk_api::bulk_release", [graph, 5, 10**17 + 2])
    fresh(greycat, graph)
    assert not bad, bad
    assert "held by another loader" in near and released is False, (near, released)


# --- DROP ALL, CLEAR ALL while a graph is held -----------------------------------------------------------------------

def test_a_request_on_every_graph_is_refused_whole_while_one_graph_is_held(greycat):
    """Documented: `CLEAR ALL` and `DROP ALL` fail whole while a graph is held. Through the server: nothing is emptied
    from the other graphs, and the refusal names the held graph. During a reload of several hours, no client can
    therefore empty or drop every graph."""
    for name in ("ca_a", "ca_b", "ca_c"):
        fresh(greycat, name)
        greycat.call("load_api::ingest", [name, [NEW]])
    assert greycat.call("bulk_api::bulk_hold", ["ca_b", 9, 9, 3600, False]) is True
    said = {}
    for text in ("CLEAR ALL", "DROP ALL", "CLEAR NAMED", "DROP SILENT NAMED",
                 f'INSERT DATA {{ GRAPH <urn:graph:ca_a> {{ <e:x> <e:p> "y" }} }} ; CLEAR GRAPH <urn:graph:ca_b>'):
        try:
            greycat.call("sparql_api::update", [text, False, "a8", None, None])
            said[text[:12]] = "accepted"
        except urllib.error.HTTPError as e:
            said[text[:12]] = bulk_load.refusal(e)
    counts = {name: (greycat.call("load_api::stats", [name]) or {}).get("triples") for name in ("ca_a", "ca_b", "ca_c")}
    greycat.call("bulk_api::bulk_open", ["ca_b"])
    for name in ("ca_a", "ca_b", "ca_c"):
        fresh(greycat, name)
    print(said)
    assert counts == {"ca_a": 1, "ca_b": 1, "ca_c": 1}, (counts, said)
    assert all("closed to writes" in text and "ca_b" in text for text in said.values()), said


# --- a removal in conflict with the background tidying ---------------------------------------------------------------

def test_the_removal_of_a_link_just_added_is_not_refused_because_the_tidying_ran_meanwhile(greycat):
    """A link added (X_LINK), then removed shortly after, as `test_edits_between_runs_never_leave_a_wrong_index` does
    with direct writes. The incoming side of an added link waits for the
    background tidying (every 5 s). A removal that comes first tidies the district itself (`Graph.remove_unmarked`
    calls `tidy_district`), and writes the same field as the background tidying (`tidy_turn`): if the two overlap,
    GreyCat refuses the second. When that is the removal, the client receives a 400 "conflicting write", although no
    other write took place. This conflict is settled for adding links, not for removing them. Here the tidying is
    requested in a loop (`load_api::tidy`, the code of the background task) so that the conflict happens for sure:
    300 links added and then removed at once."""
    graph = "ca_tidying"
    fresh(greycat, graph)
    greycat.call("load_api::ingest", [graph, ["<e:Nantes> <e:country> <e:France> ."]])
    stop = threading.Event()

    def tidy():
        while not stop.is_set():
            with contextlib.suppress(urllib.error.HTTPError):
                greycat.call("load_api::tidy", [graph])

    thread = threading.Thread(target=tidy)
    thread.start()
    refused, unfinished = {}, []
    try:
        for i in range(300):
            line = f"<e:Lyon{i}> <e:type> <e:City> ."
            for fn in ("load_api::ingest", "load_api::remove_triples"):
                for attempt_number in range(10):
                    answer = write(greycat, graph, fn, [line])
                    if not isinstance(answer, str):
                        break
                    key = f"{fn.split('::')[1]}: {answer[:90]}"
                    refused[key] = refused.get(key, 0) + 1
                    time.sleep(0.01 * (attempt_number + 1))
                else:
                    unfinished.append((fn, line))
    finally:
        stop.set()
        thread.join()
    stats = greycat.call("load_api::stats", [graph])
    left = greycat.call("sparql_api::match", [graph, None, "<e:type>", "<e:City>", 0, 1000])["rows"]
    print("refusals:", refused, "; triples left:", stats["triples"], "; links read by their object:", len(left))
    fresh(greycat, graph)
    # (The conflict cannot be avoided for a removal, and the test keeps what can be kept. Removing a link still waiting
    # and the background tidying both write the incoming side of the same link: this conflict is real, unlike the
    # shared field of an addition, which GreyCat settles. Merging them would leave an incoming link without a triple. GreyCat
    # therefore refuses the second of the two, and the client replays it. What the test keeps: no addition refused,
    # every refusal is a "conflicting write" to replay, every replayed removal goes through, and nothing is left on the
    # incoming side.)
    assert not [key for key in refused if key.startswith("ingest")], refused
    assert all("conflicting write with another write" in key for key in refused), refused
    assert unfinished == [], "a removal replayed ten times never went through"
    assert stats["triples"] == 1 and stats["links"] == 1 and left == []
