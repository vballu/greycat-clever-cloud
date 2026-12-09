"""The lost hold, end to end, against a real local GreyCat. A loader that has lost its hold does not empty the index
that another launch loaded, the next launch finishes the load while the last slice of a dead loader is still running,
and two holds requested at the same instant are never both granted. The second part of the file checks the calls
signed with the launch's mark: GreyCat itself refuses those of a launch that no longer holds the graph.

The test server runs in a copy of the server folder, in the test's temporary folder (class `Own` of
test_integration_recovery.py), with the service workers (settings.md): 8 workers, 6 for direct calls, 1 for
background tasks. Free port picked by the system, never 8080. No test depends on a duration: they wait for facts."""
import contextlib
import io
import json
import os
import signal
import threading
import time
import urllib.error

import pytest

import bulk_load
import common
import test_integration_recovery as recovery
import test_integration_loading as loading
import bulk_sort

SERVER = loading.SERVER
PASSWORD = recovery.PASSWORD
SERVICE = {"GREYCAT_WORKERS": "8", "GREYCAT_WORKERS_SMALL": "6", "GREYCAT_WORKERS_LARGE": "1"}


@pytest.fixture(scope="module")
def own(tmp_path_factory):
    if not (SERVER / "bin" / "greycat").exists():
        pytest.fail(recovery.NOT_INSTALLED)
    recovery.unblocked()
    server = recovery.Own(tmp_path_factory.mktemp("holding"), SERVICE)
    try:
        server.start()
        yield server
    finally:
        server.stop()


@pytest.fixture(scope="module")
def sorted_files(tmp_path_factory):
    out, work = tmp_path_factory.mktemp("sorted"), tmp_path_factory.mktemp("work")
    manifest = bulk_sort.sort_all(bulk_sort.triples(io.BytesIO(loading.NT)), out, work, log=lambda _: None)
    bulk_sort.words_into(manifest, out / "values.gz", out / "words.gz", work)
    return out, manifest


def launch(gc, graph, sorted_files, tmp_path, opener=None, size=2, **more):
    """Runs the loader as the automation application does with RELOAD_WORDS=1, on a set whose words.gz is split
    differently from the graph's word index.
    A client that raises `Killed` and sets `gc.dead`: the loader is killed outright, nothing runs afterwards, not even
    the reopening. Returns (counters or None, messages)."""
    out, manifest = sorted_files[0], recovery.changed(sorted_files[1])
    said, real = [], bulk_load.reopen

    def reopen(*args, **kwargs):
        if getattr(args[0], "dead", False):
            return False
        return real(*args, **kwargs)

    bulk_load.reopen = reopen
    try:
        stats = bulk_load.load(gc, graph, opener or loading.opener(out), [], lambda row: None, tmp_path, manifest, size=size,
                               log=said.append, redo_words=True, **more)
    except recovery.Killed:
        stats = None
    finally:
        bulk_load.reopen = real
    return stats, said


def loaded(gc, graph, sorted_files, tmp_path):
    """A graph loaded in full, word index included, bound to its set: no proof on the next launch."""
    gc.call("load_api::drop_graph", [graph])
    stats, _ = loading.load(gc, graph, sorted_files, tmp_path, words=True, size=2)
    assert stats["words_indexed"] is True and recovery.words_right(gc, graph) is True
    return stats


# --- a loader that has lost its hold does not empty the index ----------------------------------------------------

class Cut(loading.Fast):
    """The client of a loader cut off from GreyCat (or frozen) for a while: its heartbeats no longer get through.
    `told`: its heartbeat answered "false", the hold is no longer its own."""

    def __init__(self, *args, **kwargs):
        self.cut, self.told, self.teller = False, threading.Event(), None
        super().__init__(*args, **kwargs)

    def call(self, fn, args=(), timeout=1800):
        if fn == "bulk_api::bulk_beat":
            if self.cut:
                raise urllib.error.URLError("cut off from GreyCat")
            answer = super().call(fn, args, timeout)
            if answer is False:
                # the heartbeat thread that received "false": it records the loss, then stops
                self.teller = threading.current_thread()
                self.told.set()
            return answer
        return super().call(fn, args, timeout)


