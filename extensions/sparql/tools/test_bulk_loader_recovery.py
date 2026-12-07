"""Bulk loader, without GreyCat: recovery after a failure. Failed status reads are retried, a lost task is told apart
from a refused one, the session is reopened, a proof refused at its end starts again, the hold of a dead loader is
taken over, the loader waits for GreyCat to come back, and the log follows the slices. No test depends on a
duration: they wait for facts, and the waits of the code are replaced by lists
in which they are recorded."""
import io
import json
import os
import shutil
import signal
import subprocess
import textwrap
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

import bulk_load
import common
import verify
from test_bulk_load import EMPTY_COUNTS, FINISHED, MANIFEST, S3, STATS, Doors, Target, brisk, proof_opener, run_main

HERE = Path(__file__).parent


def refusal(message, code=400):
    """The refusal GreyCat returns to a direct call: an error status and a message."""
    return urllib.error.HTTPError("http://greycat.invalid", code, "refused", None, io.BytesIO(json.dumps({"message": message}).encode()))


# --- a failed status read is retried, the task is never started again ------------------------------------------------

class Wire:
    """The network between the automation app and GreyCat: the task is created, then the status reads numbered in
    `fail` fail (a momentary outage, GreyCat slow to answer), and the others answer."""

    def __init__(self, fail=(), error=None, ends=4, last="ended"):
        self.fail, self.error, self.ends, self.last, self.polls, self.created, self.logins = set(fail), error, ends, last, 0, 0, 0

    def post(self, url, data, token=None, timeout=1800, extra=None):
        if url.endswith("runtime::Identity::login"):
            self.logins += 1
            return "test-session"
        if extra and "task" in extra:
            self.created += 1
            return {"task_id": 7}
        if url.endswith("load_api::task_states"):
            self.polls += 1
            if self.polls in self.fail or "always" in self.fail:
                raise self.error
            return [{"status": self.last if self.polls >= self.ends else "running"}]
        raise AssertionError(url)


def client(monkeypatch, wire, result=None):
    monkeypatch.setattr(common, "post", wire.post)
    gc = common.GreyCat("http://greycat.invalid", password="x")
    monkeypatch.setattr(gc, "get", lambda path, timeout=60: {"lines": 4, "next": 0} if result is None else result)
    return gc


@pytest.mark.parametrize("error", [None, urllib.error.URLError("Connection reset by peer"), TimeoutError("timed out"),
                                   ConnectionResetError("Connection reset by peer"), refusal("Bad Gateway", 502)],
                         ids=["no failure", "connection refused", "timeout", "connection reset", "502 in front of GreyCat"])
def test_a_failed_status_read_of_a_task_is_retried(monkeypatch, error):
    """A reload of DBpedia reads the state of its tasks several thousand times: without a retry, the first failed read
    would stop the loader with the task still running. A failed status read is retried, the result of the task is
    returned, and the task is started only once."""
    wire = Wire({2} if error is not None else (), error)
    gc = client(monkeypatch, wire)
    waits = []
    result = gc.call_task("bulk_api::bulk_adopt_terms", common.Signed(["g", "automate/import/g", 0, 1], 1), sleep=waits.append)
    assert result == {"lines": 4, "next": 0} and wire.created == 1
    assert (1.0 in waits) is (error is not None), waits


def test_status_reads_that_keep_failing_are_retried_for_a_bounded_time_with_growing_waits(monkeypatch):
    """Failed status reads are retried with a growing wait (1, 2, 4… 60 s), for a time bounded by the
    RETRY_PATIENCE_SECONDS setting. Beyond it, the error is raised. The task is never started again."""
    wire = Wire({"always"}, urllib.error.URLError("Connection refused"))
    gc = client(monkeypatch, wire)
    waits = []
    with pytest.raises(urllib.error.URLError):
        gc.call_task("bulk_api::bulk_adopt_terms", common.Signed(["g", "automate/import/g", 0, 1], 1), sleep=waits.append, patience=200)
    assert wire.created == 1
    assert waits[:7] == [1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 60.0] and max(waits) == 60.0
    assert 200 <= sum(waits) < 200 + 60, sum(waits)


def test_a_refusal_from_greycat_is_not_retried(monkeypatch):
    """A refusal from GreyCat (4xx) is not a failure that passes: it is raised at once."""
    wire = Wire({1}, refusal("no such task", 400))
    gc = client(monkeypatch, wire)
    waits = []
    with pytest.raises(urllib.error.HTTPError):
        gc.call_task("bulk_api::bulk_adopt_terms", common.Signed(["g", "p", 0, 1], 1), sleep=waits.append)
    assert waits == [] and wire.polls == 1 and wire.created == 1


def test_only_a_network_failure_passes_by_itself():
    """What is retried, and what makes the loader wait for GreyCat to come back: network failures and 5xx. Not a
    refusal from GreyCat, nor a file error on the disk of the automation app (disk full), which is also an
    `OSError`."""
    for error in (urllib.error.URLError("Connection refused"), ConnectionResetError("reset"), TimeoutError("timed out"),
                  refusal("Bad Gateway", 502), refusal("Service Unavailable", 503)):
        assert common.passing(error) and bulk_load.lost_greycat(error), error
    for error in (refusal("refused", 400), refusal("unauthorized", 401), refusal("missing", 404), OSError(28, "No space left on device"),
                  FileNotFoundError("slice"), ValueError("unreadable answer"), common.TaskError("task 3 error")):
        assert not common.passing(error) and not bulk_load.lost_greycat(error), error
    assert bulk_load.lost_greycat(common.TaskLost("lost")) and not bulk_load.lost_greycat(common.TaskLate("still running"))


def test_the_read_of_the_result_is_retried_too(monkeypatch):
    wire = Wire()
    gc = client(monkeypatch, wire)
    answers = [urllib.error.URLError("Connection reset by peer"), {"lines": 2, "next": 0}]

    def get(path, timeout=60):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(gc, "get", get)
    assert gc.call_task("f::g", [], sleep=lambda _: None) == {"lines": 2, "next": 0} and wire.created == 1


# --- a task lost by GreyCat is not a refused task --------------------------------------------------------------------

@pytest.mark.parametrize("last, result, missed, lost", [
    ("error", {"message": "term number 3 is <a> in graph g and <b> in the sorted set"}, False, False),
    ("error", {"stack": [{"module": "bulk_api", "function": "bulk_adopt_terms", "line": 7}]}, False, True),
    ("error", {"message": "refused"}, True, True),
    ("cancelled", {"message": "cancelled"}, False, False),
], ids=["refused by the code", "cut by GreyCat stopping", "in error after GreyCat went silent", "cancelled"])
def test_a_task_cut_by_a_restart_of_greycat_is_told_apart_from_a_task_that_was_refused(monkeypatch, last, result, missed, lost):
    """GreyCat 8.4, stopped during a task, finds the task in "error" when it comes back, with a stack
    and no message. The loader must be able to run that task again, not one the code refused."""
    wire = Wire({2} if missed else (), urllib.error.URLError("Connection refused"), last=last)
    gc = client(monkeypatch, wire, result)
    with pytest.raises(common.TaskError) as caught:
        gc.call_task("bulk_api::bulk_adopt_terms", common.Signed(["g", "p", 0, 1], 1), sleep=lambda _: None)
    assert isinstance(caught.value, common.TaskLost) is lost, caught.value


