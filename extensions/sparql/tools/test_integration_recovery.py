"""Recovery of a load, end to end, against a real local GreyCat. A loader killed outright is taken over by the next
launch once its lease has run out, two live loaders remain impossible, GreyCat restarted in the middle of the proof
is waited for, a load longer than its session opens another one, and verification reports as incomplete a graph
whose index was emptied.

The test server of this module does not use `../server/gcdata`: it runs in a copy of the server folder made of
symbolic links (bin, lib, src, project.gcl) and a copy of the scripts, in the test's temporary folder. It can thus be
stopped and started again on the same store (a GreyCat that restarts in the middle of a load), and carry other
settings (the validity of a session). Free port picked by the system, never 8080.
No test depends on a duration: they wait for facts, with wide bounds. Leases are short (2 s): a slow machine only
makes the wait longer, it never changes the answer."""
import contextlib
import io
import json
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
import common
import test_integration_loading as loading
import bulk_sort
import verify

SERVER = loading.SERVER
PASSWORD = "local-test-password-longer-than-32-characters"


class Own:
    """A test GreyCat in its own folder, which can be started again on the same store and on the same port."""

    def __init__(self, root, extra=None):
        self.root, self.extra, self.process, self.port = Path(root), dict(extra or {}), None, None
        home = self.root / "server"
        if not home.exists():
            home.mkdir(parents=True)
            for name in ("bin", "lib", "src", "project.gcl"):
                (home / name).symlink_to(SERVER / name)
            shutil.copytree(SERVER / "scripts", home / "scripts", ignore=shutil.ignore_patterns("test_*", "__pycache__"))
        self.home = home

    def start(self):
        # Started again, it comes back on the same port: the loader waiting for it keeps its address. The port is
        # checked against this GreyCat before any call (see `loading.owned_port`). Released between two launches,
        # it may have been taken by another process: the restart then fails plainly, instead of talking to someone
        # else's server.
        def launched(port):
            env = {**loading.server_environment(), "GC_STORE_DIR": str(self.root / "storage"), "GC_CACHE": "1GB", "GC_STORE_SIZE": "2GB",
                   "GC_AUTOMATE_PASSWORD": PASSWORD, "GC_START_TIMEOUT_SECONDS": "60", "GC_PORT": str(port),
                   "GC_LOCK_EXPIRY_SECONDS": "6", "GC_LOCK_HEARTBEAT_SECONDS": "1", **loading.TEST_SERVER_WORKERS, **self.extra}
            self.process = loading.launch(["bash", str(self.home / "scripts" / "run.sh")], env, self.home, self.root / "server.log",
                                          f"separate server, folder {self.root}")
            loading.STARTED.append((self.process.pid, str(self.root)))
            return self.process

        _, self.port = loading.launch_owned(launched, lambda _: self.stop(), port=self.port)
        return self.client()

    def client(self, wait=90):
        deadline = time.time() + wait
        while True:
            try:
                return loading.Fast(f"http://127.0.0.1:{self.port}", password=PASSWORD)
            except OSError:
                if time.time() > deadline or self.process.poll() is not None:
                    raise
                time.sleep(0.3)

    def stop(self, grace=60):
        """Orderly stop, as the platform does it: TERM to the group, then a wait for the whole group to end. Returns
        the time it took."""
        process, self.process = self.process, None
        if process is None:
            return 0.0
        loading.LIVE.pop(process.pid, None)
        asked, killed = time.time(), False
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGTERM)
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(timeout=grace)
        deadline = time.time() + 15
        while loading.group_lives(process.pid) and time.time() < deadline:
            time.sleep(0.2)
        if loading.group_lives(process.pid):
            killed = True
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(process.pid, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=30)
            deadline = time.time() + 30
            while loading.group_lives(process.pid) and time.time() < deadline:
                time.sleep(0.2)
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(timeout=30)
        loading.STOPS.append((process.pid, round(time.time() - asked, 1), killed))
        assert not loading.group_lives(process.pid), f"the test server of group {process.pid} is still alive"
        return time.time() - asked


def unblocked():
    blocked = signal.pthread_sigmask(signal.SIG_BLOCK, set()) & {signal.SIGTERM, signal.SIGHUP, signal.SIGINT}
    assert not blocked, f"stop signals blocked in the test process: {sorted(blocked)}"


NOT_INSTALLED = ("GreyCat is not installed in ../server/bin: a test that does not run is a failure, not a skip. In "
                 "../server: ./scripts/install_greycat.sh (on a Mac: GREYCAT_ARCH=arm64-apple "
                 "./scripts/install_greycat.sh)")


@pytest.fixture(scope="module")
def own(tmp_path_factory):
    if not (SERVER / "bin" / "greycat").exists():
        pytest.fail(NOT_INSTALLED)
    unblocked()
    server = Own(tmp_path_factory.mktemp("recovery"))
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


class Killed(BaseException):
    """The loader is killed outright (KILL, the machine ends): nothing runs afterwards, not even the reopening."""


