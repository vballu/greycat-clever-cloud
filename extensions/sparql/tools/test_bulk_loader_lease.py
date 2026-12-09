"""Bulk loader and verification, without GreyCat: the lease of the hold and the signed calls. A loader that has lost
its hold writes nothing more, a new launch waits for the lease to run out, a signal while a hold is being taken over
reopens the graph, the time allowed to a task is measured in time, the settings are read before anything else, and
the probes of the verification retry a momentary failure. The second part of the file checks the calls signed with
the mark of the launch.
No test depends on a duration: they wait for facts, with wide bounds.

Two ways of calling the code are specific to these tests:
- the load receives the load client (`bulk_load.SignedClient`), through which every call made while the graph is
  held goes. It is the client that checks the hold before each signed call, not a check added in front of each
  action;
- `call_task` receives the test clock. The bound is measured on that clock: the test must supply its own."""
import io
import json
import threading
import time
import urllib.error

import pytest

import bulk_load
import common
import verify
from test_bulk_load import EMPTY_COUNTS, FINISHED, MANIFEST, MANIFEST_OBJECTS, Doors, brisk, proof_opener
from test_bulk_load import STATS as FULL_STATS


def refusal(message, code=400):
    return urllib.error.HTTPError("http://greycat.invalid", code, "refused", None, io.BytesIO(json.dumps({"message": message}).encode()))


# --- a loader that has lost its hold writes nothing more ------------------------------------------------------------

def test_a_loader_that_lost_its_hold_empties_no_index(tmp_path):
    """Loader A stays silent for longer than its lease. Another launch B takes its hold over. A's heartbeat is
    answered "false": `hold.lost` is set. Between two slices, A also takes actions that are not slices: emptying an
    index (`bulk_reset_words`), ending the proof, announcements, declarations of the end.
    A loader that knows its hold is lost empties nothing."""
    gc = Doors(FINISHED)
    hold = bulk_load.Hold(gc, "g", bulk_load.stamp_of(MANIFEST), 11, lease=300, log=lambda _: None)
    hold.lost.set()  # what the heartbeat thread records when `bulk_beat` answers false
    with pytest.raises(bulk_load.Stop, match="no longer holds graph"):
        bulk_load._load(bulk_load.SignedClient(gc, hold), "g", proof_opener(tmp_path), [], lambda row: None, tmp_path, MANIFEST, True, 4,
                        "large", lambda _: None, bulk_load.stamp_of(MANIFEST), False, True, hold.check)
    emptied = [fn for fn in gc.calls if "reset" in fn]
    written = [fn for fn in gc.calls if fn not in ("bulk_api::bulk_progress", "load_api::stats")]
    assert emptied == [], f"hold lost, and the loader still emptied: {emptied} (actions taken: {written})"


def test_a_loader_that_lost_its_hold_sends_no_slice(tmp_path):
    """The slice itself is not sent either."""
    gc = Doors(FINISHED)
    hold = bulk_load.Hold(gc, "g", bulk_load.stamp_of(MANIFEST), 11, lease=300, log=lambda _: None)
    hold.lost.set()
    with pytest.raises(bulk_load.Stop, match="no longer holds graph"):
        bulk_load._load(bulk_load.SignedClient(gc, hold), "g", proof_opener(tmp_path), [], lambda row: None, tmp_path, MANIFEST, True, 4,
                        "large", lambda _: None, bulk_load.stamp_of(MANIFEST), False, True, hold.check)
    assert "bulk_api::bulk_words" not in gc.calls and gc.files == {}


# --- a search that cannot conclude is not an error of the verification ----------------------------------------------

# GreyCat's refusal, compared as it is: it comes from the engine, not from this tool
BUDGET = ("execution: limit exceeded: the query holds 600296994 bytes in memory (solutions, keys, values, built triples, "
          "storage read, text of the response), 148766 of them for what it read from storage (blocks: 2, lists: 1, list "
          "elements: 6; TRIPLESTORE_READ_WEIGHT_PERCENT), the ceiling is 268435456 (TRIPLESTORE_QUERY_MEMORY_MAX_MIB)")


class Busy:
    """A GreyCat that refuses the word search for a word carried by millions of values, such as `"fr"@fr` on a large
    dataset."""

    def call(self, fn, args=(), timeout=0):
        raise refusal(BUDGET)


def test_a_word_search_refused_for_its_size_counts_as_not_probed_rather_than_as_an_error():
    """`holds_words` returns None ("cannot conclude") for the TRIPLESTORE_WORD_SEARCH_SUBJECTS_MAX ceiling: the word matches too many
    subjects, which says nothing about the value. The memory budget of the engine refuses the same question for the
    same reason, and earlier (the engine counts its tables before searching): it gets the same answer."""
    try:
        answer = verify.holds_words(Busy(), "g", "<e:s>", ["fr"], "fr")
    except OSError as e:
        pytest.fail(f"counted as a search in error: {e}")
    assert answer is None


def test_a_report_where_nothing_is_missing_is_not_called_incomplete_for_searches_that_cannot_conclude():
    """Nothing is missing, and some word searches are refused for their size. Without this rule, the report would say
    "complete: false", code 4: the same verdict and the same code as for a missing triple."""
    sample = [("<e:s>", "<e:p>", '"fr"@fr')]
    words = verify.by_words(sample, "g", lambda g, s, w, lang: verify.holds_words(Busy(), g, s, w, lang))
    stats = {**FULL_STATS, "triples": 1, "pending": 0, "tidied": 0, "links": 0, "predicates_indexed": True, "values_indexed": True, "words_indexed": True}
    out = verify.report("src", "g", 1, 1, stats, sample, [], (0, [], 0), None, (1, [], 0), words, (0, []))
    assert out["words_missing"] == 0
    assert out["complete"] is True, (f"nothing is missing, and the report must say complete: {out['complete']} "
                                     f"(words_errors {out['words_errors']}, unchecked {out['unchecked']})")


def test_the_report_keeps_missing_not_probed_and_error_apart():
    """The report carries three separate counts for the word index."""
    def holds(g, s, w, lang):
        if s == "<e:err>":
            raise OSError("status 500")
        return {"<e:yes>": True, "<e:no>": False, "<e:toomany>": None}[s]

    sample = [(s, "<e:p>", '"nantes"@fr') for s in ("<e:yes>", "<e:no>", "<e:toomany>", "<e:err>")]
    words = verify.by_words(sample, "g", holds)
    stats = {**FULL_STATS, "triples": 4, "pending": 0, "predicates_indexed": True, "values_indexed": True, "words_indexed": True}
    out = verify.report("src", "g", 4, 4, stats, sample, [], (0, [], 0), None, (4, [], 0), words, (0, []))
    assert (out["words_probed"], out["words_missing"], out["words_not_probed"], out["words_errors"]) == (2, 1, 1, 1)
    assert out["complete"] is False


# --- a momentary failure during the probes does not end the verification without a report -------------------------

def test_a_momentary_failure_during_the_probes_does_not_end_the_verification_without_a_report():
    """The verification of a large dataset makes more than a hundred thousand direct calls over several hours. The
    loader is patient with a momentary outage (`common.patient`, RETRY_PATIENCE_SECONDS "for every tool"), and so are
    the probes of `verify.py`, which are reads. A momentary outage is retried, or at least recorded, and the report is
    written."""
    calls = []

    def match(graph, s, p, o):
        calls.append(s)
        if len(calls) == 2:
            raise urllib.error.URLError("Connection reset by peer")
        return {"rows": [{"s": s}]}

    sample = [(f"<e:s{i}>", "<e:p>", "<e:o>") for i in range(4)]
    try:
        absent = verify.missing(sample, "g", match)
    except urllib.error.URLError as e:
        pytest.fail(f"a momentary outage at the second probe out of four stops the verification: {e}")
    assert absent == []


def test_a_truncated_answer_to_a_word_search_is_an_error_of_the_probe_not_a_crash():
    """`by_words` keeps a search in error in its report. A truncated answer (`http.client.IncompleteRead`) is a
    network failure for `common.passing`, but not an OSError: it must not escape `by_words` and stop the tool."""
    import http.client

    def holds(g, s, w, lang):
        raise http.client.IncompleteRead(b"", 10)

    assert common.passing(http.client.IncompleteRead(b"", 10))
    try:
        result = verify.by_words([("<e:s>", "<e:p>", '"nantes"@fr')], "g", holds)
    except http.client.HTTPException as e:
        pytest.fail(f"truncated answer: the verification stops without a report ({type(e).__name__})")
    assert len(result.errors) == 1


