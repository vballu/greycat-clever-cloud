import urllib.error
from pathlib import Path

import pytest

import common
import loader

# the folder of the tool, where the loader reads its settings at import
HERE = Path(__file__).resolve().parent.parent


def test_lots_group_files_in_order():
    keys = [f"k{i}" for i in range(5)]
    assert loader.lots(keys, 2) == [["k0", "k1"], ["k2", "k3"], ["k4"]]
    assert loader.lots([], 2) == []


def test_clean_replaces_non_finite_numbers_and_drops_empty_lines():
    assert loader.clean('{"v":[[1,NaN],[2,-Infinity],[3,4.5]]}\n') == '{"v":[[1,null],[2,null],[3,4.5]]}'
    assert loader.clean('{"c":"NaN.class","v":[[1,2]]}') == '{"c":"NaN.class","v":[[1,2]]}'
    assert loader.clean("  \n") is None


def test_build_writes_one_series_per_line(tmp_path):
    path = tmp_path / "lot.ndjson"
    n, size = loader.build([['{"c":"a"}', "", '{"c":"b","v":[[1,NaN]]}'], ['{"c":"c"}\n']], path)
    assert n == 3
    assert path.read_text() == '{"c":"a"}\n{"c":"b","v":[[1,null]]}\n{"c":"c"}\n'
    assert size == path.stat().st_size


class FakeGreyCat:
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
            raise common.TaskError("boom")
        return {"series": 2, "points": 5, "skipped": 0}

    def delete_file(self, path, timeout=60):
        self.calls.append(("delete", path))


def test_send_lot_uploads_imports_then_deletes(tmp_path):
    path = tmp_path / "lot.ndjson"
    path.write_text('{"c":"a"}\n')
    gc = FakeGreyCat()
    assert loader.send_lot(gc, path)["series"] == 2
    assert gc.calls == [("put", "import/metrics.ndjson", b'{"c":"a"}\n'),
                        ("task", "metrics::import_file", ["automate/import/metrics.ndjson"], "large"),
                        ("delete", "import/metrics.ndjson")]


def test_send_lot_deletes_the_file_even_when_the_import_fails(tmp_path):
    path = tmp_path / "lot.ndjson"
    path.write_text("x\n")
    gc = FakeGreyCat(fail=True)
    with pytest.raises(common.TaskError):
        loader.send_lot(gc, path)
    assert gc.calls[-1] == ("delete", "import/metrics.ndjson")


def test_send_with_retries_succeeds_refuses_or_gives_up():
    status, result, err, _ = loader.send_with_retries(lambda: {"series": 1}, sleep=lambda s: None)
    assert (status, result, err) == ("ok", {"series": 1}, "")

    calls = []

    def refused():
        calls.append(1)
        raise urllib.error.HTTPError("u", 400, "Bad Request", {}, None)

    assert loader.send_with_retries(refused, sleep=lambda s: None)[0] == "refused" and len(calls) == 1

    def failed_task():
        raise common.TaskError("task 7 error")

    status, _, err, _ = loader.send_with_retries(failed_task, sleep=lambda s: None)
    assert status == "refused" and "task 7" in err

    calls.clear()

    def down():
        calls.append(1)
        raise urllib.error.URLError("down")

    waits = []
    assert loader.send_with_retries(down, sleep=waits.append)[0] == "failed" and len(calls) == loader.RETRIES
    # a pause between two attempts, none after the last
    assert waits == [2 ** n * 10 for n in range(loader.RETRIES - 1)]


def test_wait_tidy_follows_the_queue_until_it_is_empty():
    states = [{"pending": 9, "tidied": 0, "series": 9}, {"pending": 0, "tidied": 9, "series": 9}]
    logged = []
    assert loader.wait_tidy(lambda: states.pop(0), logged.append, sleep=lambda s: None)["pending"] == 0
    assert [r["pending"] for r in logged] == [9, 0] and logged[-1]["tidied"] == 9
    with pytest.raises(loader.Stop):
        loader.wait_tidy(lambda: {"pending": 5, "tidied": 0, "series": 5}, lambda r: None, sleep=lambda s: None,
                         patience=2)


# Fail fast at the first error: badly written settings, unreadable journal.

def loader_settings(**env):
    """The settings of the loader read by another process: a refusal there is an exit with a message, not a trace."""
    import os
    import subprocess
    import sys
    clean = {k: v for k, v in os.environ.items() if k not in ("FILES_PER_LOT", "MAX_STORE_GB", "TASK_CLASS")}
    code = "import loader; print(loader.FILES_PER_LOT, loader.MAX_STORE_BYTES, loader.TASK_CLASS)"
    return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env={**clean, **env},
                          cwd=HERE, timeout=60)


