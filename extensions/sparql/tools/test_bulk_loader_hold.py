"""Bulk loader, without GreyCat: the hold on the graph during the load. A second loader is refused, each launch has
its own mark, the loader says what became of its hold, the counts are read while the graph is held, the verification
reports a graph left held and an incoming link without a triple, and a stop signal reopens the graph."""
import io
import json
import os
import signal
import subprocess
import sys
import textwrap
import time
import urllib.error
from pathlib import Path

import pytest

import bulk_load
import verify
from test_bulk_load import FINISHED, MANIFEST, STATS, Doors, Refused, Target, proof_opener


def test_a_second_loader_is_refused_when_it_takes_the_hold_and_opens_nothing(tmp_path):
    """The graph is already held by another loader: GreyCat refuses the hold. The second loader stops there, before
    reading anything, and reopens nothing: the hold is not its own."""
    # (The hold is taken by `bulk_hold`, and GreyCat's refusal is the one for a loader that still sends heartbeats.
    # The second loader waits for the lease to run out, reads that the other one has signed in the meantime, and stops.)
    class Held(Doors):
        seen = [200, 3]

        def call(self, fn, args=(), timeout=0):
            if fn == "bulk_api::bulk_hold":
                self._note(fn, args)
                seen = self.seen.pop(0)
                body = json.dumps({"message": f"hold-taken {seen} 300: graph g is held by another loader (sorted set 7), seen {seen} s ago: two "
                                              "loaders must not run on one graph. Its hold may be taken over after 300 s of silence"})
                raise urllib.error.HTTPError("http://greycat.invalid", 400, "Bad Request", None, io.BytesIO(body.encode()))
            return super().call(fn, args, timeout)

    gc, waits, logs = Held(FINISHED), [], []
    with pytest.raises(bulk_load.Stop, match="another loader is alive on graph g"):
        bulk_load.load(gc, "g", proof_opener(tmp_path), [], lambda row: None, tmp_path, MANIFEST, log=logs.append, sleep=waits.append)
    assert gc.order == ["load_api::create_graph", "bulk_api::bulk_hold", "bulk_api::bulk_hold"]
    assert waits == [101] and "lease of 300 s" in logs[0]


def test_two_launches_do_not_carry_the_same_mark(tmp_path):
    marks = set()
    for _ in range(5):
        gc = Doors(FINISHED)
        bulk_load.load(gc, "g", proof_opener(tmp_path), [], lambda row: None, tmp_path, MANIFEST, log=lambda _: None)
        marks.add(gc.args["bulk_api::bulk_hold"][0][2])
    assert len(marks) == 5


def test_the_loader_says_what_became_of_its_hold():
    """The three answers: reopened; nothing to reopen (by hand); hold undone by someone else (loader)."""
    class Answers(Target):
        def __init__(self, answer):
            super().__init__(FINISHED)
            self.answer = answer

        def call(self, fn, args=(), timeout=0):
            super().call(fn, args, timeout)
            return self.answer
    for answer, stamp, said, back in ((True, 7, "reopened to writes", True), (True, None, "reopened to writes", True),
                                      (False, None, "nothing to reopen", False), (False, 7, "was no longer held by this loader", False)):
        logs = []
        gc = Answers(answer)
        assert bulk_load.reopen(gc, "g", logs.append, stamp, 3 if stamp else None) is back
        assert len(logs) == 1 and said in logs[0], logs
        assert ("reopened to writes" in logs[0]) is answer
        assert list(gc.args) == (["bulk_api::bulk_release"] if stamp else ["bulk_api::bulk_open"])


def test_file_names_keep_plain_graph_names_and_tell_two_addresses_apart():
    assert bulk_load.file_name("example") == "example" and bulk_load.file_name("thesaurus-2026_v1.2") == "thesaurus-2026_v1.2"
    a, b = bulk_load.file_name("<http://example.org/g>"), bulk_load.file_name("<http://example.org:g>")
    assert a != b and "/" not in a and "/" not in b and a.startswith("_http___example.org_g_")
    for name in ("..", ".", "../../etc", "a b", "é", "x" * 300, ""):
        safe = bulk_load.file_name(name)
        assert safe not in ("", ".", "..") and "/" not in safe and len(safe) <= 80


def test_the_counts_are_read_before_the_graph_reopens(tmp_path):
    """The counts compared with the manifest are read while the graph is held. No write let back in at the reopening
    can skew them."""
    gc = Doors(FINISHED)
    stats = bulk_load.load(gc, "g", proof_opener(tmp_path), [], lambda row: None, tmp_path, MANIFEST, log=lambda _: None)
    assert gc.order.index("load_api::stats") < gc.order.index("bulk_api::bulk_release")
    assert gc.order.count("load_api::stats") == 1 and stats["closed"] == 0


def test_a_graph_left_held_is_reported_by_the_verification():
    """A graph left held by a killed loader is reported by the verification."""
    stats = {**STATS, "triples": 4, "pending": 0, "tidied": 2, "links": 2}
    ok = (0, [], 0)
    assert verify.report("k", "g", 5, 4, stats, [1], [], ok)["held_by_loader"] == 0
    out = verify.report("k", "g", 5, 4, {**stats, "closed": 77}, [1], [], ok)
    assert out["held_by_loader"] == 77 and out["complete"] is True