def test_a_task_greycat_no_longer_knows_is_lost(monkeypatch):
    wire = Wire()
    monkeypatch.setattr(wire, "post", lambda url, *a, **k: [None] if url.endswith("load_api::task_states") else Wire.post(wire, url, *a, **k))
    gc = client(monkeypatch, wire)
    with pytest.raises(common.TaskLost):
        gc.call_task("f::g", [], sleep=lambda _: None)


class Results:
    """The result file of task 7 as GreyCat serves it: for the first `missing` reads, what `absent()` gives (raised if
    it is an exception, returned otherwise; a 404 by default), then the result written."""

    def __init__(self, result, missing, absent=lambda: refusal("not found", 404)):
        self.result, self.missing, self.absent, self.reads = result, missing, absent, 0

    def get(self, path, timeout=60):
        assert path == "files/automate/tasks/7/result.gcb?json", path
        self.reads += 1
        if self.reads > self.missing:
            return self.result
        answer = self.absent()
        if isinstance(answer, Exception):
            raise answer
        return answer


def racing(monkeypatch, wire, results):
    """A session on a GreyCat that answers through `wire` and serves the result of task 7 through `results`; its log
    goes to the list returned."""
    said = []
    monkeypatch.setattr(common, "post", wire.post)
    gc = common.GreyCat("http://greycat.invalid", password="x", log=said.append)
    monkeypatch.setattr(gc, "get", results.get)
    return gc, said


CONFLICT = {"message": "a triple was added to graph g or removed from it since the proof began: what was compared is no "
                       "longer what the graph holds, the proof starts again from its first term"}


@pytest.mark.parametrize("last", ["error", "ended"])
def test_a_result_written_after_the_task_shows_finished_is_read_again_until_it_is_there(monkeypatch, last):
    """GreyCat can show a task in "error" a moment before it writes `result.gcb`: the read of the result then answers
    404. Taken for `TaskLost`, a `bulk_adopt` refused for a conflict would pass for a lost GreyCat instead of starting
    the proof again. The result is read again, after 0.1 s then 0.2 s, each wait in the log, and the
    refusal comes through with its message."""
    results = Results(CONFLICT if last == "error" else {"lines": 4, "next": 0}, missing=2)
    gc, said = racing(monkeypatch, Wire(ends=1, last=last), results)
    waits = []
    if last == "ended":
        assert gc.call_task("bulk_api::bulk_adopt", common.Signed(["g"], 1), sleep=waits.append) == {"lines": 4, "next": 0}
    else:
        with pytest.raises(common.TaskError) as caught:
            gc.call_task("bulk_api::bulk_adopt", common.Signed(["g"], 1), sleep=waits.append)
        assert not isinstance(caught.value, common.TaskLost) and not bulk_load.lost_greycat(caught.value), caught.value
        assert caught.value.said == CONFLICT["message"] and "the proof starts again" in str(caught.value), caught.value
    assert waits == [0.1, 0.2] and results.reads == 3
    assert len(said) == 2 and all(f"task 7 {last}" in line and "404" in line for line in said), said


def test_an_empty_result_body_is_read_again_until_it_is_written(monkeypatch):
    """GreyCat can create `result.gcb` before it fills it: the read gives an empty body, not JSON yet (the
    `ValueError` that `json.loads(b"")` raises). Raised as it is, it would keep a `bulk_adopt` refused for a conflict
    from starting the proof again. An empty body is read again like a missing result."""
    results = Results(CONFLICT, missing=2, absent=lambda: json.JSONDecodeError("Expecting value", "", 0))
    gc, said = racing(monkeypatch, Wire(ends=1, last="error"), results)
    waits = []
    with pytest.raises(common.TaskError) as caught:
        gc.call_task("bulk_api::bulk_adopt", common.Signed(["g"], 1), sleep=waits.append)
    assert not isinstance(caught.value, common.TaskLost) and caught.value.said == CONFLICT["message"], caught.value
    assert waits == [0.1, 0.2] and results.reads == 3
    assert len(said) == 2 and all("not JSON" in line for line in said), said


def test_a_null_result_of_a_task_in_error_is_read_again_until_it_is_written(monkeypatch):
    """A task in error read with a null result is not lost at once: its result is read again until GreyCat has
    written it. The null result of an ended task is what a function that returns nothing gives: it is returned with no
    wait."""
    results = Results(CONFLICT, missing=2, absent=lambda: None)
    gc, said = racing(monkeypatch, Wire(ends=1, last="error"), results)
    waits = []
    with pytest.raises(common.TaskError) as caught:
        gc.call_task("bulk_api::bulk_adopt", common.Signed(["g"], 1), sleep=waits.append)
    assert not isinstance(caught.value, common.TaskLost) and caught.value.said == CONFLICT["message"], caught.value
    assert waits == [0.1, 0.2] and results.reads == 3
    assert len(said) == 2 and all("null" in line for line in said), said
    nothing = Results({"lines": 4, "next": 0}, missing=1, absent=lambda: None)
    gc, said = racing(monkeypatch, Wire(ends=1, last="ended"), nothing)
    waits = []
    assert gc.call_task("bulk_api::bulk_finish", common.Signed(["g"], 1), sleep=waits.append) is None
    assert waits == [] and nothing.reads == 1 and said == []


@pytest.mark.parametrize("last, raised", [("error", common.TaskLost), ("cancelled", common.TaskLost),
                                          ("ended", urllib.error.HTTPError)])
def test_a_result_never_written_is_waited_for_a_bounded_time(monkeypatch, last, raised):
    """A result that stays missing is read again with a growing wait (0.1 s, 0.2, 0.4… 5 s), for RESULT_WAIT seconds
    at most. Then a task that did not end counts as cut short before it wrote its result (`TaskLost`), and the 404 of
    an ended task is raised. The task is never started again."""
    wire = Wire(ends=1, last=last)
    gc, said = racing(monkeypatch, wire, Results(None, missing=10**9))
    waits = []
    with pytest.raises(raised) as caught:
        gc.call_task("bulk_api::bulk_adopt", common.Signed(["g"], 1), sleep=waits.append)
    assert (raised is not urllib.error.HTTPError or caught.value.code == 404) and wire.created == 1
    assert waits[:7] == [0.1, 0.2, 0.4, 0.8, 1.6, 3.2, 5.0] and max(waits) == 5.0
    assert common.RESULT_WAIT <= sum(waits) < common.RESULT_WAIT + 5.0, sum(waits)
    assert len(said) == len(waits)


def test_the_bound_on_a_missing_result_also_counts_the_time_its_reads_take(monkeypatch):
    """A GreyCat slow to answer: the first read of the result takes longer than RESULT_WAIT on the clock. The bound
    is then reached with no wait counted, and the result is not read again."""
    now = [0.0]

    def slow():
        now[0] += common.RESULT_WAIT + 1.0  # the read answers 404 after more than the whole bound
        return refusal("not found", 404)

    results = Results(None, missing=10**9, absent=slow)
    gc, said = racing(monkeypatch, Wire(ends=1, last="error"), results)
    waits = []
    with pytest.raises(common.TaskLost):
        gc.call_task("bulk_api::bulk_adopt", common.Signed(["g"], 1), sleep=waits.append, clock=lambda: now[0])
    assert waits == [] and results.reads == 1 and said == []