def test_a_loader_that_stayed_silent_longer_than_its_lease_does_not_empty_the_index_another_launch_loaded(own, sorted_files, tmp_path):
    """Loader A (RELOAD_WORDS=1) has decided to empty the word index, and downloads words.gz to check it first
    (several minutes on DBpedia). It is then cut off from GreyCat, or frozen, for longer than its lease. Another launch
    B, with the same settings, takes over its hold, empties the index, loads it again, declares it complete and
    reopens the graph. A comes back. Its heartbeat answers "false": it knows the hold is no longer its own (the test
    waits for this fact).
    A stops without changing anything, and the index that B loaded stays complete and answers."""
    a = Cut(f"http://127.0.0.1:{own.port}", password=PASSWORD)
    b, graph = own.client(), "lh_silent_emptying"
    loaded(b, graph, sorted_files, tmp_path)
    seen = {}

    @contextlib.contextmanager
    def opener(name):
        if name == "words.gz" and not seen:
            a.cut = True
            work = tmp_path / "b"
            work.mkdir()
            stats, said = launch(b, graph, sorted_files, work, lease=1)
            seen["b"] = stats
            seen["said"] = said
            seen["after_b"] = (b.call("load_api::stats", [graph]), recovery.words_right(b, graph))
            a.cut = False
            seen["told"] = a.told.wait(60)
            if seen["told"]:
                # the heartbeat thread records the loss just after the answer, then stops: its end means the loss is recorded
                a.teller.join(30)
                assert not a.teller.is_alive(), "A's heartbeat thread is still running 30 s after its \"false\""
        yield sorted_files[0] / name

    outcome = "finished"
    try:
        launch(a, graph, sorted_files, tmp_path, opener=opener, lease=1)
    except (bulk_load.Stop, common.TaskError) as e:
        outcome = str(e)[:120]
    stats, right = b.call("load_api::stats", [graph]), recovery.words_right(b, graph)
    print(f"Lost hold: B finished (index complete {seen['after_b'][0]['words_indexed']}, \"Nantes\" found {seen['after_b'][1]}); "
          f"A learnt that its hold was lost: {seen['told']}; A exits on \"{outcome}\"; then index complete {stats['words_indexed']}, "
          f"\"Nantes\" found {right}, closed {stats['closed']}")
    assert seen["b"] is not None and seen["after_b"][0]["words_indexed"] is True and seen["after_b"][1] is True
    assert seen["told"], "A's heartbeat never answered false"
    assert "no longer holds graph" in outcome, outcome
    assert stats["words_indexed"] is True and right is True, (
        f"A knew its hold was lost and emptied the index that B had just loaded: index complete {stats['words_indexed']}, "
        f"\"Nantes\" found by its word: {right}, graph open (closed = {stats['closed']}), no loader left")


# --- a loader killed outright during a long slice, then launched again with the same settings --------------------

class Orphan(loading.Fast):
    """The client of a loader killed outright just after launching its word slice number `at`. The slice, signed with
    the mark of its launch, stays in GreyCat, and lasts there: here it waits behind a 6 s task on the only background
    task worker (on a large dataset, a slice lasts from seconds for the words to many minutes for the proof)."""
    at, sent, dead, target, plug, task = 1, 0, False, "bulk_api::bulk_words", True, None

    def call_task(self, fn, args=(), task_class="large", **more):
        if fn == self.target:
            if self.sent == self.at:
                if self.plug:
                    common.post(f"{self.url}/diagnostic::wait", json.dumps([6]).encode(), self.token, 300, {"task": "large"})
                sent, signed = common.signed(fn, args)
                assert sent != fn, "the loader's slice carries no mark"
                self.task = common.post(f"{self.url}/{sent}", json.dumps(signed).encode(), self.token, 300, {"task": task_class})["task_id"]
                self.dead = True
                raise recovery.Killed
            self.sent += 1
        return super().call_task(fn, args, task_class, **more)

    def delete_file(self, path, timeout=60):
        # a process killed outright does not delete the file of its slice: the task will read it
        if not self.dead:
            super().delete_file(path, timeout)


def test_the_next_launch_finishes_the_load_while_the_last_slice_of_the_dead_loader_still_runs(own, sorted_files, tmp_path):
    """A loader is killed outright during its second word slice. The slice carries on in GreyCat. The automation
    application is launched again with the same settings: the next launch waits for the lease to end, takes over the hold, reads
    where GreyCat stands (the dead loader's slice has not finished), and sends the same slice. No action is needed
    from the operator.
    The next launch finishes the load, with the graph closed to the end. The same case after a
    loss of GreyCat goes through `moved_on`."""
    dead = Orphan(f"http://127.0.0.1:{own.port}", password=PASSWORD)
    gc, graph = own.client(), "lh_orphan_slice"
    loaded(gc, graph, sorted_files, tmp_path)
    stats, _ = launch(dead, graph, sorted_files, tmp_path, lease=1)
    assert stats is None and dead.dead and gc.call("load_api::stats", [graph])["closed"] != 0
    assert gc.call("bulk_api::bulk_progress", [graph])["words"] == 2
    work = tmp_path / "next"
    work.mkdir()
    outcome, stats = "finished", None
    try:
        stats, said = launch(gc, graph, sorted_files, work, lease=1)
    except (bulk_load.Stop, common.TaskError) as e:
        outcome = str(e)[:200]
    after, progress = gc.call("load_api::stats", [graph]), gc.call("bulk_api::bulk_progress", [graph])
    print(f"Next launch after a dead loader: it exits on \"{outcome}\"; then closed {after['closed']}, word index complete {after['words_indexed']}, "
          f"{progress['words']} word lines out of {sorted_files[1]['words']}")
    # clean-up: one more launch finishes the load (the known way out), so as not to leave the graph half done
    with contextlib.suppress(bulk_load.Stop, common.TaskError):
        launch(gc, graph, sorted_files, tmp_path / "next", lease=1)
    assert outcome == "finished" and stats is not None and stats["words_indexed"] is True, (
        f"the next launch after a loader killed outright stops on \"{outcome}\"; graph reopened (closed = {after['closed']}), word "
        f"index complete: {after['words_indexed']}, {progress['words']} lines out of {sorted_files[1]['words']}: one more launch is needed, by hand")