def loaded_then_unbound(gc, graph, sorted_files, tmp_path):
    """A graph loaded in full, word index included, bound to another sorted set (4242). The next launch with the
    manifest of `sorted_files` asks for the whole proof."""
    gc.call("load_api::drop_graph", [graph])
    loading.load(gc, graph, sorted_files, tmp_path, words=True, stamp=4242, size=2)
    progress = gc.call("bulk_api::bulk_progress", [graph])
    assert progress["finished"] and progress["words_finished"] and progress["sort"] == 4242
    return progress


def changed(manifest):
    """The manifest of the same set with a words.gz split differently: same data, hence the same set number,
    but a word index announced as "made differently". This is the real case of RELOAD_WORDS: the index is emptied,
    then loaded again. (Without it, the loader finds the index "already made this way" and empties nothing.)"""
    return {**manifest, "word_split": int(manifest.get("word_split", 0)) + 1}


def run_loader(gc, graph, sorted_files, tmp_path, rows=None, kill_at=None, hook=None, **more):
    """Runs the loader as the automation application does with RELOAD_WORDS=1. When `kill_at(log row)` is true, the loader is
    killed outright just after that slice (no reopening, heartbeats stop). Returns (counters or None, log rows,
    messages)."""
    out, manifest = sorted_files[0], changed(sorted_files[1])
    rows, written, said = ([] if rows is None else rows), [], []
    dead = []

    def record(row):
        written.append(dict(row))
        rows.append({key: str(value) for key, value in row.items()})
        if hook is not None:
            hook(row)
        if kill_at is not None and kill_at(row):
            dead.append(True)
            raise Killed

    real = bulk_load.reopen

    def reopen(*args, **kwargs):
        if dead:
            return False  # a process killed outright reopens nothing
        return real(*args, **kwargs)

    bulk_load.reopen = reopen
    try:
        stats = bulk_load.load(gc, graph, loading.opener(out), rows, record, tmp_path, manifest, size=2, log=said.append,
                               redo_words=True, **more)
    except Killed:
        stats = None
    finally:
        bulk_load.reopen = real
    return stats, written, said


def proof_lines(written):
    return [(row["pass"], row["slice"]) for row in written if row["pass"].endswith("_proof")]


def compared(written):
    """Lines compared by the proof, per pass, according to the log rows of one run."""
    found = {}
    for row in written:
        if row["pass"].endswith("_proof"):
            found[row["pass"]] = found.get(row["pass"], 0) + int(row["lines"])
    return found


def redone(first, second, manifest):
    """Proof lines compared before the cut and compared again by the next run."""
    whole = {"terms_proof": manifest["addresses"], "values_proof": manifest["values"], "links_proof": manifest["links"]}
    before, after = compared(first), compared(second)
    return {name: before.get(name, 0) + after.get(name, 0) - whole[name] for name in whole
            if before.get(name, 0) + after.get(name, 0) > whole[name]}


def said_of(result):
    """What an upload of lines answered: a refused line is counted as an error, without an error status."""
    return "accepted" if result["added"] else "refused: " + " ".join(result["samples"])[:80]


def write(gc, graph, line='<e:Nantes> <e:label> "Nantes neuve"@fr .'):
    """Attempts a single write. Returns what GreyCat said about it."""
    try:
        return said_of(gc.call("load_api::ingest", [graph, [line]]))
    except urllib.error.HTTPError as e:
        return "refused: " + bulk_load.refusal(e)[:80]


def words_right(gc, graph):
    """The word index answers: "Nantes" is found by its word, in its language."""
    return verify.holds_words(gc, graph, "<e:Nantes>", ["nantes"], "fr")


def tracking(written):
    return [row["note"] for row in written if row["pass"] == bulk_load.TRACKING]


# --- a loader killed outright, then the automation application launched again with the same settings ------------

def test_a_loader_killed_outright_then_launched_again_takes_over_its_hold_and_carries_on_with_the_proof(own, sorted_files, tmp_path):
    """A reload (`RELOAD_WORDS=1`) is killed outright in the middle of its proof. The platform launches the automation
    application again with the same settings. Between the death and the next launch, the graph stays closed (the write
    is refused). The next launch waits for the dead loader's lease to end, takes over its hold, carries on with the
    proof at the next slice without redoing anything, loads the index again and reopens. No human action: the way out
    by hand (`RELEASE_HOLD=1`) would open the graph, where a single write cancels the whole proof."""
    gc, graph = own.client(), "rp_killed_outright"
    loaded_then_unbound(gc, graph, sorted_files, tmp_path)
    rows = []
    _, first, _ = run_loader(gc, graph, sorted_files, tmp_path, rows, lease=2,
                             kill_at=lambda row: row["pass"] == "terms_proof" and row["slice"] == 2)
    assert proof_lines(first)[-1] == ("terms_proof", 2)
    assert gc.call("load_api::stats", [graph])["closed"] != 0
    between = write(gc, graph)
    assert between.startswith("refused") and "held by a bulk load" in between, between
    stats, second, said = run_loader(gc, graph, sorted_files, tmp_path, rows, lease=2)
    again = redone(first, second, sorted_files[1])
    print(f"Loader killed outright: write between the death and the next launch {between}; lines compared before "
          f"{compared(first)}, by the next launch {compared(second)}, twice {again}; tracking: {tracking(second)}")
    assert stats is not None and stats["closed"] == 0 and stats["words_indexed"] is True and words_right(gc, graph) is True
    assert again == {}, f"proof lines already compared, done again by the next launch: {again}"
    assert any("held by another launch" in line and "waiting" in line for line in said), said
    # the log says that the proof resumes, and its slices follow on
    assert tracking(second)[0] == "terms_proof: resumed at slice 3, 6 lines already done in GreyCat"
    assert proof_lines(second)[0] == ("terms_proof", 3)
    assert write(gc, graph) == "accepted" and loading.triples_of(gc, graph) != loading.EXPECTED