def test_a_task_in_error_after_greycat_went_silent_is_lost_without_waiting_for_its_result(monkeypatch):
    """Once GreyCat stopped answering while the task ran, a task in error is lost whatever its result says: a missing
    result is not waited for."""
    results = Results(None, missing=10**9)
    gc, said = racing(monkeypatch, Wire({1}, urllib.error.URLError("Connection refused"), ends=1, last="error"), results)
    waits = []
    with pytest.raises(common.TaskLost):
        gc.call_task("bulk_api::bulk_adopt", common.Signed(["g"], 1), sleep=waits.append)
    assert waits == [1.0] and results.reads == 1 and said == []


def test_an_ended_task_after_greycat_went_silent_waits_for_its_result(monkeypatch):
    """A failed status read does not make an ended task lost: its result is what the caller needs, and it is read
    again until GreyCat has written it."""
    results = Results({"lines": 4, "next": 0}, missing=2)
    gc, said = racing(monkeypatch, Wire({1}, urllib.error.URLError("Connection refused"), ends=1, last="ended"), results)
    waits = []
    assert gc.call_task("bulk_api::bulk_adopt", common.Signed(["g"], 1), sleep=waits.append) == {"lines": 4, "next": 0}
    assert waits == [1.0, 0.1, 0.2] and results.reads == 3 and len(said) == 2


def test_another_refusal_of_the_result_is_raised_at_once(monkeypatch):
    """Only a result not written yet (404, a body that is not JSON, null) is read again: any other refusal is raised
    with no wait."""
    results = Results(None, missing=1, absent=lambda: refusal("forbidden", 403))
    gc, said = racing(monkeypatch, Wire(ends=1, last="error"), results)
    waits = []
    with pytest.raises(urllib.error.HTTPError) as caught:
        gc.call_task("bulk_api::bulk_adopt", common.Signed(["g"], 1), sleep=waits.append)
    assert caught.value.code == 403 and waits == [] and results.reads == 1 and said == []


def test_a_task_that_lasts_too_long_is_late_not_lost(monkeypatch):
    """A task longer than the time allowed is still running: the loader does not run it again alongside."""
    wire = Wire(ends=10**9)
    gc = client(monkeypatch, wire)
    with pytest.raises(common.TaskLate) as caught:
        gc.call_task("f::g", [], timeout=20, poll=5, sleep=lambda _: None)
    assert isinstance(caught.value, TimeoutError) and not bulk_load.lost_greycat(caught.value)


# --- the loader's session is reopened when GreyCat refuses it ---------------------------------------------------------

class Sessions:
    """A GreyCat whose session expires: it accepts only the last session opened, and refuses the others (401)."""

    def __init__(self):
        self.opened, self.seen, self.created = 0, [], 0

    def post(self, url, data, token=None, timeout=1800, extra=None):
        if url.endswith("runtime::Identity::login"):
            self.opened += 1
            return f"session-{self.opened}"
        self.seen.append((url.rsplit("/", 1)[-1], token))
        if token != f"session-{self.opened}":
            raise refusal("unauthorized", 401)
        if extra and "task" in extra:
            self.created += 1
            return {"task_id": 3}
        if url.endswith("load_api::task_states"):
            return [{"status": "ended"}]
        return {"fn": url.rsplit("/", 1)[-1], "args": json.loads(data)}


def test_a_call_refused_because_the_session_expired_opens_a_new_session_and_is_sent_again(monkeypatch):
    """A GreyCat session lasts one day by default (GREYCAT_VALIDITY=1day, read in the help of `greycat serve`). The
    loader opens a new one when GreyCat refuses its session: without it, past that time, all its calls would be
    refused (401), the reopening of the graph too. On a 401, a new session is opened and the call sent again."""
    wire = Sessions()
    monkeypatch.setattr(common, "post", wire.post)
    gc = common.GreyCat("http://greycat.invalid", password="x")
    assert gc.call("bulk_api::bulk_progress", ["g"])["args"] == ["g"] and wire.opened == 1
    wire.opened += 1  # the loader's session is no longer accepted
    assert gc.call("bulk_api::bulk_release", ["g", 1, 2])["args"] == ["g", 1, 2]
    assert wire.opened == 3 and gc.sessions == 2
    assert wire.seen[-2:] == [("bulk_api::bulk_release", "session-1"), ("bulk_api::bulk_release", "session-3")]
    # starting a task refused at the door is sent again: GreyCat did nothing with it
    wire.opened += 1
    monkeypatch.setattr(gc, "get", lambda path, timeout=60: True)
    assert gc.call_task("bulk_api::bulk_finish", common.Signed(["g", 1], 1), sleep=lambda _: None) is True and wire.created == 1


def test_the_call_is_sent_again_once_only_and_the_log_says_so(monkeypatch):
    """The retry after a 401 happens once and is logged: a second 401, on the new session, is raised with no further
    attempt."""
    wire, said = Sessions(), []
    monkeypatch.setattr(common, "post", wire.post)
    gc = common.GreyCat("http://greycat.invalid", password="test-secret", log=said.append)
    wire.opened += 1   # the loader's session is no longer accepted

    def refusing(url, data, token=None, timeout=1800, extra=None):
        if url.endswith("runtime::Identity::login"):
            return wire.post(url, data, token, timeout, extra)
        wire.seen.append((url.rsplit("/", 1)[-1], token))
        raise refusal("unauthorized", 401)

    monkeypatch.setattr(common, "post", refusing)
    with pytest.raises(urllib.error.HTTPError) as caught:
        gc.call("bulk_api::bulk_progress", ["g"])
    assert caught.value.code == 401
    assert wire.seen == [("bulk_api::bulk_progress", "session-1"), ("bulk_api::bulk_progress", "session-3")], wire.seen
    assert len(said) == 1 and "401" in said[0] and "replayed once" in said[0], said
    assert "test-secret" not in said[0] and "session-" not in said[0], "the log shows neither the password nor the session"


def test_a_call_accepted_at_once_logs_nothing(monkeypatch):
    wire, said = Sessions(), []
    monkeypatch.setattr(common, "post", wire.post)
    gc = common.GreyCat("http://greycat.invalid", password="x", log=said.append)
    assert gc.call("bulk_api::bulk_progress", ["g"])["args"] == ["g"] and said == []


def test_a_wrong_password_ends_on_the_refusal_of_the_new_session(monkeypatch):
    wire = Sessions()
    monkeypatch.setattr(common, "post", wire.post)
    gc = common.GreyCat("http://greycat.invalid", password="x")
    wire.opened += 1

    def closed(url, data, token=None, timeout=1800, extra=None):
        if url.endswith("runtime::Identity::login"):
            raise refusal("bad credentials", 401)
        return wire.post(url, data, token, timeout, extra)

    monkeypatch.setattr(common, "post", closed)
    with pytest.raises(urllib.error.HTTPError):
        gc.call("bulk_api::bulk_progress", ["g"])
    assert len(wire.seen) == 1, "the call is sent again only with a new session"