def test_the_launch_after_that_one_finishes_the_load(own, sorted_files, tmp_path):
    """The known way out. After the previous test, the graph is complete and open."""
    gc, graph = own.client(), "lh_orphan_slice"
    stats = gc.call("load_api::stats", [graph])
    assert stats["closed"] == 0 and stats["words_indexed"] is True and recovery.words_right(gc, graph) is True
    assert loading.triples_of(gc, graph) == loading.EXPECTED


def test_the_next_launch_carries_on_with_the_proof_while_the_last_proof_slice_of_the_dead_loader_was_still_waiting(own, sorted_files, tmp_path):
    """The same case during the proof. The dead loader's proof slice waits for its turn on the only background task
    worker (another task occupies it: the loader of another graph, for example). The next launch takes over the hold,
    reads how far the proof has got, and sends the same slice. The graph does not open between the death and the next
    launch: no write gets in, and the proof remains valid.
    The next launch carries on with the proof, graph closed. (A proof slice of the dead loader
    already running is refused by GreyCat at its end, since it writes the same field as the takeover:
    `test_a_running_proof_slice_of_the_dead_loader_is_refused_and_the_next_launch_carries_on` covers that case.)"""
    dead = Orphan(f"http://127.0.0.1:{own.port}", password=PASSWORD)
    dead.target = "bulk_api::bulk_adopt_terms"
    gc, graph = own.client(), "lh_orphan_proof"
    recovery.loaded_then_unbound(gc, graph, sorted_files, tmp_path)
    stats, _ = launch(dead, graph, sorted_files, tmp_path, lease=1)
    assert stats is None and dead.dead and gc.call("load_api::stats", [graph])["closed"] != 0
    assert gc.call("bulk_api::bulk_progress", [graph])["adopt_terms"] == 2
    work = tmp_path / "next"
    work.mkdir()
    outcome, stats = "finished", None
    try:
        stats, said = launch(gc, graph, sorted_files, work, lease=1)
    except (bulk_load.Stop, common.TaskError) as e:
        outcome = str(e)[:200]
    after, progress = gc.call("load_api::stats", [graph]), gc.call("bulk_api::bulk_progress", [graph])
    between = recovery.write(gc, graph)
    print(f"Next launch after a dead loader, proof: it exits on \"{outcome}\"; then closed {after['closed']}, proof under way for set "
          f"{progress['adopting']}, {progress['adopt_terms']} addresses compared; a write afterwards: {between}")
    assert outcome == "finished" and stats is not None, (
        f"the next launch stops on \"{outcome}\" and reopens the graph in the middle of the proof (closed = {after['closed']}); "
        f"a write afterwards is {between}")


