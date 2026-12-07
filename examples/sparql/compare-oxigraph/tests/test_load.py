"""Tests of the loader (clevercloud/load.py), against a fake Cellar client and a fake Oxigraph."""

import gzip
import importlib.util
import io
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("load", ROOT / "clevercloud" / "load.py")
load = importlib.util.module_from_spec(spec)
spec.loader.exec_module(load)

G1, G2 = "https://example.org/graph/one", "urn:example:two"


def loads(*pairs):
    return json.dumps([{"graph": g, "source": s} for g, s in pairs])


def test_plan_reads_the_loads_asked_for():
    assert load.plan(loads((G1, "raw/e.nt"), (G2, "nt/fr/"))) == [(G1, "raw/e.nt"), (G2, "nt/fr/")]


@pytest.mark.parametrize("text", ["", "[]", "{}", "not json", '[{"graph": "eurovoc", "source": "a.nt"}]',
                                  '[{"graph": "urn:x:y"}]', '[{"graph": "urn:x:y", "source": "/a.nt"}]',
                                  '[{"graph": "urn:x y", "source": "a.nt"}]', '["urn:x:y=a.nt"]'])
def test_an_empty_or_badly_written_plan_stops_the_loader(text):
    with pytest.raises(ValueError, match="OXIGRAPH_LOADS|load entry"):
        load.plan(text)


def test_files_of_a_prefix_go_from_the_smallest_to_the_largest():
    listing = lambda prefix: [(prefix + "b.nt.gz", 30), (prefix + "a.nt", 20), (prefix + "manifest.json", 1),
                              (prefix + "c.nt.gz", 10)]
    assert load.files(listing, "nt/") == ["nt/c.nt.gz", "nt/a.nt", "nt/b.nt.gz"]
    assert load.files(listing, "raw/e.nt") == ["raw/e.nt"]


def test_a_prefix_without_any_file_stops_the_loader():
    with pytest.raises(ValueError, match="nt/fr/"):
        load.files(lambda prefix: [(prefix + "manifest.json", 1)], "nt/fr/")


def test_done_lists_what_the_journal_holds():
    assert load.done([{"graph": "g", "file": "a.nt"}]) == {("g", "a.nt")}


class FakeProcess:
    def __init__(self, code=0):
        self.stdin, self.code = io.BytesIO(), code
        self.stdin.close = lambda: None

    def wait(self):
        return self.code

    def kill(self):
        pass


def hanging_oxigraph(tmp_path):
    """A fake Oxigraph that never reads its input and never ends on its own."""
    binary = tmp_path / "hanging-oxigraph"
    binary.write_text("#!/bin/bash\nexec sleep 60\n")
    binary.chmod(0o755)
    return str(binary)


def test_a_load_that_hangs_is_stopped_at_its_deadline(tmp_path):
    """oxigraph load has a deadline: a loader that hangs never holds the start for ever while the placeholder answers
    the health check of the platform. The file is larger than a pipe, so that the copy into the loader blocks too."""
    import time
    path = tmp_path / "f.nt"
    path.write_bytes(b"<e:s> <e:p> <e:o> .\n" * 300_000)
    started = time.monotonic()
    with pytest.raises(RuntimeError, match=r"oxigraph load did not finish x/f.nt in 1 s \(OXIGRAPH_LOAD_STEP_SECONDS\)"):
        load.load(hanging_oxigraph(tmp_path), tmp_path / "store", G1, path, "x/f.nt", seconds=1)
    assert time.monotonic() - started < 10


def test_an_optimisation_that_hangs_is_stopped_at_its_deadline(tmp_path):
    import time
    started = time.monotonic()
    with pytest.raises(RuntimeError, match=r"oxigraph optimize did not finish in 1 s"):
        load.optimize(hanging_oxigraph(tmp_path), tmp_path / "store", seconds=1)
    assert time.monotonic() - started < 10