def test_a_file_sent_as_a_stream_is_sent_whole_again_after_a_new_session(monkeypatch, tmp_path):
    """Uploading a slice sends a file as a stream. Sent again after a 401, it starts again from the beginning of the
    file."""
    wire = Sessions()
    monkeypatch.setattr(common, "post", wire.post)
    gc = common.GreyCat("http://greycat.invalid", password="x")
    wire.opened += 1
    received = []

    class Answer:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b""

    def urlopen(request, timeout=0):
        body = request.data.read()
        received.append((request.get_header("Authorization"), body))
        if request.get_header("Authorization") != f"session-{wire.opened}":
            raise refusal("unauthorized", 401)
        return Answer()

    monkeypatch.setattr(common, "urlopen", urlopen)
    local = tmp_path / "slice"
    local.write_bytes(b"1\t2\t3\n4\t5\t6\n")
    with open(local, "rb") as f:
        assert gc.put_file("import/g_links", f, size=14) == "automate/import/g_links"
    assert received == [("session-1", b"1\t2\t3\n4\t5\t6\n"), ("session-3", b"1\t2\t3\n4\t5\t6\n")]


# --- a proof refused at its end starts again by itself ---------------------------------------------------------------

def test_a_proof_refused_at_its_end_starts_again(tmp_path):
    """The end of the proof (`bulk_adopt`) is a task: its refusal arrives as a `TaskError`, not an `HTTPError`.
    Missing it, the refusal "the proof starts again" would stop the loader after all the slices. The loader restarts
    the proof, and the log says it starts again, with the reason."""
    old = {**FINISHED, "stamped": False, "sort": 0}

    class Late(Target):
        times = 1

        def call_task(self, fn, args, task_class):
            if fn == "bulk_api::bulk_adopt" and self.times > 0:
                self.times -= 1
                self._note(fn, args)
                raise common.TaskError('task 9 error: {"message": "a triple was added to graph g or removed from it since '
                                       'the proof began: what was compared is no longer what the graph holds, the proof starts again from its first term"}')
            return super().call_task(fn, args, task_class)

    logs, rows = [], []
    gc = Late(old)
    bulk_load.load(gc, "g", proof_opener(tmp_path), [], rows.append, tmp_path, MANIFEST, log=logs.append, redo_words=True)
    assert [args[2] for args in gc.args["bulk_api::bulk_adopt_terms"]] == [0, 0]
    assert sum("proof cancelled" in line for line in logs) == 1
    notes = [row["note"] for row in rows if row["pass"] == bulk_load.TRACKING]
    assert notes == ["terms_proof: proof started again, a write landed at the end of the proof"], notes


def test_a_proof_refused_at_its_end_for_another_reason_stops_the_loader_with_the_reason(tmp_path):
    class Wrong(Target):
        def call_task(self, fn, args, task_class):
            if fn == "bulk_api::bulk_adopt":
                raise common.TaskError('task 9 error: {"message": "graph g holds 4 values, 3 are announced and 3 were compared: the graph is not bound"}')
            return super().call_task(fn, args, task_class)

    with pytest.raises(bulk_load.Stop, match="proof refused by GreyCat: .*the graph is not bound"):
        bulk_load.load(Wrong({**FINISHED, "stamped": False, "sort": 0}), "g", proof_opener(tmp_path), [], lambda row: None, tmp_path,
                       MANIFEST, log=lambda _: None)


# --- a stop signal received while the graph is being held reopens it -------------------------------------------------

@pytest.mark.parametrize("moment", ["during the hold call", "during the log line that follows"])
def test_a_stop_signal_while_the_graph_is_being_held_reopens_it(tmp_path, moment):
    """Taking the hold and the log line that follows it sit inside the zone that reopens: a TERM received while the
    loader waits for GreyCat's answer (graph already held), or during the log line, reopens the graph.
    The test raises the exception the loader itself raises when it receives a signal (`StopRequested`)."""
    class Holding(Doors):
        closed = False

        def call(self, fn, args=(), timeout=0):
            answer = super().call(fn, args, timeout)
            if fn == "bulk_api::bulk_hold":
                self.closed = True  # GreyCat has held the graph
                if "call" in moment:
                    raise bulk_load.StopRequested("stop requested (signal SIGTERM)")
            if fn == "bulk_api::bulk_release":
                self.closed = False
            return answer

    gc = Holding(FINISHED)
    said = []

    def log(text):
        said.append(text)
        if "log line" in moment and "closed to single writes" in text:
            raise bulk_load.StopRequested("stop requested (signal SIGTERM)")

    with pytest.raises(bulk_load.StopRequested):
        bulk_load.load(gc, "g", proof_opener(tmp_path), [], lambda row: None, tmp_path, MANIFEST, log=log)
    assert not gc.closed, f"the loader exits on a signal received {moment} and leaves the graph held: calls {gc.order}, said: {said}"
    assert gc.order[-1] == "bulk_api::bulk_release" and gc.args["bulk_api::bulk_release"][0][:2] == ["g", bulk_load.stamp_of(MANIFEST)]


# --- the hold of a dead loader is taken over without the graph opening -----------------------------------------------

# GreyCat's refusal, compared as it is
HELD = ("hold-taken {0} {1}: graph g is held by another loader (sorted set 7), seen {0} s ago: two loaders must not run on one graph. "
        "Its hold may be taken over after {1} s of silence")


class Leased(Doors):
    """A GreyCat that refuses the hold as long as `answers` holds a refusal: (silence of the holder, lease)."""

    def __init__(self, progress, answers):
        super().__init__(progress)
        self.answers = list(answers)

    def call(self, fn, args=(), timeout=0):
        if fn == "bulk_api::bulk_hold" and self.answers:
            self._note(fn, args)
            answer = self.answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            raise refusal(HELD.format(*answer))
        return super().call(fn, args, timeout)


def test_a_launch_takes_over_the_hold_of_a_dead_loader_once_its_lease_has_run_out(tmp_path):
    """A loader killed outright, the automation app restarted with the same settings. The relaunch waits for the dead
    loader's lease to run out (300 s, 40 of them already gone), takes its hold over, loads, then reopens. The graph
    never opens in between: no `bulk_open`, a single reopening, at the end."""
    gc, waits, logs = Leased(FINISHED, [(40, 300)]), [], []
    stats = bulk_load.load(gc, "g", proof_opener(tmp_path), [], lambda row: None, tmp_path, MANIFEST, log=logs.append, sleep=waits.append)
    assert waits == [261] and stats["closed"] == 0
    assert gc.order[:4] == ["load_api::create_graph", "bulk_api::bulk_hold", "bulk_api::bulk_hold", "bulk_api::bulk_progress"]
    assert "bulk_api::bulk_open" not in gc.order and gc.order.count("bulk_api::bulk_release") == 1 and gc.order[-1] == "bulk_api::bulk_release"
    mark = gc.args["bulk_api::bulk_hold"][0][2]
    assert gc.args["bulk_api::bulk_hold"] == [["g", bulk_load.stamp_of(MANIFEST), mark, bulk_load.LEASE, False]] * 2
    assert gc.args["bulk_api::bulk_release"] == [["g", bulk_load.stamp_of(MANIFEST), mark]]
    assert "seen 40 s ago (lease of 300 s): waiting 261 s" in logs[0]