# --- a new launch waits for the lease even when GreyCat's refusal is cut at 500 characters --------------------------

def test_a_new_launch_waits_for_the_lease_whatever_the_length_of_the_graph_name(tmp_path):
    """The new launch recognises the "held by another loader" refusal and reads the silence and the lease in its
    text. `refusal` cuts that text at 500 characters, and the graph name comes first. With a graph named by a long
    address (the loader accepts them), both numbers could be cut off, and the launch would stop instead of waiting for
    the lease to run out."""
    name = "<http://example.org/graph/" + "a" * 400 + ">"
    text = (f"hold-taken 40 300: graph {name} is held by another loader (sorted set 7), seen 40 s ago: two loaders must not run on one graph. "
            "Its hold may be taken over after 300 s of silence")

    class Held(Doors):
        refused = 0

        def call(self, fn, args=(), timeout=0):
            if fn == "bulk_api::bulk_hold" and not self.refused:
                self.refused += 1
                self._note(fn, args)
                raise refusal(text)
            return super().call(fn, args, timeout)

    gc, waits = Held(FINISHED), []
    try:
        bulk_load.load(gc, name, proof_opener(tmp_path), [], lambda row: None, tmp_path, MANIFEST, log=lambda _: None, sleep=waits.append)
    except bulk_load.Stop as e:
        pytest.fail(f"the new launch stops instead of waiting for the lease to run out: {str(e)[-120:]}")
    assert waits == [261]


def test_a_new_launch_waits_for_the_lease_with_a_one_letter_graph_name(tmp_path):
    """The same wait for a graph named with one letter."""
    text = ("hold-taken 40 300: graph g is held by another loader (sorted set 7), seen 40 s ago: two loaders must not run on one graph. "
            "Its hold may be taken over after 300 s of silence")

    class Held(Doors):
        refused = 0

        def call(self, fn, args=(), timeout=0):
            if fn == "bulk_api::bulk_hold" and not self.refused:
                self.refused += 1
                self._note(fn, args)
                raise refusal(text)
            return super().call(fn, args, timeout)

    gc, waits = Held(FINISHED), []
    bulk_load.load(gc, "g", proof_opener(tmp_path), [], lambda row: None, tmp_path, MANIFEST, log=lambda _: None, sleep=waits.append)
    assert waits == [261]


# --- a signal while a hold is being taken over does not leave the graph held ----------------------------------------

def test_a_stop_signal_while_a_hold_is_taken_over_reopens_the_graph(tmp_path):
    """Taking the hold sits inside the zone that reopens: a signal received while the loader waits for GreyCat's
    answer, graph already held, reopens it. The relaunch of a loader killed outright asks for the hold twice: refused
    (the lease is still running), then granted after the wait. The signal lands during the second request, which
    GreyCat has already granted. The loader reopens the graph, as for the first request."""
    held = ("hold-taken 40 300: graph g is held by another loader (sorted set 7), seen 40 s ago: two loaders must not run on one graph. "
            "Its hold may be taken over after 300 s of silence")

    class Signalled(Doors):
        asked = 0

        def call(self, fn, args=(), timeout=0):
            if fn == "bulk_api::bulk_hold":
                self.asked += 1
                self._note(fn, args)
                if self.asked == 1:
                    raise refusal(held)
                # GreyCat has held the graph for this launch; the signal arrives before the answer is read
                raise bulk_load.StopRequested("stop requested (signal SIGTERM)")
            return super().call(fn, args, timeout)

    gc, logs = Signalled(FINISHED), []
    with pytest.raises(bulk_load.StopRequested):
        bulk_load.load(gc, "g", proof_opener(tmp_path), [], lambda row: None, tmp_path, MANIFEST, log=logs.append, sleep=lambda _: None)
    assert gc.order.count("bulk_api::bulk_hold") == 2
    assert "bulk_api::bulk_release" in gc.order, (f"hold granted at the second request, signal received during its answer: no "
                                                  f"reopening ({gc.order}), the graph stays held, with nothing in the log to show it: {logs[-1:]}")


def test_a_stop_signal_during_the_first_hold_request_reopens_the_graph(tmp_path):
    """A signal during the first hold request reopens the graph."""
    class Signalled(Doors):
        def call(self, fn, args=(), timeout=0):
            if fn == "bulk_api::bulk_hold":
                self._note(fn, args)
                raise bulk_load.StopRequested("stop requested (signal SIGTERM)")
            return super().call(fn, args, timeout)

    gc = Signalled(FINISHED)
    with pytest.raises(bulk_load.StopRequested):
        bulk_load.load(gc, "g", proof_opener(tmp_path), [], lambda row: None, tmp_path, MANIFEST, log=lambda _: None)
    assert "bulk_api::bulk_release" in gc.order


# --- the time allowed to a task is counted in time, not in status reads ---------------------------------------------

def test_a_task_that_never_ends_is_reported_late_after_the_time_allowed_even_when_greycat_answers_slowly(monkeypatch):
    """`call_task` stops waiting for a task after `timeout` seconds (7,200): "still running after 7200 s". The bound is
    measured on a clock: counted as `poll` seconds per status read, however long the read takes, it would turn into a
    day against a busy GreyCat that takes 55 s to answer each read (less than the 60 s timeout of the call). What must
    be true: the bound is in time."""
    clock = [0.0]

    def post(url, data, token=None, timeout=1800, extra=None):
        if url.endswith("login"):
            return "session"
        if extra and "task" in extra:
            return {"task_id": 7}
        clock[0] += 55  # GreyCat answers, slowly
        return [{"task_id": 7, "status": "running"}]

    def sleep(seconds):
        clock[0] += seconds

    monkeypatch.setattr(common, "post", post)
    gc = common.GreyCat("http://greycat.invalid", password="x")
    with pytest.raises(common.TaskLate):
        gc.call_task("bulk_api::bulk_words", common.Signed(["g", "f", 0, 7], 1), timeout=7200, poll=5.0, sleep=sleep, clock=lambda: clock[0])
    assert clock[0] <= 2 * 7200, f"\"still running after 7200 s\" reported after {clock[0]:.0f} s ({clock[0] / 3600:.1f} h)"


# --- a badly written NO_WORD_INDEX stops the verification before the source is read -------------------------------------

def test_a_badly_written_switch_of_the_verification_stops_it_before_anything_is_read(monkeypatch):
    """Every switch is read before anything else, and a badly written value stops the tool at once, not after the source
    has been read through (tens of minutes on a large dataset) and after the counts: `NO_WORD_INDEX=yes` stops the tool
    before it opens the Cellar."""
    class Reached(Exception):
        pass

    def cellar():
        raise Reached("the Cellar is open, the source is about to be read")

    monkeypatch.setenv("TARGET_GRAPH", "g")
    monkeypatch.setenv("NO_WORD_INDEX", "yes")
    monkeypatch.setattr(common, "s3_client", cellar)
    try:
        verify.main()
    except SystemExit as e:
        assert "NO_WORD_INDEX" in str(e)
    except Reached as e:
        pytest.fail(f"NO_WORD_INDEX=yes did not stop the tool: {e}")


# --- GreyCat missing when the loader starts: the loader waits for it ------------------------------------------------

class Starting(Doors):
    """A GreyCat that is restarting when the loader starts: its first `down` calls fail, then it answers. The
    platform often restarts both applications together (host incident, deployment)."""

    def __init__(self, progress, down=2):
        super().__init__(progress)
        self.down = down

    def call(self, fn, args=(), timeout=0):
        if self.down > 0:
            self.down -= 1
            raise urllib.error.URLError("Connection refused")
        return super().call(fn, args, timeout)