def test_the_deadline_of_a_step_is_a_required_setting():
    """The script has no default of its own: the module alone declares it (6 hours), and always sets it."""
    assert not hasattr(load, "STEP_SECONDS")
    assert load.step_seconds({"OXIGRAPH_LOAD_STEP_SECONDS": "90"}) == 90
    for env in ({}, {"OXIGRAPH_LOAD_STEP_SECONDS": " "}):
        with pytest.raises(ValueError, match="OXIGRAPH_LOAD_STEP_SECONDS is not set"):
            load.step_seconds(env)
    for raw in ("0", "-5", "1.5", "six hours"):
        with pytest.raises(ValueError, match="OXIGRAPH_LOAD_STEP_SECONDS is a whole number"):
            load.step_seconds({"OXIGRAPH_LOAD_STEP_SECONDS": raw})


def test_load_streams_a_compressed_file_to_the_loader(tmp_path):
    path = tmp_path / "f.nt.gz"
    with gzip.open(path, "wb") as f:
        f.write(b"<e:s> <e:p> <e:o> .\n")
    started = []

    def run(command):
        started.append(command)
        started.append(FakeProcess())
        return started[-1]

    load.load("oxigraph", "store", G1, path, "x/f.nt.gz", 60, run=run)
    assert started[0] == ["oxigraph", "load", "--location", "store", "--format", "nt", "--graph", G1]
    assert started[1].stdin.getvalue() == b"<e:s> <e:p> <e:o> .\n"
    with pytest.raises(RuntimeError, match="oxigraph load failed on x/f.nt.gz"):
        load.load("oxigraph", "store", G1, path, "x/f.nt.gz", 60, run=lambda command: FakeProcess(1))


def test_store_bytes_adds_up_every_file(tmp_path):
    (tmp_path / "a").write_bytes(b"123")
    (tmp_path / "d").mkdir()
    (tmp_path / "d" / "b").write_bytes(b"45")
    assert load.store_bytes(tmp_path) == 5


def test_a_failing_transfer_is_tried_again_then_given_up():
    calls, waits, logged = [], [], []

    def flaky():
        calls.append(1)
        if len(calls) < 3:
            raise OSError("503 Service Unavailable")
        return "ok"

    assert load.retried(flaky, sleep=waits.append, log=logged.append) == "ok"
    assert (len(calls), waits, len(logged)) == (3, [30, 30], 2)
    with pytest.raises(OSError):
        load.retried(lambda: (_ for _ in ()).throw(OSError("down")), tries=2, sleep=waits.append, log=logged.append)


def test_the_bucket_is_required():
    assert load.bucket({"OXIGRAPH_LOAD_BUCKET": "data-sets"}) == "data-sets"
    for env in ({}, {"OXIGRAPH_LOAD_BUCKET": ""}, {"OXIGRAPH_LOAD_BUCKET": " "}):
        with pytest.raises(ValueError, match="OXIGRAPH_LOAD_BUCKET"):
            load.bucket(env)


def test_the_journal_is_read_back_and_replaced_at_once(tmp_path):
    path = load.journal_path(tmp_path / "store")
    assert path == tmp_path / "store.loads.csv" and load.read_journal(path) == []
    rows = [{"graph": G1, "file": "a.nt", "bytes": 1, "seconds": 0.1, "store_bytes": 2, "time": "t"}]
    load.write_journal(path, rows)
    assert load.read_journal(path)[0]["file"] == "a.nt" and not (tmp_path / "store.loads.csv.part").exists()


def test_an_unreadable_journal_is_not_taken_for_an_absent_one(tmp_path):
    """An unreadable journal taken for an absent one would load everything again."""
    path = tmp_path / "store.loads.csv"
    path.mkdir()
    with pytest.raises(OSError):
        load.read_journal(path)


def test_the_cellar_client_needs_the_linked_add_on():
    with pytest.raises(ValueError, match="CELLAR_ADDON_HOST"):
        load.s3_client({})