def test_two_live_loaders_on_one_graph_remain_impossible(tmp_path):
    """The second launch waits for the first one's lease to run out. The first has signed in the meantime (seen 3 s
    ago): it is alive. The second stops, reads nothing, writes nothing and reopens nothing."""
    gc, waits = Leased(FINISHED, [(200, 300), (3, 300)]), []
    with pytest.raises(bulk_load.Stop, match="another loader is alive on graph g"):
        bulk_load.load(gc, "g", proof_opener(tmp_path), [], lambda row: None, tmp_path, MANIFEST, log=lambda _: None, sleep=waits.append)
    assert gc.order == ["load_api::create_graph", "bulk_api::bulk_hold", "bulk_api::bulk_hold"] and waits == [101]


def test_a_loader_whose_hold_was_taken_over_stops_before_its_next_slice_and_reopens_nothing(tmp_path):
    """A loader that stayed silent for longer than its lease (frozen, cut off from GreyCat): another launch has taken
    its hold over. Its next heartbeat tells it so (`bulk_beat` answers false). It stops before sending its next
    slice, and its exit does not reopen the other loader's graph."""
    class Ousted(Doors):
        def call(self, fn, args=(), timeout=0):
            answer = super().call(fn, args, timeout)
            return False if fn in ("bulk_api::bulk_beat", "bulk_api::bulk_release") else answer

    gc, logs = Ousted(FINISHED), []
    hold = bulk_load.Hold(gc, "g", 7, 11, lease=4, log=logs.append, pause=brisk)
    assert hold.take() is True
    hold.check()
    hold.start()
    try:
        assert hold.lost.wait(60), "the heartbeat did not say the hold was lost"
    finally:
        hold.stop()
    assert gc.args["bulk_api::bulk_beat"] == [["g", 7, 11]]
    send = bulk_load.sender(gc, "g", "links", "bulk_api::bulk_links", tmp_path, before=hold.check)
    with pytest.raises(bulk_load.Stop, match="no longer holds graph"):
        send(0, iter([b"1\t2\t3"]), 0)
    assert "bulk_api::bulk_links" not in gc.order and gc.files == {}
    assert bulk_load.reopen(gc, "g", logs.append, 7, 11) is False and "was no longer held by this loader" in logs[-1]


def test_heartbeats_go_on_while_greycat_does_not_answer(tmp_path):
    """A failed heartbeat (GreyCat silent for a moment) stops nothing: the next one goes through."""
    class Flaky(Doors):
        beats = 0

        def call(self, fn, args=(), timeout=0):
            if fn == "bulk_api::bulk_beat":
                self.beats += 1
                if self.beats == 1:
                    raise urllib.error.URLError("Connection refused")
            return super().call(fn, args, timeout)

    gc = Flaky(FINISHED)
    hold = bulk_load.Hold(gc, "g", 7, 11, lease=4, log=lambda _: None, pause=brisk)
    hold.take()
    hold.start()
    try:
        deadline = time.time() + 60
        while gc.beats < 2 and time.time() < deadline:
            time.sleep(0.05)
    finally:
        hold.stop()
    assert gc.beats >= 2 and not hold.lost.is_set()
    hold.check()


def test_take_over_hold_asks_for_the_hold_by_force(monkeypatch, tmp_path, capsys):
    """With TAKE_OVER_HOLD=1, the hold is requested "by force": it passes to this launch without the graph opening.
    Without it, it is requested as any other."""
    gc = Doors(FINISHED)
    monkeypatch.delenv("RELEASE_HOLD", raising=False)
    run_main(monkeypatch, tmp_path, gc, TAKE_OVER_HOLD="1")
    capsys.readouterr()
    assert gc.args["bulk_api::bulk_hold"][0][3:] == [bulk_load.LEASE, True] and "bulk_api::bulk_open" not in gc.order
    gc = Doors(FINISHED)
    run_main(monkeypatch, tmp_path, gc, TAKE_OVER_HOLD="")
    capsys.readouterr()
    assert gc.args["bulk_api::bulk_hold"][0][3:] == [bulk_load.LEASE, False]

# --- GreyCat restarts mid-load, the loader waits for it to come back and resumes -------------------------------------

class Restarting(Doors):
    """A GreyCat that restarts: progress read number `at` fails, then it stops answering for `down` calls, then it
    comes back."""

    def __init__(self, progress, at=1, down=2, error=None):
        super().__init__(progress)
        self.at, self.down, self.reads, self.error = at, down, 0, error or urllib.error.URLError("Connection refused")

    def call(self, fn, args=(), timeout=0):
        if fn == "bulk_api::bulk_progress":
            self.reads += 1
            if self.reads == self.at:
                self._note(fn, args)
                raise self.error
        elif self.reads >= self.at and self.down > 0:
            self.down -= 1
            self._note(fn, args)
            raise urllib.error.URLError("Connection refused")
        return super().call(fn, args, timeout)


def test_the_loader_waits_for_greycat_to_come_back_and_resumes_where_it_stands(tmp_path):
    """GreyCat restarts during the load. The loader waits for GreyCat to come back, takes its own hold back (same
    mark), reads where GreyCat stands and finishes, so that the graph is not left held with no loader. The graph is
    reopened only at the end."""
    gc, waits, logs = Restarting(FINISHED, down=2), [], []
    stats = bulk_load.load(gc, "g", proof_opener(tmp_path), [], lambda row: None, tmp_path, MANIFEST, log=logs.append, sleep=waits.append,
                           redo_words=True)
    assert stats["closed"] == 0 and waits == [2.0, 4.0]
    holds = gc.args["bulk_api::bulk_hold"]
    assert len(holds) == 4 and len({tuple(args) for args in holds}) == 1, "the hold is taken back under the same mark"
    assert gc.order.count("bulk_api::bulk_release") == 1 and gc.order[-1] == "bulk_api::bulk_release"
    assert any("waiting for it to come back" in line for line in logs) and any("GreyCat is back" in line and "resumption 1 of" in line for line in logs)


def test_a_greycat_that_does_not_come_back_in_time_stops_the_loader_and_the_graph_stays_held(tmp_path):
    """The wait is bounded (RECOVERY_WAIT_SECONDS). Beyond it, the loader stops with a message giving the reason. The graph stays held for the
    relaunch, which will take the hold and the proof over."""
    gc, waits, logs = Restarting(FINISHED, down=10**9), [], []
    with pytest.raises(bulk_load.Stop, match="GreyCat did not come back within 100 s"):
        bulk_load.load(gc, "g", proof_opener(tmp_path), [], lambda row: None, tmp_path, MANIFEST, log=logs.append, sleep=waits.append,
                       back=100)
    assert 100 <= sum(waits) < 100 + 30 and waits[:5] == [2.0, 4.0, 8.0, 16.0, 30.0]
    assert any("stays closed to writes" in line and "Start the loader again with the same settings" in line for line in logs)


