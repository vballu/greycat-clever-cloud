import csv
import io
import urllib.error

import pytest

import load_triples


def test_batches_keep_every_line_and_fixed_size():
    lines = ["a", "", "# c", "b", "d"]
    assert list(load_triples.batches(lines, 2)) == [["a", ""], ["# c", "b"], ["d"]]
    assert list(load_triples.batches([], 2)) == []


def test_done_batches_stops_at_first_gap_or_failure():
    rows = [{"batch": "0", "status": "ok", "lines": "20"}, {"batch": "1", "status": "refused", "lines": "10"},
            {"batch": "2", "status": "failed", "lines": "20"}, {"batch": "3", "status": "ok", "lines": "20"}]
    assert load_triples.done_batches(rows) == (2, 30)
    assert load_triples.done_batches([{"batch": "1", "status": "ok", "lines": "5"}]) == (0, 0)
    assert load_triples.done_batches([]) == (0, 0)


def ok(graph, batch):
    return {"lines": len(batch), "added": len(batch) - 1, "duplicates": 1, "errors": 0, "samples": []}


def run(lines, ingest, **kw):
    out, rejects = io.StringIO(), io.StringIO()
    writer = csv.DictWriter(out, fieldnames=load_triples.FIELDS)
    writer.writeheader()
    totals = load_triples.load(lines, "g", ingest, writer, rejects, sleep=lambda s: None, **kw)
    return totals, list(csv.DictReader(io.StringIO(out.getvalue()))), rejects.getvalue()


def test_load_sends_every_batch_and_sums_results():
    sent = []

    def ingest(graph, batch):
        sent.append((graph, batch))
        return ok(graph, batch)

    totals, rows, _ = run(["a", "b", "c", "d", "e"], ingest, size=2)
    assert [b for _, b in sent] == [["a", "b"], ["c", "d"], ["e"]]
    assert totals == {"batches": 3, "lines": 5, "added": 2, "duplicates": 3, "errors": 0, "refusals": 0}
    assert [r["batch"] for r in rows] == ["0", "1", "2"] and {r["status"] for r in rows} == {"ok"}


def test_load_resumes_after_skipped_batches():
    sent = []
    totals, rows, _ = run(["a", "b", "c", "d", "e"], lambda g, b: sent.append(b) or ok(g, b), size=2, skip=2)
    assert sent == [["e"]] and rows[0]["batch"] == "2" and totals["batches"] == 1


def test_load_records_rejected_lines():
    def ingest(graph, batch):
        return {"lines": 1, "added": 0, "duplicates": 0, "errors": 1, "samples": ["bad: x"]}

    totals, rows, rejects = run(["x"], ingest, size=1)
    assert totals["errors"] == 1 and rows[0]["errors"] == "1" and rejects == " batch 0: bad: x\n"


@pytest.mark.parametrize("field", sorted(load_triples.INGEST_FIELDS))
def test_a_field_missing_from_a_batch_result_stops_the_load_and_names_it(field):
    """Fail fast. Read through `.get("samples") or []`, an answer without the refused lines would pass for a batch
    with no refusal. The result of a written batch always carries its four fields (`IngestResult`)."""
    def ingest(graph, batch):
        return {k: v for k, v in ok(graph, batch).items() if k != field}

    with pytest.raises(load_triples.Stop, match=f"field {field} missing from the answer of load_api::ingest or load_api::import_file"):
        run(["a"], ingest, size=1)
    with pytest.raises(load_triples.Stop, match=f"field {field} of the answer .* expected .*, got None"):
        run(["a"], lambda g, b: {**ok(g, b), field: None}, size=1)


def test_refused_batch_is_noted_and_not_retried():
    calls = []

    def ingest(graph, batch):
        calls.append(batch)
        if batch == ["b"]:
            raise urllib.error.HTTPError("u", 400, "Bad Request", {}, None)
        return ok(graph, batch)

    totals, rows, _ = run(["a", "b", "c"], ingest, size=1)
    assert len(calls) == 3 and totals["refusals"] == 1
    assert [r["status"] for r in rows] == ["ok", "refused", "ok"]


def test_unreachable_greycat_stops_after_retries_and_saves_the_log():
    calls, saved = [], []

    def ingest(graph, batch):
        calls.append(batch)
        raise urllib.error.URLError("down")

    with pytest.raises(load_triples.Stop):
        run(["a", "b"], ingest, size=1, checkpoint=saved.append)
    assert len(calls) == load_triples.RETRIES and saved == [0]


def test_a_failing_batch_waits_between_attempts_but_not_after_the_last():
    def down(graph, batch):
        raise urllib.error.URLError("down")

    waits = []
    status, _, err, _ = load_triples.send_batch(down, "g", ["a"], sleep=waits.append)
    assert status == "failed" and "down" in err
    assert waits == [2 ** n * 10 for n in range(load_triples.RETRIES - 1)]