def test_a_second_loader_is_refused_as_long_as_the_first_one_lives(own, sorted_files, tmp_path):
    """Two live loaders on the same graph remain impossible. The first holds the graph with a one-hour lease. A
    second is launched in the middle of its proof, with the same settings: GreyCat refuses it, it waits for the end of
    the lease (the test records the wait instead of sleeping), is refused again since the first has sent a heartbeat
    or is still within its lease, and stops. It has read nothing, written nothing, reopened nothing: the first
    finishes its proof without redoing a single line, with the graph closed to the end."""
    gc, graph = own.client(), "rp_two_alive"
    loaded_then_unbound(gc, graph, sorted_files, tmp_path)
    seen = {}

    def hook(row):
        if row["pass"] == "values_proof" and row["slice"] == 0 and not seen:
            other, waits = own.client(), []
            try:
                run_loader(other, graph, sorted_files, tmp_path, [], lease=3600, sleep=waits.append)
                seen["second"] = "accepted"
            except bulk_load.Stop as e:
                seen["second"] = str(e)
            seen["waits"] = waits
            seen["closed"] = gc.call("load_api::stats", [graph])["closed"]
            seen["progress"] = gc.call("bulk_api::bulk_progress", [graph])

    stats, written, _ = run_loader(gc, graph, sorted_files, tmp_path, [], hook=hook, lease=3600)
    print(f"Two alive: the second says \"{seen['second'][:110]}\" after a recorded wait of {seen['waits']} s")
    assert "another loader is alive on graph" in seen["second"], seen
    assert len(seen["waits"]) == 1 and 3590 <= seen["waits"][0] <= 3601
    assert seen["closed"] == bulk_load.stamp_of(sorted_files[1]) and seen["progress"]["adopting"] == bulk_load.stamp_of(sorted_files[1])
    whole = {"terms_proof": sorted_files[1]["addresses"], "values_proof": sorted_files[1]["values"], "links_proof": sorted_files[1]["links"]}
    assert compared(written) == whole and tracking(written) == []
    assert stats is not None and stats["closed"] == 0 and stats["words_indexed"] is True and words_right(gc, graph) is True


def test_a_loader_that_stayed_silent_longer_than_its_lease_learns_it_and_opens_nothing(own, sorted_files, tmp_path):
    """A loader frozen for longer than its lease, then another launch. The second takes over the hold without the
    graph opening. The first, when it wakes up, reads that the hold is no longer its own: its heartbeat answers
    false, its reopening reopens nothing, and its next slice is not sent."""
    gc, graph = own.client(), "rp_silent"
    loaded_then_unbound(gc, graph, sorted_files, tmp_path)
    stamp, logs = bulk_load.stamp_of(sorted_files[1]), []
    first = bulk_load.Hold(gc, graph, stamp, 11, lease=1, log=logs.append)
    assert first.take() is True
    # it sends no heartbeat: frozen. (`take` starts the heartbeats. The freeze is simulated by stopping its thread
    # before its first heartbeat.)
    first.stop()
    second = bulk_load.Hold(own.client(), graph, stamp, 12, lease=60, log=logs.append)
    assert second.take() is True and any("waiting" in line for line in logs)
    assert gc.call("bulk_api::bulk_beat", [graph, stamp, 11]) is False and gc.call("bulk_api::bulk_beat", [graph, stamp, 12]) is True
    assert write(gc, graph).startswith("refused")
    first.lost.set()  # what its heartbeat thread records on the answer "false"
    with pytest.raises(bulk_load.Stop, match="no longer holds graph"):
        bulk_load.sender(gc, graph, "terms_proof", "bulk_api::bulk_adopt_terms", tmp_path, before=first.check)(0, iter([b"<e:x>"]), 0)
    assert bulk_load.reopen(gc, graph, logs.append, stamp, 11) is False and gc.call("load_api::stats", [graph])["closed"] == stamp
    # the first does not take over the hold of a live loader
    with pytest.raises(bulk_load.Stop, match="another loader is alive"):
        bulk_load.Hold(gc, graph, stamp, 11, lease=60, log=logs.append, sleep=lambda _: None).take()
    assert bulk_load.reopen(gc, graph, logs.append, stamp, 12) is True and gc.call("load_api::stats", [graph])["closed"] == 0
    second.stop()


