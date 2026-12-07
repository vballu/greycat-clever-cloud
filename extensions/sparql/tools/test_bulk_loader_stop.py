"""Bulk loader, without GreyCat: the loader runs for a graph named by an address, and a second stop signal during
the reopening does not leave the graph held."""
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

import bulk_load
from test_bulk_load import FINISHED, MANIFEST, Doors, run_main


# --- the graph name does not go as is into the name of the log --------------------------------------------------

@pytest.mark.parametrize("graph", ["g", "<http://example.org/g>"])
def test_the_loader_runs_for_a_graph_named_by_an_address(monkeypatch, tmp_path, graph):
    """A graph name that is not plain is sanitised, with a hash, for the slice file (`file_name`) and for the loader
    log. Named `bulk_load_<TARGET_GRAPH>.csv`, the log of a graph named by an address would sit in folders that do
    not exist, and the loader started from its command would stop before loading anything. The log is also uploaded
    to the Cellar under the last part of the name (`journal.name`): unsanitised, `<http://example.org/g>` and
    `<http://example.net/g>` would share `g>.csv`. The plain name "g" runs too."""
    gc = Doors(FINISHED)
    try:
        run_main(monkeypatch, tmp_path, gc, TARGET_GRAPH=graph)
    except OSError as e:
        pytest.fail(f"the loader stops on the name of its log: {type(e).__name__}: {e}")
    assert "bulk_api::bulk_release" in gc.order


# --- a second signal during the reopening does not leave the graph held -----------------------------------------

SCRIPT = """
import sys, time
sys.path.insert(0, {tools!r})
import bulk_load

def note(text):
    with open({log!r}, "a") as f:
        f.write(text + "\\n")

class Slow:
    def call(self, fn, args=(), timeout=0):
        note(fn)
        if fn == "bulk_api::bulk_progress":
            time.sleep(120)
        if fn == "bulk_api::bulk_release":
            # GreyCat takes two seconds to answer (a slice is running, the server is busy)
            time.sleep(2)
            note("graph reopened")
        return True

def run():
    bulk_load.load(Slow(), "g", None, [], lambda row: None, {work!r}, {manifest!r}, log=lambda text: note("said: " + text))

sys.exit(bulk_load.cli(run=run, out=lambda text: print(text, flush=True)))
"""


@pytest.mark.parametrize("second", [signal.SIGTERM, signal.SIGHUP, signal.SIGINT])
def test_a_second_stop_signal_does_not_leave_the_graph_held(tmp_path, second):
    """Promised: "the loader reopens the graph on TERM, HUP and INT". A second signal arriving during the reopening
    does not interrupt it: otherwise the graph would stay held, and every new launch would be refused until
    RELEASE_HOLD=1. Two signals in a row are common: Ctrl-C twice, or a TERM from the platform followed by a HUP from
    the closing session. The test waits for facts (the reopening call has gone out), never for a duration."""
    log = tmp_path / "calls.txt"
    script = tmp_path / "loader.py"
    script.write_text(textwrap.dedent(SCRIPT).format(tools=str(Path(bulk_load.__file__).parent), log=str(log), work=str(tmp_path), manifest=MANIFEST))
    process = subprocess.Popen([sys.executable, str(script)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def logged(word):
        deadline = time.time() + 60
        while word not in (log.read_text() if log.exists() else "") and time.time() < deadline:
            time.sleep(0.05)
        return word in log.read_text()
    try:
        assert logged("bulk_progress")
        process.send_signal(signal.SIGTERM)
        assert logged("bulk_api::bulk_release")
        process.send_signal(second)
        out, _ = process.communicate(timeout=60)
    finally:
        if process.poll() is None:
            process.kill()
    calls = log.read_text().splitlines()
    print(calls, "; output:", out.strip()[-200:])
    assert "graph reopened" in calls, "the second signal cut the reopening short: the graph stays held and refuses writes"