# Sorting 600,000 triples, loading them, then two proofs in slices: with the processors saturated, past the suite's
# 30 s timeout.
@pytest.mark.timeout(120)  # twice the duration with the processors saturated
def test_a_running_proof_slice_of_the_dead_loader_is_refused_and_the_next_launch_carries_on(own, tmp_path_factory, tmp_path):
    """The case of a large dataset, where every proof slice lasts longer than the lease. The loader is
    killed outright during its second proof slice, which runs in GreyCat (the test waits to see it running). The next
    launch takes over the hold while it runs (TAKE_OVER_HOLD=1, so as not to depend on the length of the lease).
    The dead loader's slice must be refused at its end (it wrote the same field as the takeover), and the next launch
    must carry on with the proof without stopping. Skipped if the slice finishes before the takeover on this machine."""
    count = 600000
    source = "".join(f'<e:s{i:07d}> <e:p> "v{i}" .\n' for i in range(count)).encode()
    out, work = tmp_path_factory.mktemp("sorted_proof_lh"), tmp_path_factory.mktemp("work_proof_lh")
    manifest = bulk_sort.sort_all(bulk_sort.triples(io.BytesIO(source)), out, work, log=lambda _: None)
    bulk_sort.words_into(manifest, out / "values.gz", out / "words.gz", work)
    files = (out, manifest)
    dead = Orphan(f"http://127.0.0.1:{own.port}", password=PASSWORD)
    dead.target, dead.plug = "bulk_api::bulk_adopt_terms", False
    gc, graph = own.client(), "lh_proof_running"
    gc.call("load_api::drop_graph", [graph])
    try:
        loading.load(gc, graph, files, tmp_path, words=True, stamp=4242, size=1000000)
        half = manifest["addresses"] // 2
        stats, _ = launch(dead, graph, files, tmp_path, size=half, lease=3600)
        assert stats is None and dead.dead and dead.task is not None
        deadline, status = time.time() + 30, "waiting"
        while status == "waiting" and time.time() < deadline:
            status = gc.call("load_api::task_states", [[dead.task]])[0]["status"]
        work2 = tmp_path / "next"
        work2.mkdir()
        outcome, stats = "finished", None
        hold_at = {}
        real = gc.call

        def call(fn, args=(), timeout=1800):
            answer = real(fn, args, timeout)
            if fn == "bulk_api::bulk_hold" and not hold_at:
                hold_at["status"] = real("load_api::task_states", [[dead.task]])[0]["status"]
            return answer

        gc.call = call
        try:
            stats, said = launch(gc, graph, files, work2, size=half, lease=3600, force=True)
        except (bulk_load.Stop, common.TaskError) as e:
            outcome = str(e)[:200]
        finally:
            gc.call = real
        orphan = gc.call("load_api::task_states", [[dead.task]])[0]
        try:
            result = json.dumps(gc.get(f"files/{gc.user}/tasks/{dead.task}/result.gcb?json"))[:160]
        except urllib.error.HTTPError as e:
            result = f"HTTP {e.code}"
        print(f"Next launch after a dead loader, proof running: dead loader's slice \"{status}\" before the next launch, \"{hold_at.get('status')}\" "
              f"just after the hold was taken over, then \"{orphan['status']}\": {result}; the next launch exits on \"{outcome}\"")
        if status != "running" or hold_at.get("status") != "running":
            pytest.skip("timing: the dead loader's slice was not running when the hold was taken over: too short on this machine")
        assert orphan["status"] == "error" and "fusion" in result, "the dead loader's slice, running during the takeover, was not refused"
        assert outcome == "finished" and stats is not None and stats["closed"] == 0 and stats["words_indexed"] is True
    finally:
        with contextlib.suppress(Exception):
            gc.call("bulk_api::bulk_open", [graph])
        gc.call("load_api::drop_graph", [graph])


# --- two holds requested at the same instant, heartbeats during slices that write -------------------------------