def test_a_heartbeat_sent_while_a_slice_runs_does_not_conflict_with_it(own, tmp_path_factory, tmp_path):
    """The heartbeat writes a field of the graph while a slice runs. Two transactions that write the same field
    refuse each other ("fusion"): the heartbeat must touch nothing that a slice writes, otherwise every slice of
    several minutes would be refused at its end. The test sends heartbeats during a proof slice, and starts again as
    long as none of them has fallen between two reads of the task as "running"."""
    count = 60000
    source = "".join(f'<e:s{i:06d}> <e:p> "value {i}" .\n' for i in range(count)).encode()
    out, work = tmp_path_factory.mktemp("sorted_heartbeats"), tmp_path_factory.mktemp("work_heartbeats")
    manifest = bulk_sort.sort_all(bulk_sort.triples(io.BytesIO(source)), out, work, log=lambda _: None)
    gc, graph = own.client(), "rp_heartbeats"
    gc.call("load_api::drop_graph", [graph])
    loading.load(gc, graph, (out, manifest), tmp_path, stamp=4242, size=100000)
    stamp = bulk_load.stamp_of(manifest)
    assert gc.call("bulk_api::bulk_hold", [graph, stamp, 5, 60, False]) is True
    try:
        with open(out / "terms.gz", "rb") as packed:
            import gzip
            terms = gzip.decompress(packed.read())
        path = gc.put_file("import/rp_heartbeats_terms", terms)
        inside, outcomes = 0, []
        for _ in range(40):
            sent, signed = common.signed("bulk_api::bulk_adopt_terms", common.Signed([graph, path, 0, stamp], 5))
            task = common.post(f"{gc.url}/{sent}", json.dumps(signed).encode(), gc.token, 300, {"task": "large"})
            status = "waiting"
            while status not in ("ended", "error", "cancelled"):
                before = gc.call("load_api::task_states", [[task["task_id"]]])[0]["status"]
                assert gc.call("bulk_api::bulk_beat", [graph, stamp, 5]) is True
                status = gc.call("load_api::task_states", [[task["task_id"]]])[0]["status"]
                if before == "running" and status == "running":
                    inside += 1
            result = gc.get(f"files/{gc.user}/tasks/{task['task_id']}/result.gcb?json")
            outcomes.append((status, result))
            assert status == "ended" and result["lines"] == manifest["addresses"], f"slice refused under the heartbeats: {result}"
            if inside >= 3:
                break
        print(f"heartbeats during a slice of {manifest['addresses']} addresses: {inside} fell while it ran, "
              f"{len(outcomes)} slices, all finished")
        if inside == 0:
            pytest.skip("timing: no heartbeat fell during a running slice: the slice is too short on this machine")
        assert gc.call("bulk_api::bulk_progress", [graph])["adopting"] == stamp
    finally:
        gc.call("bulk_api::bulk_release", [graph, stamp, 5])
        gc.call("load_api::drop_graph", [graph])


def test_release_hold_then_a_new_launch_resumes_the_proof_and_the_log_says_when_it_starts_again(own, sorted_files, tmp_path):
    """The way out by hand: `RELEASE_HOLD=1`, then a new launch. With no write in between, the proof resumes.
    With a write, even one undone, GreyCat cancels the proof (that is the integrity guarantee): it starts again, and
    the log records it, with the reason. In both cases the index ends up right."""
    for name, writes in (("without", False), ("with", True)):
        gc, graph = own.client(), "rp_window_" + name
        loaded_then_unbound(gc, graph, sorted_files, tmp_path)
        rows = []
        _, first, _ = run_loader(gc, graph, sorted_files, tmp_path, rows, lease=2,
                                 kill_at=lambda row: row["pass"] == "values_proof" and row["slice"] == 0)
        assert bulk_load.reopen(gc, graph, lambda _: None) is True  # RELEASE_HOLD=1
        if writes:
            line = '<e:Nantes> <e:label> "de passage"@fr .'
            assert gc.call("load_api::ingest", [graph, [line]])["added"] == 1
            assert gc.call("load_api::remove_triples", [graph, [line]])["removed"] == 1
        stats, second, said = run_loader(gc, graph, sorted_files, tmp_path, rows, lease=2)
        again = redone(first, second, sorted_files[1])
        print(f"Pre-lease hold, RELEASE_HOLD=1 {name} a write: compared twice {again}; tracking: {tracking(second)}")
        assert stats is not None and stats["closed"] == 0 and stats["words_indexed"] is True and words_right(gc, graph) is True
        if writes:
            assert again != {} and tracking(second)[0].startswith("terms_proof: proof started again, GreyCat holds no proof under way")
            assert proof_lines(second)[0] == ("terms_proof", 0)
        else:
            assert again == {} and "resumed at slice" in tracking(second)[0]


# --- GreyCat restarts in the middle of the proof ---------------------------------------------------------------