def test_the_cellar_client_retries_by_itself():
    """Cellar sometimes answers 503 for a short while: the client retries, 10 attempts at most, in adaptive mode."""
    env = {"CELLAR_ADDON_HOST": "cellar.example.test", "CELLAR_ADDON_KEY_ID": "x", "CELLAR_ADDON_KEY_SECRET": "y"}
    retries = load.s3_client(env).meta.config.retries
    assert retries["mode"] == "adaptive" and retries["total_max_attempts"] == 11


# --- main: a fake Cellar client and a fake Oxigraph binary that records its calls ------------------------------------


class FakeCellar:
    def __init__(self, objects):
        self.objects, self.downloads = objects, []

    def get_paginator(self, _):
        objects = self.objects

        class Paginator:
            def paginate(self, Bucket, Prefix):
                yield {"Contents": [{"Key": k, "Size": len(v)} for k, v in objects.items() if k.startswith(Prefix)]}

        return Paginator()

    def download_file(self, bucket, key, path):
        self.downloads.append((bucket, key))
        Path(path).write_bytes(self.objects[key])


@pytest.fixture
def oxigraph(tmp_path):
    """A fake Oxigraph: records its arguments and what it reads, then exits with FAKE_CODE (0 by default)."""
    calls = tmp_path / "calls.txt"
    binary = tmp_path / "oxigraph"
    binary.write_text(f'#!/bin/bash\necho "$* $(cat | wc -c | tr -d " ")" >> "{calls}"\nexit "${{FAKE_CODE:-0}}"\n')
    binary.chmod(0o755)
    return binary, calls


def run_main(tmp_path, binary, cellar, plan, optimize=True):
    env = {"OXIGRAPH_LOADS": plan, "OXIGRAPH_LOAD_BUCKET": "data-sets", "OXIGRAPH_BIN": str(binary),
           "OXIGRAPH_LOAD_STEP_SECONDS": "60"}
    return load.main(str(tmp_path / "store"), optimize, env=env, client=lambda env: cellar)


def test_main_loads_each_file_once_then_optimises(tmp_path, oxigraph):
    binary, calls = oxigraph
    (tmp_path / "store").mkdir()
    cellar = FakeCellar({"one.nt": b"<a:s> <a:p> <a:o> .\n", "two/b.nt": b"<b:s> <b:p> <b:o> .\n",
                         "two/a.nt": b"x\n", "two/readme.md": b"no"})
    plan = loads((G1, "one.nt"), (G2, "two/"))
    assert run_main(tmp_path, binary, cellar, plan) == 3
    lines = calls.read_text().splitlines()
    assert lines[0] == f"load --location {tmp_path / 'store'} --format nt --graph {G1} 20"
    assert [line.split()[-2] for line in lines[1:3]] == [G2, G2] and lines[1].endswith(" 2")
    assert lines[3].startswith("optimize --location")
    # a second start loads nothing, and does not optimise again
    assert run_main(tmp_path, binary, cellar, plan) == 0
    assert len(calls.read_text().splitlines()) == 4 and len(cellar.downloads) == 3
    assert [row["file"] for row in load.read_journal(tmp_path / "store.loads.csv")] == ["one.nt", "two/a.nt", "two/b.nt"]


def test_main_without_optimize_does_not_optimise(tmp_path, oxigraph):
    binary, calls = oxigraph
    run_main(tmp_path, binary, FakeCellar({"one.nt": b"x\n"}), loads((G1, "one.nt")), optimize=False)
    assert not any(line.startswith("optimize") for line in calls.read_text().splitlines())


def test_main_stops_at_a_failed_load_and_does_not_journal_it(tmp_path, oxigraph, monkeypatch):
    binary, _ = oxigraph
    monkeypatch.setenv("FAKE_CODE", "1")
    with pytest.raises(RuntimeError, match="oxigraph load failed on one.nt"):
        run_main(tmp_path, binary, FakeCellar({"one.nt": b"x\n"}), loads((G1, "one.nt")))
    assert load.read_journal(tmp_path / "store.loads.csv") == []