SCRIPT = """
import sys, time
sys.path.insert(0, {tools!r})
import bulk_load

class Slow:
    def call(self, fn, args=(), timeout=0):
        with open({log!r}, "a") as f:
            f.write(fn + "\\n")
        if fn == "bulk_api::bulk_progress":
            time.sleep(120)
        return True

def run():
    bulk_load.load(Slow(), "g", None, [], lambda row: None, {work!r}, {manifest!r}, log=lambda _: None)

sys.exit(bulk_load.cli(run=run, out=lambda text: print(text, flush=True)))
"""


@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGHUP, signal.SIGINT])
def test_the_loader_reopens_the_graph_when_it_is_asked_to_stop(tmp_path, number):
    """On TERM (the platform stopping the automation app), Python exits without running `finally`: without care, the
    graph stays held. The loader catches the signal, reopens the graph, then exits. The test waits for facts (the
    hold is logged, the process has exited), never for a duration."""
    log = tmp_path / "calls.txt"
    script = tmp_path / "loader.py"
    script.write_text(textwrap.dedent(SCRIPT).format(tools=str(Path(bulk_load.__file__).parent), log=str(log), work=str(tmp_path), manifest=MANIFEST))
    process = subprocess.Popen([sys.executable, str(script)], stdout=subprocess.PIPE, text=True)
    try:
        deadline = time.time() + 60
        while "bulk_progress" not in (log.read_text() if log.exists() else "") and time.time() < deadline:
            time.sleep(0.05)
        assert "bulk_progress" in (log.read_text() if log.exists() else ""), "the loader did not call bulk_progress within 60 s"
        process.send_signal(number)
        out, _ = process.communicate(timeout=60)
    finally:
        if process.poll() is None:
            process.kill()
    calls = log.read_text().split()
    assert calls == ["load_api::create_graph", "bulk_api::bulk_hold", "bulk_api::bulk_progress", "bulk_api::bulk_release"]
    if number != signal.SIGINT:
        assert process.returncode == 1 and "STOPPED: stop requested" in out


def test_the_verification_looks_for_incoming_links_without_a_triple():
    """The derived sides: the proof of a finished graph does not compare the incoming side. For objects of its
    sample, the verification reads the links found from the object again, and looks each one up from its subject. An
    incoming link its subject does not hold is reported, and the graph is not "complete"."""
    held = {("<a>", "<p>", "<o>"), ("<b>", "<p>", "<o>")}
    from_object = [{"s": "<a>"}, {"s": "<b>"}, {"s": "<rest>"}]
    asked = []

    def match(graph, s, p, o, limit):
        asked.append((s, p, o, limit))
        if s is None:
            return {"rows": from_object[:limit] if (p, o) == ("<p>", "<o>") else []}
        return {"rows": [{"s": s}] if (s, p, o) in held else []}
    sample = [("<a>", "<p>", "<o>"), ("<a>", "<q>", '"value"'), ("<b>", "<p>", "<o>"), ("<a>", "<p>", "<empty>")]
    checked, lost = verify.orphans(sample, "g", match)
    assert (checked, lost) == (3, [("<rest>", "<p>", "<o>")])
    # an object is read again only once, a value never
    assert [a for a in asked if a[0] is None] == [(None, "<p>", "<o>", 20), (None, "<p>", "<empty>", 20)]
    assert verify.orphans(sample, "g", match, objects=1)[0] == 3 and verify.orphans(sample, "g", match, page=2) == (2, [])
    stats = {**STATS, "triples": 4, "pending": 0, "tidied": 2, "links": 2}
    ok = (0, [], 0)
    assert verify.report("k", "g", 5, 4, stats, [1], [], ok, orphan=(3, []))["complete"] is True
    said = verify.report("k", "g", 5, 4, stats, [1], [], ok, orphan=(3, lost))
    assert said["complete"] is False and said["orphan_incoming"] == 1 and said["orphan_incoming_examples"] == [("<rest>", "<p>", "<o>")]
    assert "incoming links without a triple not looked for" in verify.report("k", "g", 5, 4, stats, [1], [], ok)["unchecked"]


@pytest.mark.parametrize("error", [None, RuntimeError, KeyboardInterrupt, SystemExit, GeneratorExit])
def test_the_stop_signals_blocked_during_the_reopening_are_unblocked_whatever_the_way_out(error):
    """`reopen` blocks TERM, HUP and INT for the length of its call (test_bulk_loader_stop.py). Left through an error
    that is not an Exception (a loader "killed" in a test, Ctrl-C), it must unblock them all the same: otherwise they
    stay blocked in the process, and in every process it starts afterwards, and a test GreyCat server started after
    such a test no longer receives the stop order and outlives the suite. The signals are unblocked on every way
    out."""
    class Client:
        def call(self, fn, args=(), timeout=0):
            if error is not None:
                raise error("cut")
            return True
    before = signal.pthread_sigmask(signal.SIG_BLOCK, set())
    assert not before & {signal.SIGTERM, signal.SIGHUP, signal.SIGINT}
    try:
        if error is None or issubclass(error, Exception):
            bulk_load.reopen(Client(), "g", lambda _: None, 7, 3)
        else:
            with pytest.raises(error):
                bulk_load.reopen(Client(), "g", lambda _: None, 7, 3)
        assert signal.pthread_sigmask(signal.SIG_BLOCK, set()) == before
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, before)