def test_two_holds_requested_at_the_same_instant_are_never_both_granted(own, sorted_files, tmp_path):
    """Two launches request the hold of the same open graph at the same instant, forty times. GreyCat must never
    answer "true" to both: each would believe itself the holder until its first heartbeat."""
    gc, graph = own.client(), "lh_two_takes"
    loaded(gc, graph, sorted_files, tmp_path)
    both, outcomes = 0, {}
    for turn in range(40):
        gate, answers = threading.Barrier(2), {}

        def ask(mark):
            client = clients[mark]
            gate.wait(30)
            try:
                answers[mark] = client.call("bulk_api::bulk_hold", [graph, 7, mark, 60, False])
            except urllib.error.HTTPError as e:
                answers[mark] = bulk_load.refusal(e)[:60]

        clients = {1: gc, 2: gc}
        threads = [threading.Thread(target=ask, args=(mark,)) for mark in (1, 2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        granted = [mark for mark, answer in answers.items() if answer is True]
        both += len(granted) == 2
        for answer in answers.values():
            key = "true" if answer is True else answer[:40]
            outcomes[key] = outcomes.get(key, 0) + 1
        assert gc.call("bulk_api::bulk_open", [graph]) is True
    print(f"two holds at the same instant, 40 rounds: granted to both {both} times; answers: {outcomes}")
    assert both == 0, f"hold granted to both launches {both} times out of 40"


class Beating(loading.Fast):
    """A client that sends a heartbeat at every read of a task's status: as many heartbeats as possible during the
    slices."""
    held, beats, false = None, 0, 0

    def call(self, fn, args=(), timeout=1800):
        if fn == "bulk_api::bulk_hold":
            self.held = list(args[:3])
        if fn == "bulk_api::bulk_release":
            self.held = None
        if fn == "load_api::task_states" and self.held:
            answer = super().call("bulk_api::bulk_beat", self.held, 30)
            self.beats += 1
            self.false += answer is not True
        return super().call(fn, args, timeout)


def test_heartbeats_sent_during_slices_that_write_lose_no_count(own, tmp_path_factory, tmp_path):
    """The heartbeat writes a field of the graph; a value or link slice writes its counters in the same object. The
    GCL tests cover a proof slice, which does not write the counters. Here a whole load of 240,000 triples, with
    a heartbeat at every status read: no refusal, counters and passes as expected."""
    count = 120000
    source = "".join(f'<e:s{i:06d}> <e:p> "value {i}" .\n<e:s{i:06d}> <e:q> <e:s{(i * 7) % count:06d}> .\n' for i in range(count)).encode()
    out, work = tmp_path_factory.mktemp("sorted_heartbeats_lh"), tmp_path_factory.mktemp("work_heartbeats_lh")
    manifest = bulk_sort.sort_all(bulk_sort.triples(io.BytesIO(source)), out, work, log=lambda _: None)
    bulk_sort.words_into(manifest, out / "values.gz", out / "words.gz", work)
    gc, graph = Beating(f"http://127.0.0.1:{own.port}", password=PASSWORD), "lh_heartbeats"
    gc.call("load_api::drop_graph", [graph])
    try:
        stats, written = loading.load(gc, graph, (out, manifest), tmp_path, words=True, size=1000000, lease=3600)
        progress = gc.call("bulk_api::bulk_progress", [graph])
        print(f"heartbeats during a load of {manifest['triples']} triples: {gc.beats}, {gc.false} of them refused")
        assert gc.beats > 0 and gc.false == 0
        assert bulk_load.check(stats, manifest, True) == [] and bulk_load.check_passes(progress, manifest, True) == []
    finally:
        gc.call("load_api::drop_graph", [graph])


# --- GreyCat killed outright (KILL) during a task ---------------------------------------------------------------

def test_a_task_cut_by_a_greycat_killed_outright_is_lost_neither_ended_nor_late(tmp_path_factory):
    """An orderly stop of GreyCat during a task leaves it in "error", with a stack and no message. Here GreyCat is
    killed outright (KILL, the out-of-memory killer) during a 222 MB task, then started again on the same store and
    the same port. `call_task` raises `TaskLost` or a network failure, which `steady` resumes. Never
    a result, never "still running" for two hours."""
    if not (SERVER / "bin" / "greycat").exists():
        pytest.fail(recovery.NOT_INSTALLED)
    recovery.unblocked()
    root = tmp_path_factory.mktemp("holding_killed")
    server = recovery.Own(root, SERVICE)
    back, seen = threading.Thread(target=lambda: server.start()), {}
    try:
        gc = server.start()
        line = ("A text of a few words to keep the folding busy " * 3).encode() + b"\n"
        path = gc.put_file("import/large", line * 1500000)

        class Killing(loading.Fast):
            def call(self, fn, args=(), timeout=1800):
                answer = super().call(fn, args, timeout)
                if fn == "load_api::task_states" and "killed" not in seen and answer and answer[0] and answer[0]["status"] == "running":
                    # the launcher's file (gcdata.protected.<mark>, in the server folder, beside the keeper's own
                    # files .stop and .said): one writer per line, its process ID first, then its start time; the last
                    # line is the GreyCat of the run
                    lines = next(server.home.glob("gcdata.protected." + "[0-9a-f]" * 32)).read_text().splitlines()
                    pids = [int(line.split()[0]) for line in lines if line.strip()]
                    seen["killed"] = pids[-1]
                    os.kill(pids[-1], signal.SIGKILL)
                    process, server.process = server.process, None
                    process.wait(timeout=60)
                    deadline = time.time() + 60
                    while loading.group_lives(process.pid) and time.time() < deadline:
                        time.sleep(0.2)
                    loading.STOPS.append((process.pid, 0.0, False))
                    loading.LIVE.pop(process.pid, None)
                    back.start()
                return answer

        client = Killing(f"http://127.0.0.1:{server.port}", password=PASSWORD)
        try:
            result = common.GreyCat.call_task(client, "bulk_api::bulk_fold", [path], timeout=120, poll=0.1, patience=120)
            seen["outcome"] = f"result returned: {str(result)[:80]}"
        except common.TaskLost as e:
            seen["outcome"] = "TaskLost"
            seen["text"] = str(e)
        except Exception as e:  # noqa: BLE001
            seen["outcome"] = type(e).__name__
            seen["text"] = str(e)
            seen["passing"] = bulk_load.lost_greycat(e)
        print(f"GreyCat killed outright during a task: {seen}")
        assert "killed" in seen, "the task was never seen running"
        assert seen["outcome"] == "TaskLost" or seen.get("passing") is True, seen
    finally:
        if back.ident is not None:
            back.join(120)
        server.stop()


# =====================================================================================================================
# Second part: the signed calls.
# The hard guarantee comes from GreyCat: every call the loader makes while the graph is held carries its launch's
# mark, and GreyCat refuses the call of a launch that does not hold the graph. The tests above go through a loader that
# learns of the loss through its heartbeat. Here: a loader that learns nothing, and the signed slices of a dead loader.
# =====================================================================================================================

class Deaf(Cut):
    """The client of a loader whose heartbeats no longer get through at all once it is cut off: it never learns
    through them that its hold is lost. Its other calls do get through. `refused`: what GreyCat refused."""

    def __init__(self, *args, **kwargs):
        self.deaf, self.refused, self.sent = False, [], []
        super().__init__(*args, **kwargs)

    def call(self, fn, args=(), timeout=1800):
        if fn == "bulk_api::bulk_beat" and self.deaf:
            raise urllib.error.URLError("cut off from GreyCat")
        return super().call(fn, args, timeout)

    def call_task(self, fn, args=(), task_class="large", **more):
        self.sent.append((fn, getattr(args, "mark", None)))
        try:
            return super().call_task(fn, args, task_class, **more)
        except common.TaskError as e:
            self.refused.append((fn, e.said))
            raise


def test_greycat_itself_refuses_the_emptying_of_a_loader_that_never_learnt_it_lost_its_hold(own, sorted_files, tmp_path):
    """The case of the file's first test, without the loader's cooperation. A has decided to empty the word index. It
    is cut off from GreyCat for its heartbeats, and stays so: it will never learn through them that its hold is lost.
    B takes over the hold, empties, reloads, declares complete and reopens. A then requests its emptying, signed with
    its mark. GreyCat refuses it ("hold-lost"), within the emptying's transaction: B's index stays complete and
    answers. A recognises the refusal, stops, and requests no reopening."""
    a = Deaf(f"http://127.0.0.1:{own.port}", password=PASSWORD)
    b, graph = own.client(), "lh_deaf"
    loaded(b, graph, sorted_files, tmp_path)
    seen, released = {}, []
    real = a.call

    def call(fn, args=(), timeout=1800):
        if fn == "bulk_api::bulk_release":
            released.append(list(args))
        return real(fn, args, timeout)

    a.call = call

    @contextlib.contextmanager
    def opener(name):
        if name == "words.gz" and not seen:
            a.cut = a.deaf = True
            work = tmp_path / "b"
            work.mkdir()
            seen["b"], _ = launch(b, graph, sorted_files, work, lease=1)
            seen["after_b"] = (b.call("load_api::stats", [graph]), recovery.words_right(b, graph))
            # a third launch now holds the graph closed: A does not find it open
            seen["c"] = b.call("bulk_api::bulk_hold", [graph, bulk_load.stamp_of(sorted_files[1]), 31, 3600, False])
        yield sorted_files[0] / name

    outcome, said = "finished", []
    try:
        _, said = launch(a, graph, sorted_files, tmp_path, opener=opener, lease=1)
    except bulk_load.Stop as e:
        outcome = str(e)
    stats, right = b.call("load_api::stats", [graph]), recovery.words_right(b, graph)
    print(f"Lost hold, without cooperation: A exits on \"{outcome[:110]}\"; GreyCat refusals: {[(fn, (text or '')[:40]) for fn, text in a.refused]}; "
          f"index complete {stats['words_indexed']}, \"Nantes\" found {right}, closed {stats['closed']}")
    try:
        assert seen["b"] is not None and seen["after_b"][0]["words_indexed"] is True and seen["after_b"][1] is True and seen["c"] is True
        assert not a.told.is_set(), "the test wants a loader that has learnt nothing through its heartbeats"
        assert any(fn == "bulk_api::bulk_reset_words" and mark is not None for fn, mark in a.sent), "A's emptying was sent without a mark"
        assert [fn for fn, _ in a.refused] == ["bulk_api::bulk_reset_words"] and a.refused[0][1].startswith("hold-lost: ")
        assert isinstance(outcome, str) and "no longer holds graph" in outcome and "GreyCat refused bulk_api::bulk_reset_words" in outcome
        assert stats["words_indexed"] is True and right is True, "the index that B had loaded was emptied"
        assert released == [], f"A requested the reopening of a graph that is no longer its own: {released}"
        assert stats["closed"] != 0, "the third launch's graph was reopened"
    finally:
        assert b.call("bulk_api::bulk_release", [graph, bulk_load.stamp_of(sorted_files[1]), 31]) is True
        b.call("load_api::drop_graph", [graph])


def outcome_of(gc, task):
    """The state of a task, and what GreyCat said about it."""
    status = gc.call("load_api::task_states", [[task]])[0]["status"]
    try:
        return status, json.dumps(gc.get(f"files/{gc.user}/tasks/{task}/result.gcb?json"), ensure_ascii=False)[:200]
    except urllib.error.HTTPError as e:
        return status, f"HTTP {e.code}"


@pytest.mark.parametrize("target", ["bulk_api::bulk_words", "bulk_api::bulk_adopt_terms"])
def test_the_signed_waiting_slice_of_a_dead_loader_is_refused_by_greycat_and_the_next_launch_simply_carries_on(own, sorted_files, tmp_path, target):
    """The slice of a dead loader. Its slice was waiting for its turn in GreyCat when the next launch took over
    the hold. It carries the dead loader's mark: GreyCat refuses it when it arrives ("hold-lost"), and it writes
    nothing. The next launch's slice is then the next one: no slice refused, no retry, and the graph stays closed to
    the end. For the words and for the proof.
    The next launch uses TAKE_OVER_HOLD (it does not wait for a lease). Skipped if the dead loader's slice was no longer
    waiting when the hold was taken over on this machine."""
    dead = Orphan(f"http://127.0.0.1:{own.port}", password=PASSWORD)
    dead.target = target
    gc, graph = own.client(), "lh_signed_orphan_" + target.rsplit("_", 1)[-1]
    if "adopt" in target:
        recovery.loaded_then_unbound(gc, graph, sorted_files, tmp_path)
    else:
        loaded(gc, graph, sorted_files, tmp_path)
    stats, _ = launch(dead, graph, sorted_files, tmp_path, lease=3600)
    assert stats is None and dead.dead and dead.task is not None
    at_hold, real = {}, gc.call

    def call(fn, args=(), timeout=1800):
        answer = real(fn, args, timeout)
        if fn == "bulk_api::bulk_hold" and not at_hold:
            at_hold["status"] = real("load_api::task_states", [[dead.task]])[0]["status"]
        return answer

    gc.call = call
    work = tmp_path / "next"
    work.mkdir()
    try:
        stats, said = launch(gc, graph, sorted_files, work, lease=3600, force=True)
    finally:
        gc.call = real
    status, result = outcome_of(gc, dead.task)
    print(f"Next launch after a dead loader, signed slice waiting ({target}): \"{at_hold.get('status')}\" at the takeover, then \"{status}\": {result}")
    try:
        if at_hold.get("status") != "waiting":
            pytest.skip("timing: the dead loader's slice was no longer waiting when the hold was taken over: machine too slow for this case")
        assert status == "error" and "hold-lost: " in result, "the dead loader's signed slice was not refused by GreyCat"
        assert stats is not None and stats["closed"] == 0 and stats["words_indexed"] is True and recovery.words_right(gc, graph) is True
        assert not any("slice refused" in line for line in said), "the next launch had no refused slice: nothing to retry"
        assert loading.triples_of(gc, graph) == loading.EXPECTED
    finally:
        with contextlib.suppress(Exception):
            gc.call("bulk_api::bulk_open", [graph])
        gc.call("load_api::drop_graph", [graph])


# With the start of the module's GreyCat, this test can pass the suite's 30 s on a loaded machine.
@pytest.mark.timeout(120)  # a 6 s task held in GreyCat, a dead loader's slice and the takeover of its hold
def test_the_signed_slice_of_a_dead_loader_running_when_its_hold_was_taken_over_writes_nothing(own, tmp_path_factory, tmp_path):
    """The same case, with the dead loader's slice already running when the next launch takes over the hold. A
    signed call writes the same number as the hold (`Bulk::held`): GreyCat refuses in full whichever of the two
    transactions finishes second. The dead loader's word slice, which writes after the takeover and would otherwise
    collide with nothing, ends in "fusion" and writes nothing; the next launch finishes the load. Skipped if the slice
    finishes before the takeover on this machine."""
    count = 400000
    source = "".join(f'<e:s{i:07d}> <e:p> "word{i} common" .\n' for i in range(count)).encode()
    out, work = tmp_path_factory.mktemp("sorted_words_lh"), tmp_path_factory.mktemp("work_words_lh")
    manifest = bulk_sort.sort_all(bulk_sort.triples(io.BytesIO(source)), out, work, log=lambda _: None)
    bulk_sort.words_into(manifest, out / "values.gz", out / "words.gz", work)
    files = (out, manifest)
    dead = Orphan(f"http://127.0.0.1:{own.port}", password=PASSWORD)
    dead.target, dead.plug, dead.at = "bulk_api::bulk_words", False, 0
    gc, graph = own.client(), "lh_words_running"
    gc.call("load_api::drop_graph", [graph])
    try:
        loading.load(gc, graph, files, tmp_path, words=True, size=1000000)
        stats, _ = launch(dead, graph, files, tmp_path, size=1000000, lease=3600)
        assert stats is None and dead.dead and dead.task is not None
        deadline, status = time.time() + 30, "waiting"
        while status == "waiting" and time.time() < deadline:
            status = gc.call("load_api::task_states", [[dead.task]])[0]["status"]
        at_hold, real = {}, gc.call

        def call(fn, args=(), timeout=1800):
            answer = real(fn, args, timeout)
            if fn == "bulk_api::bulk_hold" and not at_hold:
                at_hold["status"] = real("load_api::task_states", [[dead.task]])[0]["status"]
            return answer

        gc.call = call
        work2 = tmp_path / "next"
        work2.mkdir()
        try:
            stats, said = launch(gc, graph, files, work2, size=1000000, lease=3600, force=True)
        finally:
            gc.call = real
        status_after, result = outcome_of(gc, dead.task)
        progress = gc.call("bulk_api::bulk_progress", [graph])
        print(f"Next launch after a dead loader, signed word slice running: \"{status}\" before the next launch, \"{at_hold.get('status')}\" just after "
              f"the takeover, then \"{status_after}\": {result}; retries by the next launch: {sum('slice refused' in line for line in said)}")
        if status != "running" or at_hold.get("status") != "running":
            pytest.skip("timing: the dead loader's slice was not running when the hold was taken over: too short on this machine")
        assert status_after == "error" and "fusion" in result, "the dead loader's signed slice, running during the takeover, wrote"
        assert stats is not None and stats["closed"] == 0 and stats["words_indexed"] is True
        assert bulk_load.check_passes(progress, recovery.changed(manifest), True) == []
    finally:
        with contextlib.suppress(Exception):
            gc.call("bulk_api::bulk_open", [graph])
        gc.call("load_api::drop_graph", [graph])


def test_the_signed_calls_of_a_whole_load_are_accepted_and_the_same_calls_under_another_mark_are_not(own, sorted_files, tmp_path):
    """Through a real GreyCat, the signed functions as the client calls them: the current loader loads a whole graph
    through them (no unmarked call among those that write), and each one refuses a call made under a mark other than
    the hold's, with the same refusal, as a direct call as well as a background task."""
    class Noting(loading.Fast):
        direct, tasks = [], []

        def call(self, fn, args=(), timeout=1800):
            self.direct.append((fn, getattr(args, "mark", None)))
            return super().call(fn, args, timeout)

        def call_task(self, fn, args=(), task_class="large", **more):
            self.tasks.append((fn, getattr(args, "mark", None)))
            return super().call_task(fn, args, task_class, **more)

    gc, graph = Noting(f"http://127.0.0.1:{own.port}", password=PASSWORD), "lh_all_signed"
    gc.call("load_api::drop_graph", [graph])
    said = []
    stats, _ = loading.load(gc, graph, sorted_files, tmp_path, words=True, size=2, log=said.append, objects=True)
    assert stats["words_indexed"] is True and stats["objects_indexed"] is True and stats["closed"] == 0
    assert loading.triples_of(gc, graph) == loading.EXPECTED
    unsigned = {fn for fn, mark in gc.direct + gc.tasks if mark is None and common.signable(fn)}
    assert unsigned == set(), f"calls sent without a mark: {unsigned}"
    assert {fn for fn, mark in gc.tasks if mark is not None} >= {f"bulk_api::{name}" for name in common.HELD_SLICES if "adopt" not in name}
    # the hold is under mark 41: every call signed 42 is refused, and writes nothing
    stamp = bulk_load.stamp_of(sorted_files[1])
    assert gc.call("bulk_api::bulk_hold", [graph, stamp, 41, 3600, False]) is True
    try:
        before = gc.call("bulk_api::bulk_progress", [graph])
        path = gc.put_file("import/lh_refusal", b"1\t2\n")
        for name in common.HELD_SLICES:
            with pytest.raises(common.TaskError) as refused:
                gc.call_task(f"bulk_api::{name}", common.Signed([graph, path, 0, stamp], 42))
            assert refused.value.said.startswith(common.LOST_HEAD), name
        for name in common.HELD_STEPS:
            with pytest.raises(urllib.error.HTTPError) as refused:
                gc.call(f"bulk_api::{name}", common.Signed([graph, stamp], 42))
            assert refused.value.code == 400 and bulk_load.said(refused.value).startswith(common.LOST_HEAD), name
        for name, args in (("bulk_expect", [graph, stamp, "words", 1, 0]), ("bulk_adopt", [graph, 1, 1, 1, 0, stamp])):
            with pytest.raises(urllib.error.HTTPError) as refused:
                gc.call(f"bulk_api::{name}", common.Signed(args, 42))
            assert bulk_load.said(refused.value).startswith(common.LOST_HEAD), name
        assert gc.call("bulk_api::bulk_progress", [graph]) == before and recovery.words_right(gc, graph) is True
        # the mark that holds the graph gets through
        assert gc.call("bulk_api::bulk_expect", common.Signed([graph, stamp, "words", sorted_files[1]["words"], 0], 41)) is True
    finally:
        assert gc.call("bulk_api::bulk_release", [graph, stamp, 41]) is True
        gc.call("load_api::drop_graph", [graph])