def test_checkpoints_measure_then_save_and_always_save_at_the_end():
    saved = []
    _, rows, _ = run(list("abcde"), ok, size=1, every=2, measure=lambda: 42, checkpoint=saved.append)
    assert saved == [2, 4, 5]
    assert [r["store_bytes"] for r in rows] == ["", "42", "", "42", ""]
    saved.clear()
    run(list("abcd"), ok, size=1, every=2, measure=lambda: 42, checkpoint=saved.append)
    assert saved == [2, 4]


def test_rows_carry_the_file_name():
    out, rejects = io.StringIO(), io.StringIO()
    writer = csv.DictWriter(out, fieldnames=load_triples.FIELDS)
    writer.writeheader()
    load_triples.load(["a"], "g", ok, writer, rejects, size=1, name="d/f.nt.gz")
    assert list(csv.DictReader(io.StringIO(out.getvalue())))[0]["file"] == "d/f.nt.gz"


def test_order_follows_priority_then_size():
    keys = [(900, "p/wikilinks.nt.gz"), (50, "p/short-abstracts.nt.gz"), (10, "p/images.nt.gz"),
            (70, "p/labels.nt.gz"), (5, "p/homepages.nt.gz")]
    got = load_triples.order(keys, ["labels", "short-abstracts"])
    assert got == ["p/labels.nt.gz", "p/short-abstracts.nt.gz", "p/homepages.nt.gz", "p/images.nt.gz",
                   "p/wikilinks.nt.gz"]
    assert load_triples.order(keys, [])[0] == "p/homepages.nt.gz"


class FakeStore:
    """Fake storage: `sizes` gives the successive readings."""

    def __init__(self, sizes):
        self.sizes, self.compactions = list(sizes), 0

    def size(self):
        return self.sizes.pop(0) if len(self.sizes) > 1 else self.sizes[0]

    def compact(self):
        self.compactions += 1


def guard(store, step, limit=0, log=None):
    return load_triples.Guard(store.size, store.compact, step, limit, log=log, sleep=lambda s: None, stable=2)


def test_guard_does_not_compact_below_the_step():
    store = FakeStore([100, 150, 190])
    g = guard(store, step=100)
    assert [g.measure(), g.measure(), g.measure()] == [100, 150, 190]
    assert store.compactions == 0 and not g.over


def test_guard_compacts_after_growth_and_waits_until_stable():
    logged = []
    store = FakeStore([100, 250, 250, 180, 120, 120, 120])
    g = guard(store, step=100, log=logged.append)
    assert g.measure() == 100
    assert g.measure() == 120
    assert store.compactions == 1 and g.base == 120
    assert logged[0]["bytes_before"] == 250 and logged[0]["bytes_after"] == 120


def test_guard_flags_a_store_still_over_the_limit_after_compaction():
    store = FakeStore([100, 500, 500, 400, 400, 400])
    g = guard(store, step=100, limit=300)
    g.measure()
    assert g.measure() == 400 and g.over
    small = guard(FakeStore([100, 500, 500, 200, 200, 200]), step=100, limit=300)
    small.measure()
    assert small.measure() == 200 and not small.over


def test_load_resumes_on_lines_when_the_batch_size_changed():
    sent = []
    totals, rows, _ = run(list("abcdefg"), lambda g, b: sent.append(b) or ok(g, b), size=3, skip=2, skip_lines=4)
    assert sent == [["e", "f", "g"]] and rows[0]["batch"] == "2" and totals["lines"] == 3


def test_failed_task_is_noted_as_refused_and_not_retried():
    import common
    calls = []

    def ingest(graph, batch):
        calls.append(batch)
        raise common.TaskError("task 7 error: boom")

    totals, rows, _ = run(["a"], ingest, size=1)
    assert len(calls) == 1 and totals["refusals"] == 1 and rows[0]["status"] == "refused" and "boom" in rows[0]["error"]


def test_refusal_can_stop_the_load_and_leave_the_batch_to_redo():
    def ingest(graph, batch):
        raise urllib.error.HTTPError("u", 413, "Payload Too Large", {}, None)

    out, rejects = io.StringIO(), io.StringIO()
    writer = csv.DictWriter(out, fieldnames=load_triples.FIELDS)
    writer.writeheader()
    with pytest.raises(load_triples.Stop):
        load_triples.load(["a", "b"], "g", ingest, writer, rejects, size=1, sleep=lambda s: None, stop_on_refusal=True)
    rows = list(csv.DictReader(io.StringIO(out.getvalue())))
    assert [r["status"] for r in rows] == ["failed"] and load_triples.done_batches(rows) == (0, 0)


class FakeFiles:
    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    def put_file(self, path, data, timeout=1800, size=None):
        body = data.read()
        assert size == len(body)
        self.calls.append(("put", path, body))
        return f"automate/{path}"

    def call_task(self, fn, args=(), task_class="large"):
        self.calls.append(("task", fn, list(args), task_class))
        if self.fail:
            raise load_triples.common.TaskError("boom")
        return {"lines": 2, "added": 2, "duplicates": 0, "errors": 0, "samples": []}

    def delete_file(self, path, timeout=60):
        self.calls.append(("delete", path))