def test_a_loader_started_while_greycat_restarts_waits_for_it(tmp_path):
    """When GreyCat is lost, the loader waits for it to come back (RECOVERY_WAIT_SECONDS, 1,800 s), from the first
    actions of the launch (creating the graph, taking the hold) to the end of the load. A loader killed outright along
    with GreyCat, then relaunched before GreyCat answers: a relaunch that exits at once with code 1 would stall the
    start-up of the automation app, and the graph would stay held by the dead loader.
    The launch waits for GreyCat like the load under way."""
    gc, logs = Starting(FINISHED), []
    try:
        stats = bulk_load.load(gc, "g", proof_opener(tmp_path), [], lambda row: None, tmp_path, MANIFEST, log=logs.append,
                               sleep=lambda _: None)
    except urllib.error.URLError as e:
        pytest.fail(f"GreyCat does not answer the first two calls of the launch: the loader exits on {e}, without waiting "
                    f"(actions taken: {gc.order})")
    assert stats["closed"] == 0


def test_the_session_of_a_loader_started_while_greycat_restarts_is_waited_for(monkeypatch, tmp_path, capsys):
    """The same, one action earlier: opening the session (`common.target`). Without the wait, the loader would exit on
    "GreyCat or the Cellar is not answering", code 1."""
    from test_bulk_load import S3
    tries = []

    def target():
        tries.append(1)
        if len(tries) < 3:
            raise urllib.error.URLError("Connection refused")
        return Doors(FINISHED)

    for name in ("LOAD_WORDS", "RELOAD_WORDS", "RELOAD_VALUE_KEYS", "DISTRICT_SIZE", "RESULTS_SUBFOLDER", "RELEASE_HOLD", "TAKE_OVER_HOLD"):
        monkeypatch.delenv(name, raising=False)
    for k, v in {"TARGET_GRAPH": "g", "SORTED_SET_PREFIX": "sort/g", "TARGET_NAME": "c", "WORK_DIR": str(tmp_path)}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(common, "s3_client", lambda: S3(MANIFEST))
    monkeypatch.setattr(common, "target", target)
    monkeypatch.setattr(bulk_load.time, "sleep", lambda _: None)
    said = []
    code = bulk_load.cli(out=said.append)
    capsys.readouterr()
    assert code == 0, f"code {code}, {len(tries)} session attempts: {said}"


# --- TAKE_OVER_HOLD=1 covers the first takeover of the launch, not every one ---------------------------------------------

def test_the_operator_override_covers_the_first_takeover_only(tmp_path):
    """`TAKE_OVER_HOLD=1`: the operator states, at launch time, that the loader holding the graph is dead. The loader takes
    the hold over "by force". Later GreyCat is lost and comes back: the loader asks for its hold again, still "by
    force". If another launch has rightfully taken it in the meantime (GreyCat gone for longer than the lease), the
    hold is torn from a live loader that nobody declared dead. Force therefore applies to the first takeover only."""
    from test_bulk_loader_recovery import Restarting
    gc = Restarting(FINISHED, down=1)
    bulk_load.load(gc, "g", proof_opener(tmp_path), [], lambda row: None, tmp_path, MANIFEST, log=lambda _: None, sleep=lambda _: None,
                   force=True)
    forces = [args[4] for args in gc.args["bulk_api::bulk_hold"]]
    assert forces[0] is True and len(forces) >= 2
    assert not any(forces[1:]), f"\"by force\" at every takeover after GreyCat was lost: {forces}"


# --- a hold lost, then taken back by the same launch ----------------------------------------------------------------

def test_a_launch_that_got_its_hold_back_goes_on_and_signs(tmp_path):
    """GreyCat comes back with an older storage (a restore) in which the graph was open. The loader's heartbeat is
    answered "false" there: `lost` is set and the heartbeat thread exits. The loader, which was waiting for GreyCat,
    asks for its hold again, and GreyCat grants it. The hold belongs to this launch again, and the
    load goes on, signed. A `lost` left set would stop it at its next slice on "the hold no longer belongs to this
    launch", graph reopened, after repeating the actions before the slice."""
    class Restored(Doors):
        open_again = True

        def call(self, fn, args=(), timeout=0):
            answer = super().call(fn, args, timeout)
            if fn == "bulk_api::bulk_hold":
                self.open_again = False
            if fn == "bulk_api::bulk_beat":
                return not self.open_again
            return answer

    gc = Restored(FINISHED)
    hold = bulk_load.Hold(gc, "g", 7, 11, lease=4, log=lambda _: None, pause=brisk)
    assert hold.take() is True
    gc.open_again = True   # the older storage: the graph is open there
    hold.start()
    try:
        assert hold.lost.wait(60), "the heartbeat did not answer false"
        assert hold.take() is True   # `steady` asks for the hold again, GreyCat grants it to this launch
        beats = len(gc.args["bulk_api::bulk_beat"])
        try:
            hold.check()
        except bulk_load.Stop as e:
            pytest.fail(f"hold granted again to this launch, and it stops: {str(e)[:90]}")
        deadline = time.time() + 20
        while len(gc.args["bulk_api::bulk_beat"]) == beats and time.time() < deadline:
            time.sleep(0.1)
        assert len(gc.args["bulk_api::bulk_beat"]) > beats, "no heartbeat any more after the takeover"
    finally:
        hold.stop()


# =====================================================================================================================
# Second part: the signed calls.
# The hard guarantee comes from GreyCat. Each call the loader makes while the graph is held goes out
# signed with the mark of its launch, and GreyCat refuses the call of a launch that does not hold the graph
# (bulk_api.gcl, `Bulk::held`, tests in server/src/api/hold_signed_calls_test.gcl and in test_integration_lost_hold.py).
# Here: what the loader sends, and what it does with the refusal.
# =====================================================================================================================

import os
import subprocess
import sys

from test_bulk_load import S3, Target, run_main

# GreyCat's refusal, compared as it is
LOST = ("hold-lost: graph g is not held by this launch: another launch took its hold over after a silence longer than "
        "its lease, or the graph was opened by hand. Nothing is done: this loader stops, and opens nothing")
OLD = {**FINISHED, "stamped": False, "sort": 0}   # a loaded graph, bound to nothing: the relaunch goes through the whole proof
NEW = EMPTY_COUNTS   # a new graph


class Signs(Doors):
    """A GreyCat that records, for each call, the mark it carries (None: a call without a mark)."""

    def __init__(self, progress, refuse=()):
        super().__init__(progress, refuse)
        self.marks = []

    def _note(self, fn, args):
        self.marks.append((fn, getattr(args, "mark", None)))
        super()._note(fn, args)


# --- every call that writes while the graph is held carries the mark of the launch ----------------------------------

@pytest.mark.parametrize("progress, more", [(FINISHED, {"redo_keys": True, "redo_words": True, "redo_objects": True}),
                                             (OLD, {"redo_words": True}), (NEW, {"words": True, "objects": True})])
def test_every_call_of_a_load_that_writes_bears_the_mark_of_its_launch(tmp_path, progress, more):
    """Three whole loads: two indexes emptied and reloaded, a proof then an index reloaded, a new graph. Each call
    that writes or changes the state of the load goes out signed with the mark of the hold. Reads, graph creation,
    taking the hold and releasing it (which already carry the mark in their arguments) go out as they are. No
    bulk_api call is missing from the list: a new name would make the test fail."""
    gc = Signs(progress)
    manifest = MANIFEST_OBJECTS if more.get("objects") or more.get("redo_objects") else MANIFEST
    bulk_load.load(gc, "g", proof_opener(tmp_path), [], lambda row: None, tmp_path, manifest, log=lambda _: None, size=4, **more)
    mark = gc.args["bulk_api::bulk_hold"][0][2]
    plain = {"load_api::create_graph", "load_api::stats", "bulk_api::bulk_progress", "bulk_api::bulk_hold", "bulk_api::bulk_beat",
             "bulk_api::bulk_release"}
    signed = {fn for fn, given in gc.marks if given is not None}
    assert signed and all(common.signable(fn) for fn in signed)
    for fn, given in gc.marks:
        if fn in plain:
            assert given is None, fn
        else:
            assert given == mark, f"{fn} went out without the mark of the launch"
    if progress is FINISHED:
        assert {fn.removeprefix("bulk_api::") for fn in signed} == {"bulk_stamp", "bulk_reset_value_keys", "bulk_reset_words", "bulk_expect",
                                                                    "bulk_value_keys", "bulk_finish", "bulk_words", "bulk_words_finish",
                                                                    "bulk_reset_objects", "bulk_objects", "bulk_objects_finish"}
    if progress is OLD:
        assert {"bulk_api::bulk_adopt_terms", "bulk_api::bulk_adopt_values", "bulk_api::bulk_adopt_links", "bulk_api::bulk_adopt"} <= signed
    if progress is NEW:
        assert {f"bulk_api::{name}" for name in common.HELD_SLICES if "adopt" not in name} <= signed