def test_the_number_of_resumptions_is_bounded(tmp_path):
    class Losing(Doors):
        def call(self, fn, args=(), timeout=0):
            if fn == "bulk_api::bulk_progress":
                self._note(fn, args)
                raise common.TaskLost("task 4 error (GreyCat restarted)")
            return super().call(fn, args, timeout)

    gc = Losing(FINISHED)
    with pytest.raises(bulk_load.Stop, match="GreyCat was lost 4 times"):
        bulk_load.load(gc, "g", proof_opener(tmp_path), [], lambda row: None, tmp_path, MANIFEST, log=lambda _: None, sleep=lambda _: None,
                       resumes=3)
    assert gc.order.count("bulk_api::bulk_progress") == 4 and gc.order[-1] == "bulk_api::bulk_release"


def test_a_refusal_from_greycat_is_never_taken_for_a_restart(tmp_path):
    gc = Restarting(FINISHED, error=refusal("graph g is bound to another sorted set"))
    with pytest.raises(urllib.error.HTTPError):
        bulk_load.load(gc, "g", proof_opener(tmp_path), [], lambda row: None, tmp_path, MANIFEST, log=lambda _: None, sleep=lambda _: None)
    assert gc.order.count("bulk_api::bulk_hold") == 1 and gc.order[-1] == "bulk_api::bulk_release"


def test_a_slice_ended_by_greycat_during_the_outage_is_not_an_error_after_it():
    """After an outage, a task from before the outage may have finished: the slice sent again is "not the next one".
    The loader reads where GreyCat stands and goes on.
    (The same refusal with no outage before it does not stop the loader at the first attempt either. It is the slice
    of a dead loader, finished after its hold was taken over: the load reads where GreyCat stands, all the same. A
    refusal that keeps coming back stops the loader after RECOVERIES_MAX resumptions, saying why.)"""
    late = common.TaskError('task 5 error: {"message": "pass links: this slice comes after 4 lines but the graph holds 8 lines of this pass"}')
    hold = bulk_load.Hold(Doors(FINISHED), "g", 7, 11, log=lambda _: None)
    outcomes = [urllib.error.URLError("Connection refused"), late, "done"]

    def run():
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    tries = []

    def refused():
        tries.append(1)
        raise late

    assert bulk_load.steady(run, hold, log=lambda _: None, sleep=lambda _: None) == "done"
    with pytest.raises(bulk_load.Stop, match="is not the next one.*RECOVERIES_MAX=2"):
        bulk_load.steady(refused, hold, log=lambda _: None, sleep=lambda _: None, resumes=2)
    assert len(tries) == 3


# --- index resets as background tasks, a reopening that does not block signals for five minutes ----------------------

def test_emptying_an_index_goes_through_a_background_task(tmp_path):
    """`bulk_reset_words` and `bulk_reset_value_keys` throw away a whole index. As direct calls, GreyCat's native
    timeout (GREYCAT_REQUEST_TTL) would cut them short on a large graph: cancelled after the whole proof, at every
    relaunch."""
    class Tasks(Doors):
        def __init__(self, progress):
            super().__init__(progress)
            self.tasks, self.direct = [], []

        def call(self, fn, args=(), timeout=0):
            self.direct.append(fn)
            return super().call(fn, args, timeout)

        def call_task(self, fn, args, task_class):
            self.tasks.append(fn)
            before = len(self.direct)
            answer = super().call_task(fn, args, task_class)
            del self.direct[before:]
            return answer

    changed = {**MANIFEST, "word_split": 2, "value_key": 2}
    gc = Tasks({**FINISHED, "value_keys_made": 1, "words_made": 1})
    bulk_load.load(gc, "g", proof_opener(tmp_path), [], lambda row: None, tmp_path, changed, log=lambda _: None, redo_keys=True,
                   redo_words=True)
    for fn in ("bulk_api::bulk_reset_value_keys", "bulk_api::bulk_reset_words"):
        assert fn in gc.tasks and fn not in gc.direct, (fn, gc.tasks)


def test_an_index_reset_in_conflict_with_a_write_is_sent_again_as_a_task():
    # GreyCat's refusal of a conflicting write, compared as it is
    answers = [common.TaskError('task 3 error: {"message": "incompatible fusion, field=graph::Graph::guard"}'), True]

    def call():
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def lost():
        raise common.TaskLost("lost during a fusion")

    assert bulk_load.retry_on_conflict(call, wait=lambda _: None) is True and answers == []
    with pytest.raises(common.TaskLost):
        bulk_load.retry_on_conflict(lost, wait=lambda _: None)


def test_the_reopening_does_not_block_stop_signals_for_minutes():
    """`reopen` blocks TERM, HUP and INT during its call. The call waits 30 s at most: with a 300 s timeout, a silent
    GreyCat would keep the loader for five minutes with no way to stop it other than killing it."""
    class Timed(Doors):
        timeouts = {}

        def call(self, fn, args=(), timeout=0):
            self.timeouts[fn] = timeout
            return super().call(fn, args, timeout)

    gc = Timed(FINISHED)
    assert bulk_load.reopen(gc, "g", lambda _: None, 7, 11) is True and bulk_load.reopen(gc, "g", lambda _: None) is True
    assert gc.timeouts == {"bulk_api::bulk_release": 30, "bulk_api::bulk_open": 30}


# --- the verification does not call a graph complete when one of its indexes is emptied and not reloaded --------------

SAMPLE = [("<e:s>", "<e:p>", '"v"')]
FULL = {**STATS, "triples": 1, "values": 1, "links": 0, "tidied": 0, "pending": 0, "closed": 0,
        "predicates_indexed": True, "values_indexed": True, "words_indexed": True}


@pytest.mark.parametrize("stats, named", [
    (FULL, []),
    ({**FULL, "words_indexed": False}, ["word index"]),
    ({**FULL, "values_indexed": False}, ["value index"]),
    ({**FULL, "predicates_indexed": False, "values_indexed": False}, ["predicate index", "value index"]),
], ids=["all complete", "words", "values", "predicates and values"])
def test_the_verification_does_not_call_complete_a_graph_whose_index_is_not_declared_complete(stats, named):
    """A loader killed after emptying an index leaves a graph that refuses every write (value index) or answers
    "nothing" to every word search. `verify.py` does not report it "complete"."""
    words = (1, [], 0) if stats["words_indexed"] else None  # as in `main`: the word index is probed only when declared complete
    out = verify.report("s", "g", 1, 1, stats, SAMPLE, [], (0, [], 0), None, (1, [], 0), words, (0, []))
    assert out["incomplete_indexes"] == named and out["complete"] is (not named)


def test_a_graph_deliberately_without_a_word_index_is_declared_so_by_a_setting():
    stats = {**FULL, "words_indexed": False}
    out = verify.report("s", "g", 1, 1, stats, SAMPLE, [], (0, [], 0), None, (1, [], 0), None, (0, []), no_words=True)
    assert out["complete"] is True and out["incomplete_indexes"] == [] and "word index not probed" in out["unchecked"]
    assert verify.unfinished({**stats, "values_indexed": False}, no_words=True) == ["value index"]
    # Counts without these flags do not pass for "complete". Fail fast: the verification requires the whole answer of
    # load_api::stats before reading it (see test_bulk_loader_lease, missing field).