def test_ingest_by_file_uploads_imports_then_deletes(tmp_path):
    gc = FakeFiles()
    result = load_triples.ingest_by_file(gc, "g", ["<a> <b> <c> .", "<d> <e> \"é\" ."], work=tmp_path)
    assert result["added"] == 2
    assert gc.calls == [
        ("put", "import/g.nt", "<a> <b> <c> .\n<d> <e> \"é\" .\n".encode()),
        ("task", "load_api::import_file", ["g", "automate/import/g.nt"], "large"),
        ("delete", "import/g.nt"),
    ]
    assert list(tmp_path.iterdir()) == []


def test_ingest_by_file_deletes_the_file_even_when_the_import_fails(tmp_path):
    gc = FakeFiles(fail=True)
    with pytest.raises(load_triples.common.TaskError):
        load_triples.ingest_by_file(gc, "g", ["x"], work=tmp_path)
    assert gc.calls[-1] == ("delete", "import/g.nt")


def test_wait_tidy_follows_the_queue_until_it_is_empty():
    states = [{"pending": 7, "tidied": 0, "links": 7}, {"pending": 3, "tidied": 4, "links": 7},
              {"pending": 0, "tidied": 7, "links": 7}]
    logged = []
    last = load_triples.wait_tidy(lambda: states.pop(0), logged.append, sleep=lambda s: None)
    assert last["pending"] == 0 and [r["pending"] for r in logged] == [7, 3, 0]
    assert logged[-1]["tidied"] == 7 and logged[-1]["links"] == 7


def test_wait_tidy_stops_when_nothing_moves():
    with pytest.raises(load_triples.Stop):
        load_triples.wait_tidy(lambda: {"pending": 5, "tidied": 0, "links": 5}, lambda r: None, sleep=lambda s: None,
                          patience=3)


def test_settle_calls_until_nothing_has_to_move():
    left = [1500000, 1000000, 500000, 0]
    assert load_triples.settle(lambda: left.pop(0)) == 3 and left == []
    assert load_triples.settle(lambda: 0) == 0
    with pytest.raises(load_triples.Stop):
        load_triples.settle(lambda: 5, limit=3)


# Stop at the first error: unknown setting, unreadable log, refused batches.

def loader_settings(**env):
    """The loader settings read by another process: a refusal there is an exit with a message, not a traceback."""
    import os
    import subprocess
    import sys
    code = "import load_triples; print(repr(load_triples.TASK_CLASS))"
    clean = {k: v for k, v in os.environ.items() if k != "TASK_CLASS"}
    return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env={**clean, **env},
                          cwd=os.path.dirname(os.path.abspath(__file__)), timeout=60)


def test_an_unknown_task_class_stops_the_loader_at_once():
    """An unknown TASK_CLASS (here "grande") stops the loader as the settings are read, naming the setting and the
    allowed values, rather than going to GreyCat with every batch. Empty: direct call."""
    assert loader_settings().stdout.strip() == "''"
    assert loader_settings(TASK_CLASS="medium").stdout.strip() == "'medium'"
    done = loader_settings(TASK_CLASS="grande")
    assert done.returncode != 0 and "TASK_CLASS takes one of these values: small, medium, large" in done.stderr


def test_an_unreadable_log_stops_the_loader_before_greycat(monkeypatch, tmp_path):
    """A Cellar log that cannot be read (outage, refused key) stops the loader before it opens GreyCat. Taken for a
    missing log, it would make the loader start again from the first batch and overwrite, in the Cellar, the log of
    everything already done."""
    import common

    class Cut:
        def download_file(self, bucket, key, path):
            raise ConnectionError("the Cellar does not answer")

    monkeypatch.setattr(common, "s3_client", lambda: Cut())
    monkeypatch.setattr(common, "target", lambda: pytest.fail("GreyCat opened despite an unreadable log"))
    for name, value in {"TARGET_GRAPH": "g", "TARGET_NAME": "c", "WORK_DIR": str(tmp_path), "CELLAR_BUCKET": "b", "SOURCE_KEY": "a.nt"}.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(ConnectionError):
        load_triples.main()


def test_refused_batches_make_the_load_end_in_failure():
    """A refused batch is recorded and the load carries on (without STOP_ON_REFUSAL). Ending on "load complete",
    exit code 0, would hide the missing triples. The number of refused batches in the log, earlier runs included,
    decides the exit code."""
    rows = [{"file": "a", "batch": "0", "status": "ok"}, {"file": "a", "batch": "1", "status": "refused"},
            {"file": "b", "batch": "0", "status": "refused"}]
    assert load_triples.refused(rows) == ["a batch 1", "b batch 0"]
    assert load_triples.refused(rows[:1]) == []