def test_the_client_sends_signed_arguments_to_the_signed_function_of_greycat(monkeypatch):
    """What goes out to GreyCat: the signed function, the usual arguments, the mark last. A function without a signed
    version goes out as it is."""
    sent = []

    def post(url, data, token=None, timeout=1800, extra=None):
        if url.endswith("login"):
            return "session"
        sent.append((url.rsplit("/", 1)[1], json.loads(data), (extra or {}).get("task")))
        return {"task_id": 7} if extra else True

    monkeypatch.setattr(common, "post", post)
    gc = common.GreyCat("http://greycat.invalid", password="x")
    gc.call("bulk_api::bulk_reset_words", common.Signed(["g", 7], 11))
    gc.call("bulk_api::bulk_stamp", common.Signed(["g", 7], 11))
    gc.call("bulk_api::bulk_expect", common.Signed(["g", 7, "words", 4, 2], 11))
    gc.call("bulk_api::bulk_adopt", common.Signed(["g", 9, 3, 6, 0, 7], 11))
    gc.call("bulk_api::bulk_progress", common.Signed(["g"], 11))
    assert sent == [("bulk_api::bulk_held_step", ["bulk_reset_words", "g", 7, 11], None),
                    ("bulk_api::bulk_held_step", ["bulk_stamp", "g", 7, 11], None),
                    ("bulk_api::bulk_held_expect", ["g", 7, "words", 4, 2, 11], None),
                    ("bulk_api::bulk_held_adopt", ["g", 9, 3, 6, 0, 7, 11], None),
                    ("bulk_api::bulk_progress", ["g"], None)]
    del sent[:]
    monkeypatch.setattr(gc, "get", lambda path, timeout=60: {"lines": 4, "next": 0})
    monkeypatch.setattr(gc, "call", lambda fn, args=(), timeout=0: [{"task_id": 7, "status": "ended"}])
    for name in common.HELD_SLICES:
        gc.call_task(f"bulk_api::{name}", common.Signed(["g", "automate/f", 4, 7], 11), "large", sleep=lambda _: None)
    assert sent == [("bulk_api::bulk_held_slice", [name, "g", "automate/f", 4, 7, 11], "large") for name in common.HELD_SLICES]
    del sent[:]
    gc.call_task("bulk_api::bulk_finish", common.Signed(["g", 7], 11), "large", sleep=lambda _: None)
    assert sent == [("bulk_api::bulk_held_step", ["bulk_finish", "g", 7, 11], "large")]


@pytest.mark.parametrize("fn", ["bulk_api::bulk_reset_words", "bulk_api::bulk_words", "bulk_api::bulk_adopt"])
def test_a_function_with_a_signed_version_is_refused_without_a_mark(monkeypatch, fn):
    """GreyCat exposes the functions that write on a held graph only through their signed version: called without the
    mark of the launch, they are refused before anything goes out."""
    sent = []
    monkeypatch.setattr(common, "post", lambda url, *args, **more: sent.append(url) or "session")
    gc = common.GreyCat("http://greycat.invalid", password="x")
    del sent[:]  # the login
    with pytest.raises(ValueError, match="mark of the launch"):
        gc.call(fn, ["g", 7])
    with pytest.raises(ValueError, match="mark of the launch"):
        gc.call_task(fn, ["g", 7], sleep=lambda _: None)
    assert sent == []


class Taken(Signs):
    """A GreyCat where another launch has taken the hold over: it refuses `lost`, this loader's signed call, with the
    stable refusal of `Bulk::held`. The refusal comes through the state of a task, or the answer to a direct call."""

    def __init__(self, progress, lost):
        super().__init__(progress)
        self.lost_at = lost

    def call(self, fn, args=(), timeout=0):
        if fn == self.lost_at:
            self._note(fn, args)
            raise refusal(LOST)
        return super().call(fn, args, timeout)

    def call_task(self, fn, args, task_class):
        if fn == self.lost_at:
            self._note(fn, args)
            raise common.TaskError('task 7 error: {"message": "hold-lost: graph g is not hel', said=LOST)
        return super().call_task(fn, args, task_class)


@pytest.mark.parametrize("lost", ["bulk_api::bulk_stamp", "bulk_api::bulk_reset_words", "bulk_api::bulk_expect", "bulk_api::bulk_value_keys",
                                  "bulk_api::bulk_finish", "bulk_api::bulk_words", "bulk_api::bulk_words_finish"])
def test_a_loader_refused_for_its_lost_hold_stops_and_reopens_nothing(tmp_path, lost):
    """GreyCat refuses a signed call: the hold no longer belongs to this launch. Whatever the call, the loader stops
    on this refusal, does nothing else, and does not reopen a graph that is no longer its own."""
    gc, logs = Taken(FINISHED, lost), []
    with pytest.raises(bulk_load.Lost, match="no longer holds graph.*reopens nothing"):
        bulk_load.load(gc, "g", proof_opener(tmp_path), [], lambda row: None, tmp_path, MANIFEST, log=logs.append, redo_keys=True,
                       redo_words=True, size=4)
    assert gc.order[-1] == lost, gc.order
    assert "bulk_api::bulk_release" not in gc.order and "bulk_api::bulk_open" not in gc.order
    told = [line for line in logs if "was no longer held by this loader" in line]
    assert len(told) == 1 and "Nothing is reopened" in told[0] and "it changed nothing" in told[0]
    assert not any("reopened to writes" in line for line in logs)


def test_the_refusal_of_a_lost_hold_is_recognised_at_the_head_of_greycat_s_message_only(tmp_path):
    """The refusal is recognised by its head, read in GreyCat's message alone. A graph whose name contains that head,
    and one of whose calls is refused for another reason, is not taken for a lost hold: the loader reopens."""
    name = "<http://example.org/hold-lost: >"

    class Other(Signs):
        def call(self, fn, args=(), timeout=0):
            if fn == "bulk_api::bulk_expect":
                self._note(fn, args)
                raise refusal(f"graph {name} is bound to another sorted set: the terms of this one are not numbered the same")
            return super().call(fn, args, timeout)

    gc = Other(FINISHED)
    with pytest.raises(urllib.error.HTTPError) as caught:
        bulk_load.load(gc, name, proof_opener(tmp_path), [], lambda row: None, tmp_path, MANIFEST, log=lambda _: None)
    assert "bulk_api::bulk_release" in gc.order
    # the refusal stays readable for whoever shows it next (`cli`): its body was read once, and travels with the error
    assert "bound to another sorted set" in bulk_load.refusal(caught.value)


def test_a_lost_hold_is_an_ordinary_stop_for_the_operator(monkeypatch, tmp_path):
    """Through the whole tool: one "STOPPED" line, code 1, no traceback."""
    said = []
    monkeypatch.setattr(bulk_load, "main", lambda: (_ for _ in ()).throw(bulk_load.Lost("this launch no longer holds graph g")))
    assert bulk_load.cli(run=bulk_load.main, out=said.append) == 1
    assert said == ["STOPPED: this launch no longer holds graph g"]


# --- the heartbeats of a granted request, and nothing from an earlier request ---------------------------------------