def test_a_refused_probe_makes_the_report_incomplete():
    out = verify.report("s", "g", 1, 1, {**FULL, "values_indexed": False}, SAMPLE, [], (0, [], 0), None, None, None, None,
                        refused=["value index: status 400: graph g is being loaded"])
    assert out["complete"] is False and out["refused_probes"] == ["value index: status 400: graph g is being loaded"]


# --- the loader log does not decide where a load resumes -------------------------------------------------------------

def test_the_log_does_not_decide_where_a_load_resumes(tmp_path):
    """Resumption follows GreyCat (`held`), not the log: a log full of slices from an earlier proof makes no
    slice be skipped."""
    rows = [{"pass": "terms_proof", "slice": str(i), "lines": "4", "seconds": "1", "timestamp": "x"} for i in range(50)]
    rows += [{"pass": "words", "slice": str(i), "lines": "4", "seconds": "1", "timestamp": "x"} for i in range(50)]
    sent = []
    total = bulk_load.load_pass("words", iter([b"a", b"b", b"c", b"d", b"e"]),
                                lambda index, slice_lines, before: sent.append((index, before, list(slice_lines))) or len(sent[-1][2]),
                                rows, lambda row: None, size=2, held=1)
    assert total == 5 and [before for _, before, _ in sent] == [1, 3] and sent[0][2] == [b"b", b"c"]


# --- slice numbers carry on from one launch to the next, and the log says what resumes --------------------------------

def test_the_log_of_a_resumed_proof_carries_on_from_its_slice_and_says_so(tmp_path):
    """A resumed proof carries on with its slice numbers: started again from 0, the log would carry "terms_proof,
    slice 0" twice, and one could not tell whether the proof had resumed or started again. The first slice of a proof resumed after
    4 lines, in slices of 2, carries number 2, and a tracking line records it."""
    stamp = bulk_load.stamp_of(MANIFEST)
    under_way = {**FINISHED, "stamped": False, "sort": 0, "adopting": stamp, "adopt_terms": 4, "adopt_values": 0, "adopt_links": 0}
    rows, logs = [], []
    gc = Target(under_way)
    bulk_load.load(gc, "g", proof_opener(tmp_path), [], rows.append, tmp_path, MANIFEST, size=2, log=logs.append)
    terms = [(row["slice"], row["lines"]) for row in rows if row["pass"] == "terms_proof"]
    assert gc.args["bulk_api::bulk_adopt_terms"][0][2] == 4, "the proof does resume after the 4 lines already compared"
    assert [number for number, _ in terms] == [2, 3, 4], f"the resumed proof writes its slices like a new proof: {terms}"
    first = rows[0]
    assert (first["pass"], first["slice"], first["lines"]) == (bulk_load.TRACKING, 2, 0)
    assert first["note"] == "terms_proof: resumed at slice 2, 4 lines already done in GreyCat"
    assert any("proof resumed where GreyCat stands: 4 addresses" in line for line in logs)
    # the values and the links of this proof start from their first line: slice 0, without a tracking line
    assert [row["slice"] for row in rows if row["pass"] == "values_proof"][0] == 0
    assert sum(row["pass"] == bulk_load.TRACKING for row in rows) == 1


def test_a_proof_that_starts_again_says_so_with_the_reason_and_numbers_from_zero(tmp_path):
    """The log already carries the slices of a proof, and GreyCat no longer holds any (a write went through): the
    proof starts again at slice 0, and a tracking line says "proof started again", with the reason."""
    before = [{"pass": "terms_proof", "slice": str(i), "lines": "2", "seconds": "1", "timestamp": "x", "note": ""} for i in range(3)]
    rows, logs = [], []
    bulk_load.load(Target({**FINISHED, "stamped": False, "sort": 0}), "g", proof_opener(tmp_path), before, rows.append, tmp_path, MANIFEST,
                   size=2, log=logs.append)
    assert rows[0]["pass"] == bulk_load.TRACKING and rows[0]["slice"] == 0
    assert rows[0]["note"].startswith("terms_proof: proof started again, GreyCat holds no proof under way for this set")
    assert [row["slice"] for row in rows if row["pass"] == "terms_proof"] == [0, 1, 2, 3, 4]
    assert any("proof started again at its first address" in line for line in logs)


def test_the_number_of_the_next_slice_follows_what_greycat_holds():
    def rows(*lines, name="links", start=0):
        return [{"pass": name, "slice": str(start + i), "lines": str(count)} for i, count in enumerate(lines)]

    assert bulk_load.first_slice([], "links", 0, 2) == 0
    assert bulk_load.first_slice(rows(2, 2), "links", 4, 2) == 2
    # slices that end with their subject are longer than the size asked for: the log counts them
    assert bulk_load.first_slice(rows(5, 7, 4), "links", 16, 4) == 3
    # a slice finished by GreyCat but not logged, or no log at all: the count is worked out from the size
    assert bulk_load.first_slice(rows(2), "links", 4, 2) == 2 and bulk_load.first_slice([], "links", 5, 2) == 3
    # the slices of an earlier load do not count: the pass has started again from its slice 0 since
    assert bulk_load.first_slice(rows(4, 4, 4) + rows(2, 2), "links", 4, 2) == 2
    # the lines of another pass and the tracking lines do not count
    assert bulk_load.first_slice(rows(2, 2) + rows(9, name="words") + rows(0, name=bulk_load.TRACKING), "links", 4, 2) == 2


def test_a_words_pass_loaded_again_starts_again_at_slice_zero(tmp_path):
    """The words pass of a reload numbers its slices from zero, not from where the first load left off."""
    before = [{"pass": "words", "slice": str(i), "lines": "2", "seconds": "1", "timestamp": "x", "note": ""} for i in range(2)]
    rows = []
    changed = {**MANIFEST, "word_split": 2}
    bulk_load.load(Target({**FINISHED, "words_made": 1}), "g", proof_opener(tmp_path), before, rows.append, tmp_path, changed, size=2,
                   log=lambda _: None, redo_words=True)
    assert [row["slice"] for row in rows if row["pass"] == "words"] == [0, 1]


# --- the end-of-suite check fails when a test server is still alive ---------------------------------------------------

@pytest.mark.parametrize("left", [False, True], ids=["nothing left", "a group still alive"])
def test_the_end_of_suite_check_fails_when_a_test_server_is_left_alive(tmp_path, left):
    """A suite run in a separate folder, with the suite's `conftest.py`: a module there records a process
    group in `STARTED` and leaves it alive, or stops it. The suite must end in failure in the first case only, naming
    the group."""
    import sys
    folder = tmp_path / "tools"
    folder.mkdir()
    shutil.copy(HERE / "conftest.py", folder / "conftest.py")
    (folder / "test_integration_loading.py").write_text(textwrap.dedent(f"""\
        import os, signal, subprocess
        STARTED, STOPS, SLOW = [], [], []
        def test_one():
            p = subprocess.Popen(["sleep", "120"], start_new_session=True)
            STARTED.append((p.pid, "storage"))
            open({str(tmp_path / "pid")!r}, "w").write(str(p.pid))
            if not {left!r}:
                os.killpg(p.pid, signal.SIGKILL)
                p.wait()
                STOPS.append((p.pid, 0.1, False))
        """))
    done = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(folder)], capture_output=True, text=True,
                          cwd=folder, timeout=120)
    pid = int((tmp_path / "pid").read_text())
    try:
        if left:
            assert done.returncode != 0 and f"group {pid}" in done.stdout, done.stdout[-600:]
        else:
            assert done.returncode == 0, done.stdout[-600:]
    finally:
        try:
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


