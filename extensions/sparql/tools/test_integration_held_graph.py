"""The graph held during a load, end to end, against a real local GreyCat (free port). Both indexes, emptied then
loaded again and cut before any call, end right when the loader is launched again; a second loader that ends does not
reopen the graph of the first; the server refuses a SPARQL update that empties or replaces a held graph.
No real data.
The server folder can be given by HELD_GRAPH_SERVER_DIR (a copy of ../server), to run beside another suite."""
import contextlib
import json
import os
import random
import shutil
import signal
import subprocess
import threading
import time
import urllib.error
from pathlib import Path

import pytest

import bulk_load
from test_integration_out_of_order_runs import DATA, rows, sort, whole
from test_integration_dataset_switch import ELSEWHERE, OTHER, elsewhere
from test_integration_service_procedure import triples_of, word_gaps
from test_integration_loading import CutAfter, Fast, fresh, load, opener

SERVER = Path(os.environ.get("HELD_GRAPH_SERVER_DIR") or Path(__file__).resolve().parent.parent / "server")
NEW = '<e:Lyon> <e:note> "Confluence magnifique"@fr .'


@pytest.fixture(scope="module")
def greycat(tmp_path_factory):
    # (The module set-up goes through that of test_integration_loading, which tidies the server folder whatever
    # happens and fails, instead of skipping, if a store was left there)
    from test_integration_loading import running_greycat
    yield from running_greycat(tmp_path_factory)


class Dead(BaseException):
    """The loader is killed outright: no call leaves any more, not even the reopening of the graph."""


class Counting:
    """The tools client, counting its calls. `at`: the number of the call before which the loader is cut.
    `kill`: killed outright (nothing leaves afterwards); otherwise stopped by an error (the loader reopens the graph on
    its way out)."""

    def __init__(self, gc, at=None, kill=False):
        self.gc, self.at, self.kill, self.n, self.dead, self.names = gc, at, kill, 0, False, []

    def _step(self, fn):
        if self.dead:
            raise Dead
        self.n += 1
        self.names.append(fn)
        if self.at is not None and self.n == self.at:
            if self.kill:
                self.dead = True
                raise Dead
            self.at = None
            raise CutAfter

    def call(self, fn, args=(), timeout=1800):
        self._step(fn)
        return self.gc.call(fn, args, timeout)

    def call_task(self, fn, args=(), task_class="large", **more):
        self._step(fn)
        return self.gc.call_task(fn, args, task_class, **more)

    def put_file(self, *args, **more):
        if self.dead:
            raise Dead
        return self.gc.put_file(*args, **more)

    def delete_file(self, *args, **more):
        if self.dead:
            raise Dead
        return self.gc.delete_file(*args, **more)


def attempt(run):
    """None if the loader ends, otherwise what it says as it stops."""
    try:
        run()
    except urllib.error.HTTPError as e:
        return "refused: " + bulk_load.refusal(e)[:200]
    except Exception as e:  # noqa: BLE001
        return f"{type(e).__name__}: {str(e)[:200]}"
    return None


def write(greycat, graph, fn, lines):
    try:
        return greycat.call(fn, [graph, lines])
    except urllib.error.HTTPError as e:
        return "refused: " + bulk_load.refusal(e)[:120]


def bound_elsewhere(greycat, graph, files, tmp_path, keys=True):
    """A graph loaded from `files`, bound to another sorted set, its word index made another way, and its value index
    too when `keys`: the reload procedure proves it, then empties and reloads the word index (RELOAD_WORDS) and, when
    `keys`, the value index (RELOAD_VALUE_KEYS). Without `keys`, its value index is made as the sorted set makes it:
    a procedure that does not reload it leaves it right."""
    fresh(greycat, graph)
    other = elsewhere(files[1])
    if not keys:
        other["value_key"] = files[1]["value_key"]
    load(greycat, graph, (files[0], other), tmp_path, words=True, stamp=ELSEWHERE)


# --- both indexes emptied then loaded again, cut before each call, then launched again ------------------------------