def test_what_the_heartbeats_of_an_earlier_hold_learn_does_not_count_after_a_new_one(tmp_path):
    """A heartbeat sent before the new request and answered "false" after it says nothing about today's hold: it
    does not mark it lost."""
    gate, answered = threading.Event(), threading.Event()

    class Slow(Doors):
        beats = 0

        def call(self, fn, args=(), timeout=0):
            if fn == "bulk_api::bulk_beat":
                self.beats += 1
                if self.beats == 1:
                    gate.wait(30)   # the first heartbeat waits: the hold is asked for again meanwhile
                    answered.set()
                    return False
            return super().call(fn, args, timeout)

    gc = Slow(FINISHED)
    hold = bulk_load.Hold(gc, "g", 7, 11, lease=4, log=lambda _: None, pause=brisk)
    try:
        assert hold.take() is True
        deadline = time.time() + 30
        while gc.beats == 0 and time.time() < deadline:
            time.sleep(0.05)
        assert gc.beats == 1, "no heartbeat within 30 s"
        former = hold._thread
        assert hold.take() is True
        gate.set()
        assert answered.wait(30)
        # the thread of the earlier request has read its "false" and stopped: whatever it did with it is done
        former.join(30)
        assert not former.is_alive(), "the heartbeat thread of the earlier hold is still running 30 s after its answer"
        assert not hold.lost.is_set()
        hold.check()
    finally:
        gate.set()
        hold.stop()


# --- the stable head of the refusal ---------------------------------------------------------------------------------

@pytest.mark.parametrize("silent, wait", [(40, 261), (-30, 331), (300, 1)])
def test_the_silence_and_the_lease_are_read_at_the_head_of_the_refusal(tmp_path, silent, wait):
    """"hold-taken <silence> <lease>:" at the head of the refusal, before the graph
    name. Read even in a cut refusal. A negative silence (heartbeat dated in the future, GreyCat's clock set back)
    lengthens the wait by as much, by one lease at most."""
    name = "<http://example.org/graph/" + "a" * 600 + ">"
    text = (f"hold-taken {silent} 300: graph {name} is held by another loader (sorted set 7), seen {silent} s ago: two loaders "
            "must not run on one graph. Its hold may be taken over after 300 s of silence")

    class Held(Doors):
        refused = 0

        def call(self, fn, args=(), timeout=0):
            if fn == "bulk_api::bulk_hold" and not self.refused:
                self.refused += 1
                self._note(fn, args)
                raise refusal(text[:200])   # whatever sits in front of GreyCat has cut the message
            return super().call(fn, args, timeout)

    gc, waits = Held(FINISHED), []
    bulk_load.load(gc, name, proof_opener(tmp_path), [], lambda row: None, tmp_path, MANIFEST, log=lambda _: None, sleep=waits.append)
    assert waits == [wait]


def test_a_graph_name_cannot_pass_for_the_refusal():
    """A graph whose name contains the words of the refusal, refused for another reason: the loader does not take it
    for a hold kept by someone else, and waits for nothing."""
    name = "<e:held by another loader, seen 1 s ago, after 5 s of silence>"

    class Other(Doors):
        def call(self, fn, args=(), timeout=0):
            if fn == "bulk_api::bulk_hold":
                self._note(fn, args)
                raise refusal(f"the lease of a hold must be between 1 and 86400 seconds: 0 (graph {name})")
            return super().call(fn, args, timeout)

    waits = []
    hold = bulk_load.Hold(Other(FINISHED), name, 7, 11, log=lambda _: None, sleep=waits.append)
    with pytest.raises(bulk_load.Stop, match="between 1 and 86400"):
        hold.take()
    assert waits == [] and hold.refused


# --- the slice of a dead loader that ends after the takeover --------------------------------------------------------

@pytest.mark.parametrize("fn, message", [
    ("bulk_api::bulk_words", "pass words: this slice comes after 0 lines but the graph holds 2 lines of this pass"),
    ("bulk_api::bulk_adopt_terms", "terms of the proof: this slice comes after 0 terms but 2 were compared")])
def test_a_slice_refused_because_a_dead_loader_s_slice_ended_first_makes_the_load_read_again_and_go_on(tmp_path, fn, message):
    """The relaunch of a loader killed during a slice. It has taken the hold over, read where GreyCat stands, and
    sent the next slice. The dead loader's slice ends first: the relaunch's slice is refused as "not the next one".
    The relaunch reads where GreyCat stands again and goes on, without reopening the graph. For the words and for
    the proof."""
    proof = "adopt" in fn
    progress = dict(OLD if proof else FINISHED)

    class Late(Doors):
        refused = 0

        def call(self, fn_, args=(), timeout=0):
            if fn_ == "bulk_api::bulk_reset_words":
                self.progress.update(words=0, words_finished=False)
            return super().call(fn_, args, timeout)

        def call_task(self, fn_, args, task_class):
            if fn_ == fn and not self.refused:
                self.refused += 1
                self._note(fn_, args)
                # the dead loader's slice ended between the reading and this slice
                self.progress.update({"adopting": bulk_load.stamp_of(MANIFEST), "adopt_terms": 2} if proof else {"words": 2, "words_made": 0})
                raise common.TaskError(f'task 9 error: {{"message": "{message}"}}', said=message)
            return super().call_task(fn_, args, task_class)

    gc, logs = Late(progress), []
    stats = bulk_load.load(gc, "g", proof_opener(tmp_path), [], lambda row: None, tmp_path, MANIFEST, log=logs.append, redo_words=True,
                           size=2, sleep=lambda _: pytest.fail("no waiting: GreyCat answers"))
    assert stats["closed"] == 0
    assert gc.order.count("bulk_api::bulk_release") == 1 and gc.order[-1] == "bulk_api::bulk_release"
    assert gc.order.count("bulk_api::bulk_hold") == 1, "the hold still belongs to this launch: it is not asked for again"
    assert sum("slice refused, GreyCat already holds more" in line for line in logs) == 1
    assert [args[2] for args in gc.args[fn]][:2] == [0, 2], "the relaunch has read where GreyCat stands, and sends the slice after it"


# --- the zone that reopens, at every request ------------------------------------------------------------------------

def test_a_stop_signal_while_waiting_for_a_lease_to_run_out_reopens_nothing(tmp_path):
    """The counterpart of the previous test: first request refused, signal received while waiting for the lease to
    run out. GreyCat has held nothing for this launch: no reopening is requested."""
    held = ("hold-taken 40 300: graph g is held by another loader (sorted set 7), seen 40 s ago: two loaders must not run on "
            "one graph. Its hold may be taken over after 300 s of silence")

    class Held(Doors):
        def call(self, fn, args=(), timeout=0):
            if fn == "bulk_api::bulk_hold":
                self._note(fn, args)
                raise refusal(held)
            return super().call(fn, args, timeout)

    def asleep(seconds):
        raise bulk_load.StopRequested("stop requested (signal SIGTERM)")

    gc = Held(FINISHED)
    with pytest.raises(bulk_load.StopRequested):
        bulk_load.load(gc, "g", proof_opener(tmp_path), [], lambda row: None, tmp_path, MANIFEST, log=lambda _: None, sleep=asleep)
    assert gc.order.count("bulk_api::bulk_hold") == 1 and "bulk_api::bulk_release" not in gc.order


def test_a_reopening_requested_for_a_hold_that_was_not_granted_says_so(tmp_path):
    """Signal during a request GreyCat had not granted: the reopening requested as a precaution answers "false". The
    loader does not say "reopened by hand or taken over by someone else": it says nothing was held."""
    class Unanswered(Doors):
        def call(self, fn, args=(), timeout=0):
            if fn == "bulk_api::bulk_hold":
                self._note(fn, args)
                raise bulk_load.StopRequested("stop requested (signal SIGTERM)")
            if fn == "bulk_api::bulk_release":
                self._note(fn, args)
                return False
            return super().call(fn, args, timeout)

    gc, logs = Unanswered(FINISHED), []
    with pytest.raises(bulk_load.StopRequested):
        bulk_load.load(gc, "g", proof_opener(tmp_path), [], lambda row: None, tmp_path, MANIFEST, log=logs.append)
    assert "bulk_api::bulk_release" in gc.order
    assert any("had not been granted" in line for line in logs) and not any("WARNING" in line for line in logs)


# --- the time allowed to a task, reported with GreyCat's message ----------------------------------------------------

def test_the_time_allowed_to_a_task_counts_the_waits_between_two_status_reads(monkeypatch):
    """Immediate status reads, counted waits: "still running" is reported when the
    waits add up to the time allowed, without the clock moving."""
    def post(url, data, token=None, timeout=1800, extra=None):
        if url.endswith("login"):
            return "session"
        return {"task_id": 7} if extra else [{"task_id": 7, "status": "running"}]

    monkeypatch.setattr(common, "post", post)
    gc, waits = common.GreyCat("http://greycat.invalid", password="x"), []
    with pytest.raises(common.TaskLate, match="still running after 20 s"):
        gc.call_task("f::g", [], timeout=20, poll=5, sleep=waits.append, clock=lambda: 0.0)
    assert waits == [5, 5, 5, 5]