def test_greycat_restarted_in_the_middle_of_a_proof_is_waited_for_and_the_proof_carries_on(tmp_path_factory, sorted_files, tmp_path):
    """The platform restarts GreyCat during a reload. The loader waits for it to come back, takes over its hold,
    carries on with the proof kept in the store without redoing a single line, and reopens at the end: the graph is
    not left closed with no loader.
    This test has its own server: stopped by the platform's stop order (TERM), then started again on the same store
    and the same port, while the loader waits for it."""
    if not (SERVER / "bin" / "greycat").exists():
        pytest.fail(NOT_INSTALLED)
    unblocked()
    server = Own(tmp_path_factory.mktemp("recovery_restart"))
    graph = "rp_restart"
    back = threading.Thread(target=server.start)
    try:
        gc = server.start()
        loaded_then_unbound(gc, graph, sorted_files, tmp_path)
        stopped = []

        def hook(row):
            if row["pass"] == "values_proof" and row["slice"] == 0 and not stopped:
                stopped.append(server.stop())
                back.start()  # the platform starts GreyCat again; the loader carries on and no longer finds it

        stats, written, said = run_loader(gc, graph, sorted_files, tmp_path, [], hook=hook, back=300)
        back.join(120)
        whole = {"terms_proof": sorted_files[1]["addresses"], "values_proof": sorted_files[1]["values"], "links_proof": sorted_files[1]["links"]}
        print(f"GreyCat restarted: orderly stop of GreyCat in {stopped[0]:.1f} s; messages: {[line[:90] for line in said if 'GreyCat' in line]}; "
              f"lines compared {compared(written)}; tracking: {tracking(written)}; sessions opened: {gc.sessions}")
        assert stopped and any("waiting for it to come back" in line for line in said) and any("GreyCat is back" in line for line in said)
        assert stats is not None and stats["closed"] == 0 and stats["words_indexed"] is True and words_right(gc, graph) is True
        assert compared(written) == whole, "the proof kept in the store was not resumed after the restart"
        assert any("values_proof: resumed at slice 1" in note for note in tracking(written)), tracking(written)
        assert loading.triples_of(gc, graph) == loading.EXPECTED
    finally:
        if back.is_alive() or back.ident is not None:
            back.join(120)
        server.stop()


# --- a test server frozen for longer than the life of its lock ----------------------------------------------------

def test_a_test_server_frozen_longer_than_the_life_of_its_lock_stops_itself_and_its_log_says_why(tmp_path_factory):
    """A machine that sleeps (lid closed) freezes every process, then starts them again. The lock holder then reads
    that it has not signed for longer than the life of the lock marker (6 s for the servers of this module, 90 s for
    the others) and stops GreyCat: that is what the lock must do with a frozen instance, since another one may have
    taken the store. Without a clear log line, every following test would fail on "Connection refused".
    The test freezes the server's whole group for longer than that life, then releases it: the server stops, its log
    says why, and the suite's check names it instead of "Connection refused"."""
    if not (SERVER / "bin" / "greycat").exists():
        pytest.fail(NOT_INSTALLED)
    import conftest
    unblocked()
    server = Own(tmp_path_factory.mktemp("recovery_freeze"))
    try:
        gc = server.start()
        assert gc.call("load_api::stats", ["absent"]) is None
        process = server.process
        os.killpg(process.pid, signal.SIGSTOP)
        time.sleep(9)  # longer than GC_LOCK_EXPIRY_SECONDS (6 s): a longer wait changes nothing
        os.killpg(process.pid, signal.SIGCONT)
        code = process.wait(timeout=120)
        tail = loading.log_tail(server.root / "server.log")
        print(f"server frozen for 9 s, lock life 6 s: launcher exited with code {code}; end of the log: {tail[-300:]}")
        # the keeper's text (lock.sh): its heartbeat's gap rule, or its own count once it has given up
        assert "no heartbeat for more than 6 s" in tail or "the lease may pass to another instance" in tail, tail
        with pytest.raises(OSError):
            gc.call("load_api::stats", ["absent"], 10)
        said = conftest.dead_servers("this test")
        assert f"group {process.pid}" in said and "died without a test stopping it" in said and "no heartbeat" in said
        conftest.DIED.pop(process.pid, None)
    finally:
        server.stop()


# --- a load longer than the validity of its session ----------------------------------------------------------------