def cut_then_launch_again(greycat, files, tmp_path, graph, at, kill, rng, size):
    """A live graph bound to another sorted set, RELOAD_VALUE_KEYS and RELOAD_WORDS, cut before call `at`. Then what an
    operator does: they reopen the graph by hand if the loader was killed, an undone write goes through (the graph is
    live), and they launch again with the same settings. Returns what is wrong at the end."""
    out, made = files
    bound_elsewhere(greycat, graph, files, tmp_path)
    client = Counting(greycat, at, kill)
    cut = "ended"
    try:
        bulk_load.load(client, graph, opener(out), [], lambda row: None, tmp_path, made, size=size, log=lambda _: None,
                       redo_keys=True, redo_words=True)
    except CutAfter:
        cut = "error"
    except Dead:
        cut = "killed"
    except bulk_load.Stop as stopped:
        # (Fail fast rule: cut while reopening, the loader does not end on "consistent", exit code 0, graph held. It
        # stops with a message giving the reason, and the launch below takes the hold over.)
        assert "was not reopened to writes by this loader" in str(stopped)
        cut = "stopped, graph reported held"
    before = client.names[-1] if client.names else "?"
    stats = greycat.call("load_api::stats", [graph])
    notes = [f"cut ({cut}) before call {at} ({before}), held: {stats['closed'] != 0}, loading: {not stats['values_indexed']}"]
    if cut == "error" and stats["closed"] != 0:
        notes.append("PROBLEM: stopped by an error, the graph stays held")
    if cut == "killed" and stats["closed"] != 0 and rng.random() < 0.5:
        assert greycat.call("bulk_api::bulk_open", [graph]) is True
        notes.append("reopened by hand")
    undone = rng.random() < 0.7
    if undone:
        added = write(greycat, graph, "load_api::ingest", [NEW])
        removed = write(greycat, graph, "load_api::remove_triples", [NEW]) if isinstance(added, dict) and added["added"] == 1 else "not applicable"
        notes.append(f"undone write: {added if isinstance(added, str) else 'added'}, {removed if isinstance(removed, str) else 'removed'}")
    outcomes = []
    problems = []
    left_held = greycat.call("load_api::stats", [graph])["closed"] != 0
    if left_held:
        # (The hold belongs to the launch that took it, and carries a lease. Launching again after a loader killed, or
        # cut at the very moment it reopens, is another launch: it would wait for the lease to end, then take the hold
        # over. The test does not wait five minutes: the operator says the loader is dead (TAKE_OVER_HOLD=1), and the new
        # launch takes the hold over at once, without the graph opening.)
        notes.append("graph left held by the killed launch: launched again with TAKE_OVER_HOLD=1")
    for _ in range(3):
        outcomes.append(attempt(lambda: bulk_load.load(greycat, graph, opener(out), [], lambda row: None, tmp_path, made, size=size,
                                                       log=lambda _: None, redo_keys=True, redo_words=True, force=left_held)))
        if outcomes[-1] is None:
            break
    notes.append(f"new launches: {outcomes}")
    if outcomes[-1] is not None:
        problems.append("no new launch succeeds")
    else:
        stats = greycat.call("load_api::stats", [graph])
        if stats["closed"] != 0:
            problems.append("the graph stays held after a launch that ended")
        problems += whole(greycat, graph, files)
        problems += word_gaps(greycat, graph, triples_of(DATA))
    fresh(greycat, graph)
    return notes, problems


# Each cut loads its starting graph again (a whole bulk load), then the cut launch and the new launch run: 5 to 8 s a
# cut on an Apple M4 workstation (10 cores, GreyCat 8.4.666), whatever the size of the slices.
# The whole procedure in slices of 1,000 lines is cut before each of its 26 calls; in slices of 3 lines, before 25 of
# its calls drawn at random. Each case sits in a class: pytest-xdist (--dist loadscope, scripts/verify.sh) makes each
# class a unit of its own, so the four cases run side by side, each on a process that starts its own GreyCat for the
# module, or one after the other on a shared process (each cut has a graph of its own name).
# Alone on that workstation, a case takes 152 to 211 s; its bound, 420 s, leaves about twice that for a machine loaded
# by the other processes of the suite.
SLICE, SMALL_SLICE = 1000, 3
CASE_TIMEOUT = 420


class TestBothIndexesCutByAnError:
    @pytest.mark.timeout(CASE_TIMEOUT)  # 182 s alone on the workstation, see above
    def test_both_indexes_emptied_and_reloaded_and_cut_before_any_call_end_right_after_a_new_launch(self, greycat, tmp_path_factory, tmp_path):
        both_indexes_cut(greycat, tmp_path_factory, tmp_path, kill=False, size=SLICE)


class TestBothIndexesCutByAnErrorInSmallSlices:
    @pytest.mark.timeout(CASE_TIMEOUT)  # 211 s alone on the workstation, see above
    def test_both_indexes_emptied_and_reloaded_and_cut_before_any_call_end_right_after_a_new_launch(self, greycat, tmp_path_factory, tmp_path):
        both_indexes_cut(greycat, tmp_path_factory, tmp_path, kill=False, size=SMALL_SLICE)


class TestBothIndexesCutByAKill:
    @pytest.mark.timeout(CASE_TIMEOUT)  # 152 s alone on the workstation, see above
    def test_both_indexes_emptied_and_reloaded_and_cut_before_any_call_end_right_after_a_new_launch(self, greycat, tmp_path_factory, tmp_path):
        both_indexes_cut(greycat, tmp_path_factory, tmp_path, kill=True, size=SLICE)