def test_the_error_of_a_task_carries_greycat_s_whole_message(monkeypatch):
    """The text of a task in error is cut at 300 characters, task number first. GreyCat's message also travels whole
    and on its own (`said`): that is where the loader reads the head of a refusal."""
    message = LOST + " " + "x" * 400

    def post(url, data, token=None, timeout=1800, extra=None):
        if url.endswith("login"):
            return "session"
        return {"task_id": 7} if extra else [{"task_id": 7, "status": "error"}]

    monkeypatch.setattr(common, "post", post)
    gc = common.GreyCat("http://greycat.invalid", password="x")
    monkeypatch.setattr(gc, "get", lambda path, timeout=60: {"message": message, "stack": [{"function": "held"}]})
    with pytest.raises(common.TaskError) as caught:
        gc.call_task("bulk_api::bulk_words", common.Signed(["g", "f", 0, 7], 11), sleep=lambda _: None)
    assert caught.value.said == message and len(str(caught.value)) < len(message)
    assert not isinstance(caught.value, common.TaskLost)


# --- the wait at launch is bounded, and does not hold back a refusal ------------------------------------------------

def test_a_greycat_that_never_comes_at_launch_stops_the_loader_after_the_wait_allowed(tmp_path):
    """GreyCat missing at launch and never coming back: stop after RECOVERY_WAIT_SECONDS, with the reason. The graph was
    not created: no hold was requested, and there is nothing to reopen."""
    gc, waits, logs = Starting(FINISHED, down=10**6), [], []
    with pytest.raises(bulk_load.Stop, match="GreyCat did not come back within 100 s"):
        bulk_load.load(gc, "g", proof_opener(tmp_path), [], lambda row: None, tmp_path, MANIFEST, log=logs.append, sleep=waits.append,
                       back=100)
    assert waits == [2.0, 4.0, 8.0, 16.0, 30.0, 30.0, 30.0] and sum(waits[:-1]) < 100 <= sum(waits)
    assert gc.order == []
    assert sum("GreyCat is not answering at start-up" in line for line in logs) == 1


def test_a_refusal_at_launch_is_not_waited_for(tmp_path):
    """A refusal from GreyCat when the graph is created is not an absence: it is raised at once."""
    class Refusing(Doors):
        def call(self, fn, args=(), timeout=0):
            if fn == "load_api::create_graph":
                raise refusal("graph g cannot be created")
            return super().call(fn, args, timeout)

    with pytest.raises(urllib.error.HTTPError):
        bulk_load.load(Refusing(FINISHED), "g", proof_opener(tmp_path), [], lambda row: None, tmp_path, MANIFEST, log=lambda _: None,
                       sleep=lambda _: pytest.fail("a refusal is not waited for"))


# --- TAKE_OVER_HOLD, the floor of the lease ------------------------------------------------------------------------------

def test_the_operator_override_holds_while_the_first_request_got_no_answer(tmp_path):
    """The first request got no answer (GreyCat missing at launch): it is sent again, still "by force". The
    operator's word holds until GreyCat's first answer, and no longer."""
    class Absent(Doors):
        asked = 0

        def call(self, fn, args=(), timeout=0):
            if fn == "bulk_api::bulk_hold":
                self.asked += 1
                if self.asked == 1:
                    self._note(fn, args)
                    raise urllib.error.URLError("Connection refused")
            return super().call(fn, args, timeout)

    gc = Absent(FINISHED)
    hold = bulk_load.Hold(gc, "g", 7, 11, lease=3600, log=lambda _: None, force=True)
    try:
        bulk_load.back_again(hold.take, 100, lambda _: None)
        bulk_load.back_again(hold.take, 100, lambda _: None)
    finally:
        hold.stop()
    assert [args[4] for args in gc.args["bulk_api::bulk_hold"]] == [True, True, False]


def test_take_over_hold_left_set_is_said_loudly_at_every_launch(monkeypatch, tmp_path, capsys):
    """Nothing forces TAKE_OVER_HOLD=1 to be removed, and every relaunch then tears the hold away. The loader warns about it at
    every launch, first, before any other action."""
    monkeypatch.delenv("RELEASE_HOLD", raising=False)
    run_main(monkeypatch, tmp_path, Doors(FINISHED), TAKE_OVER_HOLD="1")
    out = capsys.readouterr().out
    assert "WARNING: TAKE_OVER_HOLD=1" in out and "REMOVE THIS SETTING" in out
    assert out.index("WARNING: TAKE_OVER_HOLD=1") < out.index("bulk load from")
    monkeypatch.delenv("TAKE_OVER_HOLD")
    run_main(monkeypatch, tmp_path, Doors(FINISHED))
    assert "TAKE_OVER_HOLD" not in capsys.readouterr().out


def settings(**env):
    """The loader settings as read by another process, outside the short values of the suite."""
    clean = {k: v for k, v in os.environ.items() if k not in ("RECOVERY_WAIT_SECONDS", "RETRY_PATIENCE_SECONDS", "HOLD_LEASE_SECONDS", "RECOVERIES_MAX", "HEARTBEAT_TIMEOUT_SECONDS")}
    return subprocess.run([sys.executable, "-c", "import bulk_load; print(bulk_load.LEASE, bulk_load.BEAT_WAIT)"], capture_output=True,
                          text=True, env={**clean, **env}, cwd=os.path.dirname(os.path.abspath(__file__)), timeout=120)


def test_a_lease_shorter_than_four_times_the_heartbeat_timeout_is_refused():
    """A 5 s lease would be eaten up by a single slow heartbeat (30 s timeout). The floor is four times the heartbeat
    timeout: 120 s in production. A shorter lease stops the loader when it reads its settings, naming the setting and
    the bound."""
    done = settings()
    assert done.returncode == 0 and done.stdout.split() == ["300", "30"], done.stderr
    done = settings(HOLD_LEASE_SECONDS="119")
    assert done.returncode != 0 and "HOLD_LEASE_SECONDS must be an integer between 120 and 86400" in done.stderr
    done = settings(HOLD_LEASE_SECONDS="120")
    assert done.returncode == 0 and done.stdout.split() == ["120", "30"]
    # the floor follows the heartbeat timeout: this is how the suite keeps a short lease
    done = settings(HOLD_LEASE_SECONDS="20", HEARTBEAT_TIMEOUT_SECONDS="5")
    assert done.returncode == 0 and done.stdout.split() == ["20", "5"]
    done = settings(HOLD_LEASE_SECONDS="300", HEARTBEAT_TIMEOUT_SECONDS="100")
    assert done.returncode != 0 and "between 400 and 86400" in done.stderr


def test_the_heartbeat_waits_for_its_own_setting():
    """The heartbeat waits HEARTBEAT_TIMEOUT_SECONDS seconds, not a duration hard-coded next to the floor that depends on it."""
    class Timed(Doors):
        waits = []

        def call(self, fn, args=(), timeout=0):
            if fn == "bulk_api::bulk_beat":
                self.waits.append(timeout)
            return super().call(fn, args, timeout)

    gc = Timed(FINISHED)
    hold = bulk_load.Hold(gc, "g", 7, 11, lease=4, log=lambda _: None, pause=brisk)
    try:
        hold.take()
        deadline = time.time() + 30
        while not gc.waits and time.time() < deadline:
            time.sleep(0.05)
    finally:
        hold.stop()
    assert gc.waits and gc.waits[0] == bulk_load.BEAT_WAIT


@pytest.mark.parametrize("lease, every", [(4, 1.0), (2, 1.0), (300, 75.0)])
def test_heartbeats_come_every_quarter_of_the_lease_and_never_more_than_once_a_second(lease, every):
    """The wait between two heartbeats is a quarter of the lease, one second at least: the tests replace it
    (`pause`), and the service keeps its period."""
    asked, first = [], threading.Event()

    def pause(done, seconds):
        asked.append(seconds)
        first.set()
        return done.wait(30)

    hold = bulk_load.Hold(Doors(FINISHED), "g", 7, 11, lease=lease, log=lambda _: None, pause=pause)
    try:
        assert hold.take() is True
        assert first.wait(30), "no heartbeat wait within 30 s"
    finally:
        hold.stop()
    assert asked == [every]