@pytest.mark.parametrize("name,value", [("FILES_PER_LOT", "0"), ("FILES_PER_LOT", "-1"), ("FILES_PER_LOT", "sixteen"),
                                        ("MAX_STORE_GB", "nan"), ("MAX_STORE_GB", "-1"), ("TASK_CLASS", "big")])
def test_a_setting_badly_written_stops_the_loader_at_once(name, value):
    """A setting badly written stops the loader with its name: FILES_PER_LOT=-1 would load nothing and end in success,
    MAX_STORE_GB=nan would never trigger, TASK_CLASS=big would go as it is to GreyCat."""
    assert loader_settings().stdout.split() == ["16", "0", "large"]
    done = loader_settings(**{name: value})
    assert done.returncode != 0 and name in done.stderr and "Traceback" not in done.stderr


def test_a_journal_that_cannot_be_read_stops_the_loader_before_greycat(monkeypatch, tmp_path):
    """A journal of the Cellar that cannot be read is never taken for a missing one: the loader would send every file
    again and overwrite in the Cellar the journal of what is done. Only the absence (404) is a first load."""
    class Cut:
        def download_file(self, bucket, key, path):
            raise ConnectionError("the Cellar does not answer")

    monkeypatch.setattr(common, "s3_client", lambda: Cut())
    monkeypatch.setattr(common, "target", lambda: pytest.fail("GreyCat opened despite an unreadable journal"))
    for name, value in {"TARGET_NAME": "c", "WORK_DIR": str(tmp_path), "CELLAR_BUCKET": "b",
                        "SOURCE_PREFIX": "p/"}.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(ConnectionError):
        loader.main()


class _Refused(Exception):
    """An error of the Cellar as botocore gives it: a code in `response`."""

    def __init__(self, code):
        super().__init__(f"Cellar: {code}")
        self.response = {"Error": {"Code": code}}


def test_a_missing_journal_is_none_and_any_other_cellar_error_stops():
    """Fail fast: only the absence of the journal reads as "journal missing"; any other read error of the Cellar
    stops, and the load never starts again from zero."""
    def failing(error):
        def read():
            raise error
        return read
    assert common.if_present(lambda: "read") == "read"
    for code in ("404", "NoSuchKey", "NotFound"):
        assert common.if_present(failing(_Refused(code))) is None
    for error in (_Refused("AccessDenied"), ConnectionError("Cellar out of reach")):
        with pytest.raises(type(error)):
            common.if_present(failing(error))


def test_an_uploaded_file_that_cannot_be_removed_is_said():
    class Gc:
        def delete_file(self, remote):
            raise OSError("GreyCat out of reach")
    said = []
    common.forget_file(Gc(), "import/metrics.ndjson", said.append)
    assert said == ["WARNING: file uploaded to GreyCat not deleted: import/metrics.ndjson: OSError: GreyCat out of reach"]


def test_the_counts_of_a_lot_are_read_strictly():
    """Fail fast. The counts of a lot are read strictly: an answer without them would leave empty cells in the
    journal, as a failed lot. An "ok" lot carries its three counts; a failed lot has no result, its cells stay
    empty and its status says so."""
    assert loader.lot_counts("ok", {"series": 2, "points": 9, "skipped": 1}) == {"series": 2, "points": 9, "skipped": 1}
    assert loader.lot_counts("failed", None) == loader.lot_counts("refused", None) == {
        "series": "", "points": "", "skipped": ""}
    for field in ("series", "points", "skipped"):
        partial = {k: v for k, v in {"series": 2, "points": 9, "skipped": 1}.items() if k != field}
        with pytest.raises(loader.Stop, match=f"field {field} missing from the answer of metrics::import_file: check"):
            loader.lot_counts("ok", partial)
    with pytest.raises(loader.Stop, match="metrics::import_file returned None instead of its fields"):
        loader.lot_counts("ok", None)
    with pytest.raises(loader.Stop, match="field points of the answer of metrics::import_file: a whole number "
                                          "expected, got '9'"):
        loader.lot_counts("ok", {"series": 2, "points": "9", "skipped": 1})


def test_the_cellar_client_retries_by_itself(monkeypatch):
    """The Cellar sometimes answers 503 for a short while: the client retries, 10 attempts at most, in adaptive
    mode."""
    for name in ("CELLAR_ADDON_HOST", "CELLAR_ADDON_KEY_ID", "CELLAR_ADDON_KEY_SECRET"):
        monkeypatch.setenv(name, "x")
    retries = common.s3_client().meta.config.retries
    assert retries["mode"] == "adaptive" and retries["total_max_attempts"] == 11