class TestBothIndexesCutByAKillInSmallSlices:
    @pytest.mark.timeout(CASE_TIMEOUT)  # 198 s alone on the workstation, see above
    def test_both_indexes_emptied_and_reloaded_and_cut_before_any_call_end_right_after_a_new_launch(self, greycat, tmp_path_factory, tmp_path):
        both_indexes_cut(greycat, tmp_path_factory, tmp_path, kill=True, size=SMALL_SLICE)


def both_indexes_cut(greycat, tmp_path_factory, tmp_path, kill, size):
    """Every check comes before an emptying, and every emptying has a new launch that succeeds. The whole procedure
    (hold, proof, two emptyings, two passes, finishes, reopening), in slices of `size` lines, cut by an error or by an
    outright kill: before each of its calls to GreyCat in slices of SLICE lines, before 25 of them drawn at random in
    slices of SMALL_SLICE lines."""
    files = sort(tmp_path_factory, DATA, words=True)
    rng = random.Random(7 + kill)
    counter = Counting(greycat)
    count = f"hg_count_{size}_{int(kill)}"
    bound_elsewhere(greycat, count, files, tmp_path)
    bulk_load.load(counter, count, opener(files[0]), [], lambda row: None, tmp_path, files[1], size=size, log=lambda _: None,
                   redo_keys=True, redo_words=True)
    assert whole(greycat, count, files) == []
    fresh(greycat, count)
    print(f"{counter.n} calls in a whole procedure in slices of {size} lines:", counter.names)
    every = range(1, counter.n + 1)
    bad = []
    for at in every if size == SLICE else sorted(rng.sample(every, 25)):
        notes, problems = cut_then_launch_again(greycat, files, tmp_path, f"hg_cut_{size}_{int(kill)}_{at}", at, kill, rng, size)
        if problems:
            bad.append((notes, problems))
            print("FAILURE", notes, problems)
    assert not bad, f"{len(bad)} cuts without a new launch that ends right"


# --- two loaders: the one that ends does not reopen the graph of the other -----------------------------------------

class Beside:
    """The client of the first loader. Just before its first word slice, a second loader is launched on the same
    graph and runs to its end; then ordinary writes arrive during the whole word pass."""

    def __init__(self, gc, second, writes, stop=None, wrote=None):
        self.gc, self.second, self.writes, self.done, self.seen, self.stop = gc, second, writes, False, {}, stop
        self.wrote = wrote  # set by the writer thread after its first write

    def call(self, fn, args=(), timeout=1800):
        if fn == "bulk_api::bulk_release" and self.stop is not None:
            # (The writes are stopped, and the last one waited for, before the first loader reopens its graph. Without
            # this the writer thread would still run between the reopening and the end of the test: a write accepted
            # at that moment, the graph rightly reopened, would count as "accepted while the loader was running" when
            # the loader ends before the thread's 400 writes. The test does not depend on who ends first.)
            self.stop.set()
            if self.writes.ident is not None:
                self.writes.join()
        return self.gc.call(fn, args, timeout)

    def call_task(self, fn, args=(), task_class="large", **more):
        if fn == "bulk_api::bulk_words" and not self.done:
            self.done = True
            self.seen["held before the second"] = self.gc.call("load_api::stats", [args[0]])["closed"] != 0
            self.seen["second loader"] = attempt(self.second)
            self.seen["held after the second"] = self.gc.call("load_api::stats", [args[0]])["closed"] != 0
            self.writes.start()
            # the word pass starts while the writes are already arriving
            if self.wrote is not None:
                assert self.wrote.wait(30), "the writer thread wrote nothing in 30 s"
        return self.gc.call_task(fn, args, task_class, **more)

    def __getattr__(self, name):
        return getattr(self.gc, name)


def many_values(count):
    return "".join(f'<e:v{i}> <e:label> "mot{i % 7} commun partout"@fr .\n' for i in range(count)).encode()