def test_a_hold_refused_again_after_three_waits_stops_the_loader_and_reopens_nothing(tmp_path):
    """A GreyCat that refuses to let a hold be taken over although its holder stays silent beyond its lease: the
    request does not wait for ever. Three waits at most, then a stop that says what to do, reopening nothing."""
    from test_bulk_loader_recovery import Leased
    gc, waits, logs = Leased(FINISHED, [(200, 300), (400, 300), (800, 300), (1600, 300)]), [], []
    with pytest.raises(bulk_load.Stop, match=f"after {bulk_load.TAKE_WAITS} waits .*TAKE_OVER_HOLD=1"):
        bulk_load.load(gc, "g", proof_opener(tmp_path), [], lambda row: None, tmp_path, MANIFEST, log=logs.append, sleep=waits.append)
    assert waits == [101, 1, 1] and gc.order.count("bulk_api::bulk_hold") == 4
    assert "bulk_api::bulk_release" not in gc.order and "bulk_api::bulk_open" not in gc.order


def test_a_hold_granted_after_three_waits_is_taken(tmp_path):
    """The third wait is allowed, and the request that follows it takes the hold."""
    from test_bulk_loader_recovery import Leased
    gc, waits = Leased(FINISHED, [(200, 300), (400, 300), (800, 300)]), []
    stats = bulk_load.load(gc, "g", proof_opener(tmp_path), [], lambda row: None, tmp_path, MANIFEST, log=lambda _: None,
                           sleep=waits.append)
    assert waits == [101, 1, 1] and stats["closed"] == 0


# --- verify.py: searches that do not conclude, probes retried -------------------------------------------------------

STATS = {**FULL_STATS, "triples": 1, "pending": 0, "tidied": 0, "links": 0, "predicates_indexed": True, "values_indexed": True, "words_indexed": True}


def test_the_searches_refused_for_their_size_have_their_own_counts():
    """A search refused by the memory budget of the engine is "not probed", and counted apart from those refused by
    the subject ceiling: the report says how many, per limit, in plain words."""
    def gc(message):
        class Refusing:
            def call(self, fn, args=(), timeout=0):
                raise refusal(message)
        return Refusing()

    limits = {}
    assert verify.holds_words(gc(BUDGET), "g", "<e:s>", ["fr"], "fr", limits) is None
    assert verify.holds_words(gc(BUDGET), "g", "<e:s>", ["fr"], "fr", limits) is None
    # GreyCat's refusal for the subject ceiling, compared as it is
    assert verify.holds_words(gc("limit exceeded: the word search finds more than 100000 subjects (TRIPLESTORE_WORD_SEARCH_SUBJECTS_MAX)"), "g", "<e:s>", ["fr"], "fr", limits) is None
    assert limits == {verify.BUDGET_NAME: 2, verify.CEILING_NAME: 1}
    with pytest.raises(OSError, match="status 400") as other:
        verify.holds_words(gc("execution: something else"), "g", "<e:s>", ["fr"], "fr", limits)
    assert not isinstance(other.value, verify.Unanswered)
    sample = [("<e:s>", "<e:p>", '"fr"@fr')] * 3
    words = verify.Probes((0, [], 3))
    words.limits = limits
    out = verify.report("src", "g", 1, 1, STATS, sample, [], (0, [], 0), None, (1, [], 0), words, (0, []))
    assert (out["words_not_probed"], out["words_refused_by_budget"], out["words_refused_by_ceiling"], out["words_errors"]) == (3, 2, 1, 0)
    assert out["complete"] is True and verify.verdict(out) == 0
    assert any("3 values not probed (2 refused by the memory budget, 1 refused by the subject ceiling)" in line
               for line in out["unchecked"])


def test_the_exit_code_tells_nothing_missing_but_inconclusive_apart_from_something_missing():
    """Three reports: searches in error only, a missing triple, both. The exit code separates "nothing is missing but
    some probes could not conclude" (6) from "something is missing" (4), which takes precedence."""
    sample = [("<e:s>", "<e:p>", '"fr"@fr')]
    errors = verify.Probes((0, [], 0))
    errors.errors = ["<e:s> \"fr\"@fr: OSError: status 500"]
    fine = verify.Probes((1, [], 0))
    unsure = verify.report("src", "g", 1, 1, STATS, sample, [], (0, [], 0), None, (1, [], 0), errors, (0, []))
    assert unsure["complete"] is False and unsure["missing"] == [] and verify.verdict(unsure) == 6
    lacking = verify.report("src", "g", 1, 1, STATS, sample, sample, (0, [], 0), None, (1, [], 0), fine, (0, []))
    assert lacking["complete"] is False and lacking["inconclusive"] == [] and verify.verdict(lacking) == 4
    both = verify.report("src", "g", 1, 1, STATS, sample, sample, (0, [], 0), None, (1, [], 0), errors, (0, []))
    assert verify.verdict(both) == 4
    probe = verify.report("src", "g", 1, 1, STATS, sample, [], (0, [], 0), None, (1, [], 0), fine, (0, []), failed=["incoming links: URLError"])
    assert probe["complete"] is False and probe["failed_probes"] == ["incoming links: URLError"] and verify.verdict(probe) == 6
    held = verify.report("src", "g", 1, 1, {**STATS, "closed": 7}, sample, [], (0, [], 0), None, (1, [], 0), fine, (0, []))
    assert held["complete"] is True and verify.verdict(held) == 5
    assert verify.verdict({**held, "inconclusive": ["x"]}) == 6 and verify.verdict({**held, "missing": ["x"]}) == 4
    index = verify.report("src", "g", 1, 1, {**STATS, "words_indexed": False}, sample, [], (0, [], 0), None, (1, [], 0), None, (0, []))
    assert verify.verdict(index) == 4 and "word index" in index["missing"][0]
    done = verify.report("src", "g", 1, 1, STATS, sample, [], (0, [], 0), None, (1, [], 0), fine, (0, []))
    assert done["complete"] is True and done["missing"] == [] and done["inconclusive"] == [] and verify.verdict(done) == 0


# (`quick`, in conftest.py: status reads are retried without waiting, the test does not sleep)

def test_every_probe_is_retried_after_a_momentary_failure(quick):
    """Every family of probes retries a failed read on a failure that may pass: by subject, by object, by value, by
    words, and incoming links without a triple. A refusal (4xx) is not retried."""
    calls = []

    def flaky(answer):
        def probe(*args):
            calls.append(args)
            if len(calls) % 2 == 1:
                raise urllib.error.URLError("Connection reset by peer")
            return answer(*args)
        return probe

    link, value = ("<e:s>", "<e:p>", "<e:o>"), ("<e:s>", "<e:p>", '"nantes"@fr')
    assert verify.missing([link], "g", flaky(lambda g, s, p, o: {"rows": [{"s": s}]})) == []
    assert verify.incoming([link], "g", flaky(lambda g, s, p, o: True)) == (1, [], 0)
    assert verify.by_value([value], "g", flaky(lambda g, s, p, o: {"rows": [{"s": "<e:s>"}]})) == (1, [], 0)
    assert verify.orphans([link], "g", flaky(lambda g, s, p, o, limit: {"rows": [{"s": "<e:s>"}]})) == (1, [])

    class Engine:
        asked = 0

        def call(self, fn, args=(), timeout=0):
            self.asked += 1
            if self.asked == 1:
                raise urllib.error.URLError("Connection reset by peer")
            return {"boolean": True}

    engine = Engine()
    assert verify.holds_words(engine, "g", "<e:s>", ["nantes"], "fr") is True and engine.asked == 2
    refused = []

    def refusing(*args):
        refused.append(args)
        raise refusal("refused")

    with pytest.raises(urllib.error.HTTPError):
        verify.missing([link], "g", refusing)
    assert len(refused) == 1