# --- a failed upload of the log does not stop the load ----------------------------------------------------------------

class Loading(Doors):
    """A GreyCat that counts what it receives: the progress follows the slices."""

    def call_task(self, fn, args, task_class):
        answer = super().call_task(fn, args, task_class)
        if isinstance(answer, dict):
            key = {f: bulk_load.PROGRESS[n] for n, _, f in (*bulk_load.PASSES, bulk_load.WORDS_PASS)}[fn]
            self.progress[key] = self.progress.get(key, 0) + answer["lines"]
        if fn == "bulk_api::bulk_finish":
            self.progress.update(finished=True, counted=list(bulk_load.PASS_COUNTS))
        return answer


@pytest.mark.parametrize("fails", [(), (2,), (3, 4), "all"], ids=["every upload passes", "one upload fails", "two in a row", "all fail"])
def test_a_failed_upload_of_the_log_does_not_stop_the_load_and_is_retried(monkeypatch, tmp_path, capsys, fails):
    """The log is uploaded to the Cellar after each slice, and is only used for monitoring. A failed upload does not
    stop the loader: the load goes on, the failed upload is reported, and the next upload carries the whole log. If no
    upload goes through, the load still finishes, and its end says where the log was left."""
    class Flaky(S3):
        tries, sent = 0, []

        def upload_file(self, local, bucket, key):
            self.tries += 1
            if fails == "all" or self.tries in fails:
                raise RuntimeError("S3UploadFailedError: Failed to upload bulk_load_g.csv: 503 Service Unavailable")
            self.sent.append(Path(local).read_text().count("\n") - 1)

    cellar = Flaky()
    cellar.sent = []
    fresh = {**EMPTY_COUNTS, "finished": False, "words_finished": False, "stamped": False, "counted": []}
    gc = Loading(fresh)
    monkeypatch.setattr(common, "s3_client", lambda: cellar)
    monkeypatch.setattr(common, "target", lambda: gc)
    for name in ("LOAD_WORDS", "RELOAD_WORDS", "RELOAD_VALUE_KEYS", "DISTRICT_SIZE", "RESULTS_SUBFOLDER", "RELEASE_HOLD", "TAKE_OVER_HOLD"):
        monkeypatch.delenv(name, raising=False)
    for k, v in {"TARGET_GRAPH": "g", "SORTED_SET_PREFIX": "sort/g", "TARGET_NAME": "c", "WORK_DIR": str(tmp_path)}.items():
        monkeypatch.setenv(k, v)
    said = []
    code = bulk_load.cli(out=said.append)
    printed = capsys.readouterr().out
    assert code == 0 and "bulk_api::bulk_finish" in gc.order, said
    assert printed.count("log upload failed") == (cellar.tries if fails == "all" else len(fails))
    if fails == "all":
        assert cellar.sent == [] and "the log could not be uploaded to the Cellar; it stays in" in printed
    else:
        # seven passes of one slice: the last upload carries the seven lines, failed uploads included
        assert cellar.sent[-1] == 7 and "could not be uploaded" not in printed
        assert ("log uploaded, with the lines of the" in printed) is bool(fails)


def test_the_loader_waits_keep_their_service_defaults_outside_the_tests():
    """The suite shortens the loader's waits (conftest.py). Outside it, the defaults are those of the documentation:
    read here in a separate Python, without the suite's settings."""
    import sys
    env = {k: v for k, v in os.environ.items() if k not in ("RECOVERY_WAIT_SECONDS", "RETRY_PATIENCE_SECONDS", "HOLD_LEASE_SECONDS", "RECOVERIES_MAX")}
    done = subprocess.run([sys.executable, "-c", "import bulk_load, common; print(common.PATIENCE, bulk_load.BACK, bulk_load.LEASE, bulk_load.RESUMES)"],
                          capture_output=True, text=True, cwd=HERE, env=env, timeout=120)
    assert done.stdout.split() == ["900", "1800", "300", "10"], done.stdout + done.stderr


# --- safeguard: a shared test server that dies in the middle of a module is reported in plain words ------------------

def test_a_shared_test_server_that_dies_in_the_middle_of_a_module_is_named_with_the_end_of_its_log(tmp_path):
    """When a module's server dies, every following test fails on "Connection refused"; the suite names the server
    and shows the end of its log. A suite run separately, with the suite's `conftest.py` and server launcher: its
    server (a script that writes a line then dies) goes down during the first test. The first test is put in error
    and named, the second fails on the same message, with the end of the log."""
    import sys
    folder = tmp_path / "tools"
    folder.mkdir()
    for name in ("conftest.py", "test_integration_loading.py", "bulk_load.py", "common.py", "bulk_sort.py"):
        shutil.copy(HERE / name, folder / name)
    (folder / "test_module.py").write_text(textwrap.dedent(f"""\
        import time
        import test_integration_loading as loading
        def test_first():
            server = loading.launch(["bash", "-c", "echo 'lock lost: reason from the server' ; exit 7"], None, {str(tmp_path)!r},
                                    {str(tmp_path / "server.log")!r}, "server of the test module")
            server.wait(timeout=60)
        def test_second():
            pass
        """))
    done = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-rfE", str(folder / "test_module.py")],
                          capture_output=True, text=True, cwd=folder, timeout=180)
    out = done.stdout
    assert done.returncode != 0 and "1 passed, 1 failed" not in out, out[-800:]
    assert "server of the test module" in out and "launcher exited with code 7" in out and "lock lost: reason from the server" in out, out[-1500:]
    assert "test_module.py::test_first" in out and out.count("died without a test stopping it") >= 2, out[-1500:]


def test_a_sleep_of_the_machine_during_the_suite_is_measured_and_reported():
    """The wall clock moves on during a sleep, the monotonic clock does not. A sleep of 172 s (lid closed) is
    measured, recorded with the test under way, and reported with the dead server."""
    import conftest
    assert conftest.slept(1000.0, 50.0, [800.0, 22.0]) == 172.0
    assert conftest.slept(1000.0, 50.0, [990.0, 40.0]) == 0.0 and conftest.slept(1000.0, 50.0, [995.0, 40.0]) == 0.0
    kept, clocks = list(conftest.SLEEPS), list(conftest.CLOCKS)
    try:
        conftest.SLEEPS.clear()
        conftest.CLOCKS[:] = [time.time() - 200.0, time.monotonic() - 28.0]
        conftest.note_sleep("test_module.py::test_first")
        assert [seconds for seconds, _ in conftest.SLEEPS] == [172] and "172 s during test_module.py::test_first" in conftest.sleeps_said()
        assert "this is intended" in conftest.sleeps_said()
        conftest.note_sleep("test_module.py::test_second")
        assert len(conftest.SLEEPS) == 1
    finally:
        conftest.SLEEPS[:] = kept
        conftest.CLOCKS[:] = clocks