def test_a_load_longer_than_the_validity_of_its_session_opens_a_new_session_and_finishes(tmp_path_factory, sorted_files, tmp_path):
    """A session is valid for one day by default (`GREYCAT_VALIDITY=1day`, not set by `run.sh`). Once that time has
    passed, GreyCat refuses every call of the loader (401), the reopening too, unless the loader opens a new session.
    The test sets the validity to a few seconds on a server of its own, and waits for the fact (the loader's first
    session refused), not for a duration. The loader opens a new session, finishes, and reopens the graph."""
    if not (SERVER / "bin" / "greycat").exists():
        pytest.fail(NOT_INSTALLED)
    unblocked()
    server = Own(tmp_path_factory.mktemp("recovery_session"), {"GREYCAT_VALIDITY": "8s"})
    graph = "rp_session"
    try:
        loader = server.start()
        loader.call("load_api::drop_graph", [graph])
        first, waited = loader.token, []

        def hook(row):
            # after the first slice, the loader "lasts": until its first session is no longer accepted
            if waited:
                return
            deadline = time.time() + 120
            while time.time() < deadline:
                try:
                    common.post(f"{loader.url}/load_api::stats", json.dumps([graph]).encode(), first, 60)
                except urllib.error.HTTPError as e:
                    waited.append(e.code)
                    return
                time.sleep(0.5)
            waited.append(None)

        said, rows = [], []
        stats = bulk_load.load(loader, graph, loading.opener(sorted_files[0]), rows, lambda row: (rows.append(row), hook(row)), tmp_path,
                               sorted_files[1], words=True, size=2, log=said.append)
        if waited == [None]:
            # not a matter of timing: a GreyCat that ignores GREYCAT_VALIDITY fails the test, never skips it
            pytest.fail("the loader's session did not expire within 120 s: this GreyCat does not follow GREYCAT_VALIDITY", pytrace=False)
        closed = server.client().call("load_api::stats", [graph])["closed"]
        print(f"Session expired: first session refused (status {waited}), {loader.sessions} sessions opened by the loader; graph closed by {closed}")
        assert waited == [401] and loader.sessions >= 2 and loader.token != first
        assert closed == 0 and stats["closed"] == 0 and bulk_load.check(stats, sorted_files[1], True) == []
        assert not any("WARNING" in line for line in said), said
    finally:
        server.stop()


# --- a task result left unread, a task launched twice -------------------------------------------------------------

class Unread(loading.Fast):
    """The client cut off just after launching a task: the task runs and succeeds, its result is not read. The task
    goes as the loader sends it, signed with the mark of its launch (`common.signed`)."""
    target, cut = None, False

    def call_task(self, fn, args=(), task_class="large", **more):
        if fn == self.target and not self.cut:
            self.cut = True
            sent, signed = common.signed(fn, args)
            common.post(f"{self.url}/{sent}", json.dumps(signed).encode(), self.token, 300, {"task": task_class})
            raise bulk_load.StopRequested("stop requested (signal SIGTERM)")
        return super().call_task(fn, args, task_class, **more)


@pytest.mark.parametrize("fn", ["bulk_api::bulk_adopt_terms", "bulk_api::bulk_adopt_links", "bulk_api::bulk_adopt",
                                "bulk_api::bulk_reset_words", "bulk_api::bulk_words", "bulk_api::bulk_words_finish"])
def test_a_task_whose_result_is_not_read_does_not_break_the_next_load(own, sorted_files, tmp_path, fn):
    """Each call of the list runs as a background task, the emptying of the word index included. The loader receives the stop order just
    after launching a task: it reopens the graph and exits, and the task carries on alone in GreyCat. The immediate
    next launch, which may overlap that task, ends on a correct index: at worst it is refused once ("fusion", a slice
    that is not the next one) and the launch after that succeeds. Nothing is written twice."""
    client = Unread(f"http://127.0.0.1:{own.port}", password=PASSWORD)
    graph = "rp_unread_" + fn.rsplit("_", 1)[-1] + str(len(fn))
    loaded_then_unbound(client, graph, sorted_files, tmp_path)
    client.target = fn
    rows, outcomes = [], []
    with pytest.raises(bulk_load.StopRequested):
        run_loader(client, graph, sorted_files, tmp_path, rows)
    assert client.cut and client.call("load_api::stats", [graph])["closed"] == 0
    stats = None
    for _ in range(4):
        try:
            stats, _, _ = run_loader(client, graph, sorted_files, tmp_path, rows)
            outcomes.append("finished")
            break
        except (bulk_load.Stop, common.TaskError) as e:
            outcomes.append(str(e)[:90])
    print(f"{fn}: next launches {outcomes}")
    assert stats is not None and stats["closed"] == 0 and stats["words_indexed"] is True
    progress = client.call("bulk_api::bulk_progress", [graph])
    assert bulk_load.check(stats, sorted_files[1], True) == [] and bulk_load.check_passes(progress, changed(sorted_files[1]), True) == []
    assert progress["words_made"] == changed(sorted_files[1])["word_split"]
    assert words_right(client, graph) is True and loading.triples_of(client, graph) == loading.EXPECTED


def test_the_long_calls_launched_twice_change_nothing(own, sorted_files, tmp_path):
    """`bulk_adopt`, `bulk_finish` and `bulk_words_finish` launched a second time as tasks on a finished
    graph, under the hold of a launch: they answer true and change nothing."""
    gc, graph = own.client(), "rp_twice"
    gc.call("load_api::drop_graph", [graph])
    loading.load(gc, graph, sorted_files, tmp_path, words=True, size=2)
    stamp = bulk_load.stamp_of(sorted_files[1])
    client = loading.holding(gc, graph, stamp)
    before = gc.call("bulk_api::bulk_progress", [graph]), gc.call("load_api::stats", [graph])
    m = sorted_files[1]
    assert client.call_task("bulk_api::bulk_adopt", [graph, m["addresses"], m["values"], m["links"], 0, stamp]) is True
    assert client.call_task("bulk_api::bulk_finish", [graph, stamp]) is True
    assert client.call_task("bulk_api::bulk_words_finish", [graph, stamp]) is True
    assert (gc.call("bulk_api::bulk_progress", [graph]), gc.call("load_api::stats", [graph])) == before
    assert gc.call("bulk_api::bulk_release", [graph, stamp, 1]) is True