# The first test of the module also counts the start of its GreyCat, which can pass the suite's 30 s on a loaded
# machine.
@pytest.mark.timeout(120)  # the start of the module's GreyCat and two loaders on one graph
@pytest.mark.parametrize("same", [True, False], ids=["same_set", "other_set"])
def test_a_second_loader_that_ends_leaves_the_graph_of_the_first_held(greycat, tmp_path_factory, tmp_path, same):
    """Two loaders on one graph: a new launch made while the first still runs (same set), or a settings mistake
    (other set). The second stops, refused, and reopens the graph on its way out: `bulk_open` does not say for whom.
    The first is still loading the words, graph open: writes go through, and those that put a word into a list its
    slice is filling make that slice fail whole. The hold must prevent this."""
    nt = DATA + many_values(400)
    files = sort(tmp_path_factory, nt, words=True)
    other = sort(tmp_path_factory, OTHER, words=True)
    graph = f"hg_two_{int(same)}"
    fresh(greycat, graph)
    load(greycat, graph, files, tmp_path, words=True, size=1000)
    # another word split: the reload really empties the index
    again = dict(files[1], word_split=int(files[1].get("word_split", 0)) + 1)
    stop, wrote, accepted, refused = threading.Event(), threading.Event(), [], []

    def writer():
        n = 0
        while not stop.is_set() and n < 400:
            n += 1
            line = f'<e:w{n}> <e:label> "mot{n % 7} commun ailleurs"@fr .'
            answer = write(greycat, graph, "load_api::ingest", [line])
            (accepted if isinstance(answer, dict) else refused).append((line, answer))
            wrote.set()
            time.sleep(0.01)

    writes = threading.Thread(target=writer)
    second_set = (files[0], again) if same else other
    # (The second loader, refused, waits for the end of the first one's lease before asking again. The test does not
    # sleep five minutes: its wait lasts no time, it reads that the first is alive, and stops.)
    second = lambda: load(greycat, graph, second_set, tmp_path / "second", words=True, redo_words=True, size=50,  # noqa: E731
                          sleep=lambda _: None)
    (tmp_path / "second").mkdir()
    first = Beside(greycat, second, writes, stop, wrote)
    outcome = attempt(lambda: bulk_load.load(first, graph, opener(files[0]), [], lambda row: None, tmp_path, again, size=50,
                                             log=lambda _: None, redo_words=True))
    stop.set()
    if writes.ident is not None:
        writes.join()
    stats = greycat.call("load_api::stats", [graph])
    held_refusals = [a for _, a in refused if "held by a bulk load" in a]
    print("first loader:", outcome, "; seen:", first.seen, f"; writes accepted while it was running: {len(accepted)}, "
          f"refused: {len(refused)}, of which {len(held_refusals)} for a held graph; word index complete: {stats['words_indexed']}")
    held = triples_of(nt) + [tuple(line[:-2].split(" ", 2)) for line, _ in accepted]
    right = sorted(rows(greycat, graph, None, None, None)) == sorted(held)
    gaps = word_gaps(greycat, graph, held) if stats["words_indexed"] else ["word index missing"]
    print("triples right:", right, "; index gaps:", gaps[:3])
    fresh(greycat, graph)
    assert right
    assert first.seen["held before the second"] is True
    assert first.seen["held after the second"] is True, "the second loader reopened the graph the first one holds"
    assert not accepted, "writes were accepted into the graph while its loader was running"
    assert outcome is None and gaps == []


# --- a SPARQL update into a held graph, refused by the server ------------------------------------------------------

def test_a_sparql_update_that_empties_or_replaces_a_held_graph_is_refused_by_the_server(greycat, tmp_path_factory, tmp_path):
    """A graph held by its loader (here: killed outright just before emptying the index). Through SPARQL, `COPY … TO`
    is refused: otherwise it would replace the graph with a new, open one holding nothing of its set. The loader
    names the graph without angle brackets, SPARQL with them: it is the same graph."""
    files = sort(tmp_path_factory, DATA, words=True)
    graph = "hg_sparql"
    fresh(greycat, graph)
    fresh(greycat, "hg_source")
    load(greycat, graph, files, tmp_path, words=True, size=1000)
    assert greycat.call("load_api::ingest", ["hg_source", ['<e:x> <e:p> "autre"@fr .']])["added"] == 1
    # (the hold carries the mark of the launch)
    assert greycat.call("bulk_api::bulk_hold", [graph, bulk_load.stamp_of(files[1]), 1, 3600, False]) is True
    said = {}
    for text in (f'INSERT DATA {{ GRAPH <urn:graph:{graph}> {{ <e:x> <e:p> "y" }} }}',
                 f"COPY <urn:graph:hg_source> TO <urn:graph:{graph}>"):
        try:
            greycat.call("sparql_api::update", [text, False, "a7", None, None])
            said[text.split()[0]] = "accepted"
        except urllib.error.HTTPError as e:
            said[text.split()[0]] = "refused: " + bulk_load.refusal(e)[:60]
    stats = greycat.call("load_api::stats", [graph])
    left = rows(greycat, graph, None, None, None)
    print(said, "; held:", stats["closed"], "; triples:", len(left), "out of", len(triples_of(DATA)))
    fresh(greycat, graph)
    fresh(greycat, "hg_source")
    assert said["INSERT"].startswith("refused") and "held by a bulk load" in said["INSERT"]
    assert said["COPY"].startswith("refused"), "COPY replaced a graph held closed to writes"
    assert stats["closed"] != 0 and sorted(left) == sorted(triples_of(DATA))