def test_word_searches_are_no_longer_sent_once_greycat_stops_answering():
    """GreyCat no longer answers and the patience of one search has run out: the following ones are not sent, each
    would wait as long (900 s in production, for thousands of values). They are counted as errors, with the reason. A
    search in error for another reason does not stop the following ones."""
    asked = []

    def gone(g, s, w, lang):
        asked.append(s)
        raise urllib.error.URLError("Connection refused")

    sample = [(f"<e:s{i}>", "<e:p>", '"nantes"@fr') for i in range(5)]
    result = verify.by_words(sample, "g", gone)
    assert asked == ["<e:s0>"] and result.down and len(result.errors) == 5
    assert "not asked, GreyCat had stopped answering" in result.errors[1]
    del asked[:]

    def unanswered(g, s, w, lang):
        # what `holds_words` raises for a 5xx once its patience has run out
        asked.append(s)
        raise verify.Unanswered("status 502: Bad Gateway")

    result = verify.by_words(sample, "g", unanswered)
    assert asked == ["<e:s0>"] and result.down and len(result.errors) == 5
    del asked[:]

    def wrong(g, s, w, lang):
        asked.append(s)
        raise OSError("status 400: something else")

    result = verify.by_words(sample, "g", wrong)
    assert len(asked) == 5 and not result.down and len(result.errors) == 5


class Cellar:
    """The Cellar of the test: a source of one triple, and the uploaded report."""

    def __init__(self):
        self.put = {}

    def download_file(self, bucket, key, target):
        with open(target, "wb") as f:
            f.write(b'<e:s> <e:p> "nantes"@fr .\n<e:s> <e:q> <e:o> .\n')

    def put_object(self, Bucket, Key, Body):
        self.put[Key] = json.loads(Body)


def run_verification(gc, monkeypatch, capsys, **env):
    cellar = Cellar()
    monkeypatch.setattr(common, "s3_client", lambda: cellar)
    monkeypatch.setattr(common, "target", lambda: gc)
    whole = verify.scan
    monkeypatch.setattr(verify, "scan", lambda triples, every=1, distinct=True: whole(triples, 1, distinct))  # everything is probed
    for name in ("SOURCE_PREFIX", "RESULTS_SUBFOLDER", "SORTED_SET_PREFIX", "NO_WORD_INDEX"):
        monkeypatch.delenv(name, raising=False)
    for name, value in {"TARGET_GRAPH": "g", "SOURCE_KEY": "source.nt", "TARGET_NAME": "test", **env}.items():
        monkeypatch.setenv(name, value)
    code = verify.main()
    return code, next(iter(cellar.put.values())), capsys.readouterr().out


class Store:
    """A GreyCat holding both triples of the source. `fail(function, arguments)` may raise in its place."""

    def __init__(self, fail=lambda fn, args: None):
        self.fail, self.calls = fail, []

    def call(self, fn, args=(), timeout=0):
        self.calls.append(fn)
        self.fail(fn, args)
        if fn == "load_api::stats":
            return {**FULL_STATS, "triples": 2, "pending": 0, "tidied": 1, "links": 1, "predicates_indexed": True, "values_indexed": True, "words_indexed": True}
        if fn == "sparql_api::match":
            return {"rows": [{"s": "<e:s>"}]}
        if fn == "load_api::has_incoming":
            return True
        return {"boolean": True}


def test_the_whole_verification_ends_with_its_report_when_every_probe_answers(quick, monkeypatch, capsys):
    """The whole tool: everything answers, code 0, verdict written in plain words."""
    code, out, said = run_verification(Store(), monkeypatch, capsys)
    assert code == 0 and out["complete"] is True and out["exit_code"] == 0
    assert out["words_probed"] == 1 and out["incoming_probed"] == 1 and "verdict: code 0" in said


@pytest.mark.parametrize("field", sorted(common.GRAPH_STATS))
def test_a_field_missing_from_the_stats_stops_the_verification_and_names_it(quick, monkeypatch, capsys, field):
    """Fail fast. Read with `.get`, a missing `pending` would read as 0, a missing `closed` as "open", a missing index
    flag as "complete". An answer without all its fields stops the verification, before any probe, naming the field
    and the call."""
    class Partial(Store):
        def call(self, fn, args=(), timeout=0):
            answer = super().call(fn, args, timeout)
            return {k: v for k, v in answer.items() if k != field} if fn == "load_api::stats" else answer

    gc = Partial()
    with pytest.raises(common.Answer, match=f"field {field} missing from the answer of load_api::stats: check"):
        run_verification(gc, monkeypatch, capsys)
    assert gc.calls == ["load_api::stats"]


def test_the_counts_of_the_graph_are_read_again_after_a_momentary_failure(quick, monkeypatch, capsys):
    """The counts are read after the source has been read through (tens of minutes on a large dataset): a momentary
    outage at that point does not lose that work."""
    failed = []

    def fail(fn, args):
        if fn == "load_api::stats" and not failed:
            failed.append(fn)
            raise urllib.error.URLError("Connection reset by peer")

    code, out, _ = run_verification(Store(fail), monkeypatch, capsys)
    assert failed and code == 0 and out["complete"] is True


def test_a_probe_left_in_error_does_not_end_the_verification_without_a_report(quick, monkeypatch, capsys):
    """Through the whole tool. GreyCat stops answering during the probes of the incoming links and does not come
    back. The tool writes its report rather than stopping on a traceback: what was probed before is in it, the probe
    in error is named, the following ones are reported "not run", and the exit code is 6, not 4."""
    def fail(fn, args):
        if fn == "load_api::has_incoming":
            raise urllib.error.URLError("Connection refused")

    gc = Store(fail)
    code, out, said = run_verification(gc, monkeypatch, capsys)
    assert code == 6 and out["complete"] is False and out["missing"] == [] and out["sample_missing"] == 0
    assert out["failed_probes"][0].startswith("incoming links: URLError")
    assert any("not run, GreyCat had stopped answering" in line or "not probed, GreyCat had stopped answering" in line
               for line in out["failed_probes"][1:])
    assert "sparql_api::query" not in gc.calls, "the following probes do not each wait for a missing GreyCat"
    assert "INCONCLUSIVE" in said and "verdict: code 6" in said and "MISSING" not in said


def test_a_probe_refused_by_greycat_is_reported_and_the_next_ones_are_made(quick, monkeypatch, capsys):
    """A refusal from GreyCat to a probe, indexes complete (an engine error, a right withdrawn): recorded, code 6.
    GreyCat answers: the following probes are made."""
    def fail(fn, args):
        if fn == "load_api::has_incoming":
            raise refusal("execution: something else", 400)

    gc = Store(fail)
    code, out, said = run_verification(gc, monkeypatch, capsys)
    assert code == 6 and out["failed_probes"] == ["incoming links: status 400: " + json.dumps({"message": "execution: something else"})]
    assert "sparql_api::query" in gc.calls and out["words_probed"] == 1


def test_the_whole_verification_of_a_graph_with_searches_refused_for_their_size_ends_complete(quick, monkeypatch, capsys):
    """Through the whole tool, as on a large dataset. Word searches refused by the memory budget are "not probed", the
    report says complete, code 0, and the "not checked" line says how many and why."""
    def fail(fn, args):
        if fn == "sparql_api::query":
            raise refusal(BUDGET)

    code, out, said = run_verification(Store(fail), monkeypatch, capsys)
    assert code == 0 and out["complete"] is True
    assert (out["words_probed"], out["words_not_probed"], out["words_refused_by_budget"], out["words_errors"]) == (0, 1, 1, 0)
    assert "1 values not probed (1 refused by the memory budget)" in said


def test_every_setting_of_the_verification_is_read_before_the_source(monkeypatch):
    """The counterpart of the test on a badly written NO_WORD_INDEX: a correct NO_WORD_INDEX stops nothing, and the tool goes
    as far as the Cellar."""
    class Reached(Exception):
        pass

    def cellar():
        raise Reached

    monkeypatch.setenv("TARGET_GRAPH", "g")
    monkeypatch.setenv("NO_WORD_INDEX", "1")
    # a source is required before the Cellar: without it, the tool stops earlier (see test_verify.py)
    monkeypatch.setenv("SOURCE_KEY", "source.nt")
    monkeypatch.setattr(common, "s3_client", cellar)
    with pytest.raises(Reached):
        verify.main()