def test_emptying_an_index_runs_as_a_background_task_on_a_real_greycat(own, sorted_files, tmp_path):
    """Both emptyings, run as background tasks, return what a direct call returns, and a full reload of both indexes
    succeeds along this path."""
    gc, graph = own.client(), "rp_emptyings"
    gc.call("load_api::drop_graph", [graph])
    loading.load(gc, graph, sorted_files, tmp_path, words=True, size=2)
    later = {**sorted_files[1], "word_split": int(sorted_files[1].get("word_split", 0)) + 1,
             "value_key": sorted_files[1]["value_key"] + 1}
    stats, written = loading.load(gc, graph, (sorted_files[0], later), tmp_path, size=2, redo_keys=True, redo_words=True)
    progress = gc.call("bulk_api::bulk_progress", [graph])
    assert {row["pass"] for row in written} == {"keys", "words"} and stats["values_indexed"] and stats["words_indexed"]
    assert progress["value_keys_made"] == later["value_key"] and progress["words_made"] == later["word_split"]
    assert bulk_load.check(stats, later, True) == [] and words_right(gc, graph) is True


# --- through the real tool: verifying a graph whose index was emptied -------------------------------------------

class Cellar:
    """The test's Cellar: the source, and the uploaded report."""

    def __init__(self, source):
        self.source, self.put = source, {}

    def download_file(self, bucket, key, target):
        Path(target).write_bytes(self.source)

    def put_object(self, Bucket, Key, Body):
        self.put[Key] = json.loads(Body)


def run_verification(gc, graph, monkeypatch, capsys, **env):
    cellar = Cellar(loading.NT)
    monkeypatch.setattr(common, "s3_client", lambda: cellar)
    monkeypatch.setattr(common, "target", lambda: gc)
    for name in ("SOURCE_PREFIX", "RESULTS_SUBFOLDER", "SORTED_SET_PREFIX", "NO_WORD_INDEX"):
        monkeypatch.delenv(name, raising=False)
    for name, value in {"TARGET_GRAPH": graph, "SOURCE_KEY": "source.nt", "TARGET_NAME": "test", **env}.items():
        monkeypatch.setenv(name, value)
    code = verify.main()
    said = capsys.readouterr().out
    return code, next(iter(cellar.put.values())), said


@pytest.mark.parametrize("index", ["values", "words"])
def test_the_real_verification_reports_a_graph_whose_index_was_emptied_as_incomplete(own, sorted_files, tmp_path, monkeypatch, capsys, index):
    """Through the whole tool. A reload of an index killed outright just after the emptying, then the verification.
    Real state of the graph: value index emptied (every write refused), or word index emptied (every word search
    answers "nothing"). The tool writes its report, names the index, and exits with a failure: neither code 0 with
    "complete: true", nor a traceback without a report."""
    gc, graph = own.client(), "rp_verify_" + index
    gc.call("load_api::drop_graph", [graph])
    loading.load(gc, graph, sorted_files, tmp_path, words=True, size=2)
    code, out, _ = run_verification(gc, graph, monkeypatch, capsys)
    assert code == 0 and out["complete"] is True and out["incomplete_indexes"] == [], "the whole graph must be reported complete"
    stamp = bulk_load.stamp_of(sorted_files[1])
    client = loading.holding(gc, graph, stamp)
    client.call("bulk_api::bulk_reset_value_keys" if index == "values" else "bulk_api::bulk_reset_words", [graph, stamp])
    assert gc.call("bulk_api::bulk_release", [graph, stamp, 1]) is True
    code, out, said = run_verification(gc, graph, monkeypatch, capsys)
    print(f"Verification ({index}): verify exits with {code}, complete {out['complete']}, incomplete indexes {out['incomplete_indexes']}, "
          f"refused probes {out['refused_probes']}")
    assert code != 0 and out["complete"] is False
    assert out["incomplete_indexes"] == ["value index" if index == "values" else "word index"]
    assert "is not complete" in said and out["incomplete_indexes"][0] in said
    if index == "words":
        # a graph without a word index, on purpose: the operator declares it, and the rest is checked
        code, out, _ = run_verification(gc, graph, monkeypatch, capsys, NO_WORD_INDEX="1")
        assert code == 0 and out["complete"] is True and "word index not probed" in out["unchecked"]


# --- duplicates and removals on a heavy subject while the indexes are loaded again --------------------------------

LONG = "x" * 400  # longer than the threshold of values kept apart (256): the same beginning for all of them


def heavy_source():
    lines = [f'<e:hub> <e:v> "value {i} {LONG if i % 3 == 0 else ""}"@fr .' for i in range(90)]
    lines += [f'<e:hub> <e:link> <e:o{i}> .' for i in range(80)]
    lines += ['<e:other> <e:v> "value 3"@fr .']
    return ("\n".join(lines) + "\n").encode()


def test_duplicates_and_removals_on_a_heavy_subject_hold_while_the_indexes_are_loaded_again(own, tmp_path_factory, tmp_path):
    """A subject with 90 values, 30 of which are longer than 400 characters with the same beginning, and
    80 links: above the threshold (64) where adding and removing rely on the value index.
    At every step, a duplicate must never be accepted, nor a removal wrongly refused:
    - first load under way (values and links written, indexes not yet): every write is refused;
    - value index emptied (RELOAD_VALUE_KEYS under way): every write is refused;
    - word index emptied (RELOAD_WORDS under way), graph reopened: duplicate refused, removal accepted, re-add accepted;
    - at the end: the same answers, correct counters, long values found by their value."""
    out, work = tmp_path_factory.mktemp("sorted_heavy"), tmp_path_factory.mktemp("work_heavy")
    manifest = bulk_sort.sort_all(bulk_sort.triples(io.BytesIO(heavy_source())), out, work, log=lambda _: None)
    bulk_sort.words_into(manifest, out / "values.gz", out / "words.gz", work)
    files = (out, manifest)
    gc, graph = own.client(), "rp_heavy"
    gc.call("load_api::drop_graph", [graph])
    held = f'<e:hub> <e:v> "value 3 {LONG}"@fr .'
    short = '<e:hub> <e:v> "value 4 "@fr .'
    link = '<e:hub> <e:link> <e:o7> .'

    def change(lines, remove=False):
        try:
            r = gc.call("load_api::remove_triples" if remove else "load_api::ingest", [graph, lines])
        except urllib.error.HTTPError:
            return "refused"
        return (r["removed"] if remove else r["added"], r["errors"])

    # 1. first load cut after the incoming links: the graph holds everything, its indexes are not declared
    with pytest.raises(loading.CutAfter):
        loading.load(gc, graph, files, tmp_path, words=True, size=40, cut_after=13)  # 3 slices of addresses, 3 of the dictionary, 3 of values, 2 of links, 2 of incoming links
    stats = gc.call("load_api::stats", [graph])
    assert stats["values"] == 91 and stats["links"] == 80 and not stats["values_indexed"], stats
    first = [change([held]), change([short]), change([link]), change([held], True), change([link], True)]
    assert gc.call("load_api::stats", [graph])["triples"] == 171
    assert all(r == "refused" or r == (0, 1) for r in first), first
    stats, _ = loading.load(gc, graph, files, tmp_path, words=True, size=40)
    assert bulk_load.check(stats, manifest, True) == []
    stamp = bulk_load.stamp_of(manifest)
    # 2. value index emptied
    loading.holding(gc, graph, stamp).call("bulk_api::bulk_reset_value_keys", [graph, stamp])
    assert gc.call("bulk_api::bulk_release", [graph, stamp, 1]) is True
    second = [change([held]), change([short]), change([held], True), change([link], True)]
    assert all(r == "refused" or r == (0, 1) for r in second), second
    assert gc.call("load_api::stats", [graph])["triples"] == 171
    stats, _ = loading.load(gc, graph, files, tmp_path, words=True, size=40, redo_keys=True)
    assert stats["values_indexed"] and bulk_load.check(stats, manifest, True) == []
    # 3. word index emptied, graph open
    loading.holding(gc, graph, stamp).call("bulk_api::bulk_reset_words", [graph, stamp])
    assert gc.call("bulk_api::bulk_release", [graph, stamp, 1]) is True
    third = [change([held]), change([short]), change([link]), change([held], True), change([held], True), change([held]), change([held])]
    assert third == [(0, 0), (0, 0), (0, 0), (1, 0), (0, 0), (1, 0), (0, 0)], third
    assert gc.call("load_api::stats", [graph])["triples"] == 171
    stats, _ = loading.load(gc, graph, files, tmp_path, words=True, size=40, redo_words=True)
    # 4. at the end
    last = [change([held]), change([short]), change([link]), change([short], True), change([short]), change([link], True), change([link])]
    assert last == [(0, 0), (0, 0), (0, 0), (1, 0), (1, 0), (1, 0), (1, 0)], last
    stats = gc.call("load_api::stats", [graph])
    assert (stats["triples"], stats["values"], stats["links"]) == (171, 91, 80) and stats["words_indexed"] and stats["values_indexed"]
    found = gc.call("sparql_api::match", [graph, None, "<e:v>", f'"value 3 {LONG}"@fr', 0, 10])["rows"]
    assert [row["s"] for row in found] == ["<e:hub>"], found
    print(f"heavy subject: first load {first}; value index emptied {second}; word index emptied {third}; end {last}")
