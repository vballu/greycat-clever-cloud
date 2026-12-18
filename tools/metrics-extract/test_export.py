import csv
import gzip
import json
import os
import re
import urllib.error

import pytest

import export
import inventory
from export import HOUR_US, Request, active_find_script, fetch_script, halve, plan, run_requests
from inventory import any_of

END = 100 * HOUR_US


@pytest.fixture(autouse=True)
def no_pause(monkeypatch):
    monkeypatch.setattr(inventory, "PAUSE_SECONDS", 0)


def covered(requests):
    """Series covered: (class, app or None for all) by window."""
    return sorted((c, r.apps, r.start_us, r.end_us) for r in requests for c in r.classes)


def test_plan_respects_budget_and_covers_every_class():
    pairs = [[f"c{i}", "a"] for i in range(50)] + [["big", f"app{i}"] for i in range(40)]
    reqs = plan("o", pairs, END - HOUR_US, END, budget=600)  # 10 series per request
    assert all(r.points() <= 600 for r in reqs)
    classes = sorted(c for r in reqs for c in r.classes)
    assert classes == sorted([f"c{i}" for i in range(50)] + ["big"] * 4)
    big = [r for r in reqs if r.classes == ("big",)]
    assert sorted(a for r in big for a in r.apps) == sorted(f"app{i}" for i in range(40))
    assert len({r.ident for r in reqs}) == len(reqs)


def test_single_huge_app_is_split_in_time():
    pairs = [["lb", "app"]] * 30
    reqs = plan("o", pairs, END - 24 * HOUR_US, END, budget=1800)  # 1 h for 30 series
    assert len(reqs) >= 24
    assert all(r.points() <= 1800 for r in reqs)
    spans = sorted((r.start_us, r.end_us) for r in reqs)
    assert spans[0][0] == END - 24 * HOUR_US and spans[-1][1] == END
    assert all(a[1] == b[0] for a, b in zip(spans, spans[1:]))  # contiguous, without a gap


def test_a_low_rate_plans_few_requests_and_keeps_it_on_resumption(tmp_path):
    pairs = [[f"c{i}", f"app{j}"] for i in range(10) for j in range(1000)]  # short-lived applications
    start = END - 30 * 24 * HOUR_US
    assert len(plan("o", pairs, start, END)) > 500  # planned as if each series held 60 points per hour
    reqs = plan("o", pairs, start, END, per_series_hour=0.01)
    assert len(reqs) == 1 and reqs[0].apps == () and len(reqs[0].classes) == 10
    path = tmp_path / "plan.json"
    export.save_plan(reqs, path)
    loaded = export.load_plan(path)
    assert loaded == reqs and loaded[0].points() == 10_000 * 720 * 0.01
    assert all(p.per_series_hour == 0.01 for p in halve(loaded[0]))


def test_a_plan_saved_without_a_rate_loads_with_the_default(tmp_path):
    path = tmp_path / "plan.json"
    path.write_text(json.dumps([{"org": "o", "classes": ["a"], "apps": [], "start_us": END - HOUR_US,
                                 "end_us": END, "series": 2, "ident": "000000"}]))
    assert export.load_plan(path)[0].per_series_hour == export.POINTS_PER_SERIES_HOUR


def test_a_low_rate_reaches_the_split_and_complement_requests():
    pairs = [["big", f"app{i}"] for i in range(40)]
    start = END - 24 * HOUR_US
    at_default = plan("o", pairs, start, END, budget=1800)
    low = plan("o", pairs, start, END, budget=1800, per_series_hour=1)  # 40 series x 24 h = 960 points
    assert len(low) == 1 < len(at_default)
    one_app = plan("o", [["lb", "app"]] * 30, start, END, budget=1800, per_series_hour=30)  # 1.5 h for 30 series
    assert len(one_app) == 16 and all(r.per_series_hour == 30 for r in one_app)
    assert len(plan("o", [["lb", "app"]] * 30, start, END, budget=1800)) == 32  # 45 min at the default
    extra = export.complement_plan("o", pairs, [], start, END, per_series_hour=1)
    assert all(r.per_series_hour == 1 for r in extra) and extra[0].points() == 960
    # a class split into groups of applications, one of them too large, and series without app_id
    groups = [["big", f"app{i}"] for i in range(40)] + [["big", "huge"]] * 30 + [["big", None]] * 2
    split = plan("o", groups, start, END, budget=1800, per_series_hour=30)  # 720 points a series
    assert {r.apps for r in split} >= {("huge",), ("",), ("app0", "app1")}
    assert all(r.per_series_hour == 30 for r in split)


def test_an_answer_beyond_the_size_limit_is_halved(tmp_path, monkeypatch):
    import io
    import urllib.request
    monkeypatch.delenv("WARP10_URL", raising=False)
    asked = []

    class Answer(io.BytesIO):
        def read(self, size=-1):
            asked.append(size)
            return super().read(size)

    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout: Answer(b"x" * 11))
    with pytest.raises(inventory.LimitReached):
        export.exec_with_timeout("script", limit=10)
    assert export.exec_with_timeout("script", limit=11) == "x" * 11
    assert asked == [11, 12]  # never the whole answer
    reqs = [Request("o", ("a", "b"), (), END - HOUR_US, END, 2, "000000")]

    def run(script):
        if "\\Qa\\E|\\Qb\\E" in script:
            raise inventory.LimitReached("answer beyond 10 bytes")
        return json.dumps([[gts("a", "x", 1)]])

    assert run_requests("T", reqs, run, lambda p, k: None, tmp_path / "j.csv", tmp_path) == (2, 0)


def test_the_rate_of_the_file_makes_the_plan_and_the_complement(tmp_path, monkeypatch):
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path))
    monkeypatch.setattr(export, "cellar_env", lambda addon: {})
    monkeypatch.setattr(export, "cellar_client", lambda env: Cellar(["b"]))
    monkeypatch.setattr(inventory, "read_token", lambda org: "FAKETOKEN")
    found = [[["cpu", "a"]], [["cpu", "a"], ["mem", "a"]]]
    monkeypatch.setattr(export, "active_pairs", lambda token, run, start_us, root="", apps=None: (found.pop(0), []))

    def requests(token, requests, run, store, journal, tmp):
        journal.write_text("request\n")
        return len(requests), 0

    monkeypatch.setattr(export, "run_requests", requests)
    rates = {"orga_a": 0.5}
    out = tmp_path / "export_1h_1700000000"
    for complement in (False, True):
        assert export.main("addon", "b", 1, 1_700_000_000, ["orga_a"], {"orga_a": "A"},
                           complement=complement, rates=rates) == 0
        assert export.main("addon", "b", 1, 1_700_000_000, ["orga_a"], {"orga_a": "A"},
                           complement=complement, rates=rates) == 0  # resumed with the same rate
    for name in ("plan_orga_a.json", "plan_complement_orga_a.json"):
        assert [r.per_series_hour for r in export.load_plan(out / name)] == [0.5]


def test_a_plan_made_with_another_rate_stops_the_extraction_before_any_call(tmp_path, monkeypatch, capsys):
    """Every organisation is checked first: none is extracted, and the message names each one that changed."""
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path))
    for name in ("cellar_env", "cellar_client", "run_requests", "active_pairs", "exec_with_timeout"):
        monkeypatch.setattr(export, name, lambda *a, **k: pytest.fail("called before the check of the rates"))
    monkeypatch.setattr(inventory, "read_token", lambda org: pytest.fail("token read before the check of the rates"))
    out = tmp_path / "export_1h_360000"
    out.mkdir()
    scope_a = inventory.scope_key("orga_a", ["app_1"])  # an organisation of [applications]: its plan is keyed apart
    export.save_plan(plan(scope_a, [["a", "app_1"]], END - HOUR_US, END), out / f"plan_{scope_a}.json")
    export.save_plan(plan("orga_c", [["a", "x"]], END - HOUR_US, END), out / "plan_orga_c.json")
    export.save_plan(plan("orga_b", [["a", "x"]], END - HOUR_US, END, per_series_hour=2), out / "plan_orga_b.json")
    export.save_plan(plan("orga_c", [["a", "x"]], END - HOUR_US, END), out / "plan_complement_p_orga_c.json")
    names = {"orga_a": "A", "orga_b": "B", "orga_c": "C"}
    assert export.main("cellar_0", "b", 1, 360000, list(names), names, apps={"orga_a": ["app_1"]},
                       rates={"orga_a": 0.5}) == 1
    said = capsys.readouterr().out
    assert "A: the plan" in said and "made with 60 points per series and hour, organisations.toml gives 0.5" in said
    assert "B: the plan" in said and "made with 2 points per series and hour, the default is 60" in said
    assert "C: the plan" not in said
    # a complement plan is checked the same way
    assert export.main("cellar_0", "b", 1, 360000, ["orga_c"], names, complement=True, root="p",
                       rates={"orga_c": 3}) == 1
    assert "plan_complement_p_orga_c.json was made with 60" in capsys.readouterr().out
    assert not (out / "journal.csv").exists()


def test_two_organisations_share_the_folder_and_the_journal(tmp_path):
    """Two extractions run at the same time with the same END: their requests have the same identifiers, their
    temporary files do not, and the journal holds one header."""
    seen = []

    def store(path, key):
        seen.append((path.name, key))

    journal = tmp_path / "journal.csv"
    for org in ("orga_a", "orga_b"):
        reqs = [Request(org, ("a",), (), END - HOUR_US, END, 1, "000000")]
        run_requests("T", reqs, lambda script: json.dumps([[gts("a", "x", 1)]]), store, journal, tmp_path)
    assert seen == [("orga_a-000000.ndjson.gz", "orga_a/000000.ndjson.gz"),
                    ("orga_b-000000.ndjson.gz", "orga_b/000000.ndjson.gz")]
    lines = journal.read_text().splitlines()
    assert lines[0].startswith("request,") and sum(line.startswith("request,") for line in lines) == 1
    assert len(lines) == 3


def test_a_journal_opened_by_two_extractions_at_once_gets_one_header(tmp_path):
    journal = tmp_path / "journal.csv"
    with open(journal, "a", newline="") as first, open(journal, "a", newline="") as second:
        for jf in (first, second):  # both opened on an empty file, before any header
            export.write_header_once(jf, csv.DictWriter(jf, export.JOURNAL_FIELDS))
    assert journal.read_text().count("request,scope") == 1


def test_a_bucket_created_meanwhile_by_another_extraction_is_no_failure():
    class Raced(Cellar):
        def __init__(self, code):
            super().__init__()
            self.code = code

        def create_bucket(self, Bucket):
            e = Exception(self.code)
            e.response = {"Error": {"Code": self.code}}
            raise e

    export.ensure_bucket(Raced("BucketAlreadyOwnedByYou"), "metrics")
    with pytest.raises(Exception, match="BucketAlreadyExists"):  # the name belongs to someone else
        export.ensure_bucket(Raced("BucketAlreadyExists"), "metrics")

    class TimedOut(Cellar):
        def create_bucket(self, Bucket):
            e = TimeoutError("read timed out")
            e.response = None  # as the network errors of botocore
            raise e

    with pytest.raises(TimeoutError, match="read timed out"):
        export.ensure_bucket(TimedOut(), "metrics")


def test_the_journal_header_is_checked_and_written_under_the_lock(tmp_path, monkeypatch):
    """The size alone does not order two extractions: the check and the header run while this one holds the lock."""
    import fcntl
    journal = tmp_path / "journal.csv"
    real_fstat = os.fstat
    held = []

    def probe(what):
        with open(journal, "a") as other:
            try:
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(other, fcntl.LOCK_UN)
                held.append((what, False))
            except BlockingIOError:
                held.append((what, True))

    def fstat(fd):
        probe("size")
        return real_fstat(fd)

    class Writer(csv.DictWriter):
        def writeheader(self):
            probe("header")
            return super().writeheader()

    monkeypatch.setattr(export.os, "fstat", fstat)
    with open(journal, "a", newline="") as jf:
        export.write_header_once(jf, Writer(jf, export.JOURNAL_FIELDS))
    assert held == [("size", True), ("header", True)]
    assert journal.read_text().startswith("request,scope,")


@pytest.mark.parametrize("argv", [
    ["--prefix", "p", "cellar_0", "b", "24", "1700000000"],  # without --complement: it would cut the main plan
    ["--complement", "--prefix"],
    ["cellar_0", "b", "24"],
    ["cellar_0", "b", "a day", "1700000000"],
    ["cellar_0", "b", "\u00b2", "1700000000"],  # a digit for str.isdigit, not for int
])
def test_wrong_arguments_exit_on_the_usage(argv):
    with pytest.raises(SystemExit) as e:
        export.parse_args(argv)
    assert e.value.code == export.USAGE


@pytest.mark.parametrize("prefix", ["", "p'", "p|q", "p/../q", "p q", "\\E.*"])
def test_a_prefix_outside_its_characters_exits_before_any_call(prefix):
    """The prefix goes into the regular expression of the classes and into the name of the plan."""
    with pytest.raises(SystemExit) as e:
        export.parse_args(["--complement", "--prefix", prefix, "cellar_0", "b", "24", "1700000000"])
    assert "--prefix takes letters, digits" in e.value.code


def test_arguments_are_read():
    assert export.parse_args(["--complement", "--prefix", "p", "cellar_0", "b", "24", "1700000000", "orga_a"]) == (
        True, "p", "cellar_0", "b", 24, 1700000000, ["orga_a"])
    assert export.parse_args(["--complement", "--prefix", "Prom.go_gc-9", "cellar_0", "b", "24", "1700000000"])[1] == (
        "Prom.go_gc-9")
    assert export.parse_args(["cellar_0", "b", "24", "1700000000"]) == (
        False, "", "cellar_0", "b", 24, 1700000000, [])


def test_series_without_app_id_get_their_own_request():
    pairs = [["lb", f"a{i}"] for i in range(20)] + [["lb", None]] * 3
    reqs = plan("o", pairs, END - HOUR_US, END, budget=600)
    assert any(r.apps == ("",) and r.series == 3 for r in reqs)


def test_halve_classes_then_apps_then_time():
    r = Request("o", ("a", "b", "c"), (), END - HOUR_US, END, 9, "000001")
    parts = halve(r)
    assert [p.classes for p in parts] == [("a",), ("b", "c")]
    r = Request("o", ("a",), ("x", "y"), END - HOUR_US, END, 2, "000002")
    assert [p.apps for p in halve(r)] == [("x",), ("y",)]
    r = Request("o", ("a",), ("x",), END - HOUR_US, END, 1, "000003")
    parts = halve(r)
    assert parts[0].end_us == parts[1].start_us and parts[0].start_us == r.start_us
    assert halve(Request("o", ("a",), ("x",), END - 60_000_000, END, 1, "4")) == []


def test_scripts_read_nothing_outside_the_window():
    s = fetch_script("T", Request("o", ("cpu.idle",), ("app_1",), END - HOUR_US, END, 1))
    assert f"'end' {END - 1} 'timespan' {HOUR_US}" in s
    assert "'app_id' '~(\\Qapp_1\\E)'" in s and "AUTHENTICATE" not in s
    assert "FETCH" not in active_find_script("T", "~.*", END - HOUR_US)


def gts(c, app, n):
    return {"c": c, "l": {"app_id": app}, "a": {}, "v": [[i, 1.0] for i in range(n)]}


def test_run_requests_uploads_journals_and_resumes(tmp_path):
    reqs = plan("o", [["a", "x"], ["b", "y"]], END - HOUR_US, END, budget=60)
    stored, calls = {}, []

    def run(script):
        calls.append(script)
        return json.dumps([[gts("a", "x", 5)]])

    def store(path, key):
        stored[key] = gzip.open(path, "rt").read()

    journal = tmp_path / "journal.csv"
    assert run_requests("T", reqs, run, store, journal, tmp_path) == (2, 0)
    assert len(stored) == 2 and not list(tmp_path.glob("*.gz"))
    assert json.loads(next(iter(stored.values())).splitlines()[0])["c"] == "a"
    rows = list(csv.DictReader(open(journal)))
    assert [r["points"] for r in rows] == ["5", "5"]
    assert run_requests("T", reqs, run, store, journal, tmp_path) == (0, 0)  # resumed: nothing to do again
    assert len(calls) == 2


def test_the_local_file_is_private_and_removed_when_its_upload_fails(tmp_path):
    """It holds the points of a real organisation: its owner alone reads it, and none is left behind."""
    reqs = [Request("o", ("a",), (), END - HOUR_US, END, 1, "000000")]
    (tmp_path / "o-000000.ndjson.gz").write_text("left by a stopped run")
    os.chmod(tmp_path / "o-000000.ndjson.gz", 0o644)
    modes = []

    def store(path, key):
        modes.append(os.stat(path).st_mode & 0o777)
        raise RuntimeError("Cellar refused the upload")

    assert run_requests("T", reqs, lambda s: json.dumps([[gts("a", "x", 1)]]), store, tmp_path / "j.csv",
                        tmp_path) == (0, 1)
    assert modes == [0o600] and not list(tmp_path.glob("*.gz"))


def test_the_size_cap_lets_a_planned_answer_through_and_cuts_one_far_beyond(monkeypatch):
    """A planned request (BUDGET_POINTS points) passes whole. A rate set ten times too low gives answers ten times
    larger: each one is cut at the cap, read from the Warp 10 shared by every customer, then halved."""
    import io
    import urllib.request
    monkeypatch.delenv("WARP10_URL", raising=False)
    sample = 10_000
    points = [[1_765_000_000_000_000 + i * 60_000_000, 100 * ((i * 7919) % 10_007) / 10_007] for i in range(sample)]
    answer = json.dumps([[{"c": "cpu.usage_idle", "l": {"app_id": "app_00000000-0000-0000-0000-000000000004"},
                           "a": {}, "la": 0, "v": points}]], separators=(",", ":"))
    planned = len(answer) * export.BUDGET_POINTS // sample
    assert planned < export.MAX_FETCH_BYTES < 10 * planned
    asked = []

    class Answer(io.BytesIO):
        def read(self, size=-1):
            asked.append(size)
            return super().read(size)

    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout: Answer(b"[]"))
    export.exec_with_timeout("script")
    assert asked == [export.MAX_FETCH_BYTES + 1]


def test_a_list_of_series_beyond_the_fetch_cap_is_read_whole(tmp_path, monkeypatch):
    """The list of the series (FIND) has its own, larger cap: a list of 65 MiB, which a FETCH answer could not be,
    is read in one request, without a split by class prefix."""
    import io
    import urllib.request
    monkeypatch.delenv("WARP10_URL", raising=False)
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path))
    monkeypatch.setattr(export, "cellar_env", lambda addon: {})
    monkeypatch.setattr(export, "cellar_client", lambda env: Cellar(["b"]))
    monkeypatch.setattr(inventory, "read_token", lambda org: "FAKETOKEN")
    big = b'[[["cpu","a"]' + b" " * (65 * 1024 * 1024) + b"]]"
    assert export.MAX_FETCH_BYTES < len(big) < export.MAX_FIND_BYTES
    sent = []

    def urlopen(req, timeout):
        if sent:  # a second request: the list was cut, then split by class prefix
            pytest.fail(f"request {len(sent) + 1} sent: {req.data.decode()[:80]}")
        sent.append(req.data.decode())
        return io.BytesIO(big)

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    with pytest.raises(inventory.LimitReached):
        export.exec_with_timeout("FETCH")  # a FETCH answer of that size is cut
    sent.clear()

    def requests(token, requests, run, store, journal, tmp):
        journal.write_text("request\n")
        return len(requests), 0

    monkeypatch.setattr(export, "run_requests", requests)
    assert export.main("cellar_0", "b", 1, 1_700_000_000, ["orga_a"], {"orga_a": "A"}) == 0
    assert len(sent) == 1 and "FIND" in sent[0]
    assert export.load_plan(tmp_path / "export_1h_1700000000" / "plan_orga_a.json")[0].classes == ("cpu",)


def test_timeout_splits_then_succeeds(tmp_path):
    reqs = [Request("o", ("a", "b"), (), END - HOUR_US, END, 2, "000000")]

    def run(script):
        if "\\Qa\\E|\\Qb\\E" in script:
            raise TimeoutError("The read operation timed out")
        return json.dumps([[gts("a", "x", 1)]])

    ok, failed = run_requests("SECRETTOKEN", reqs, run, lambda p, k: None, tmp_path / "j.csv", tmp_path)
    assert (ok, failed) == (2, 0)
    rows = list(csv.DictReader(open(tmp_path / "j.csv")))
    assert [r["status"] for r in rows] == ["split", "ok", "ok"]


def test_unsplittable_failure_is_logged_and_run_continues(tmp_path):
    reqs = [Request("o", ("a",), ("x",), END - 60_000_000, END, 1, "000000"),
            Request("o", ("b",), (), END - HOUR_US, END, 1, "000001")]

    def run(script):
        if "\\Qa\\E" in script:
            raise urllib.error.HTTPError("u", 500, "e", {"x-warp10-error-message": "boom SECRETTOKEN"}, None)
        return json.dumps([[]])

    ok, failed = run_requests("SECRETTOKEN", reqs, run, lambda p, k: None, tmp_path / "j.csv", tmp_path,
                              log=lambda *_: None)
    assert (ok, failed) == (1, 1)
    assert "SECRETTOKEN" not in (tmp_path / "j.csv").read_text()


def test_active_pairs_splits_on_limit():
    from test_inventory import LIMIT_FIND

    def run(script):
        if "'~.*'" in script:
            raise urllib.error.HTTPError("u", 500, "e", {"x-warp10-error-message": LIMIT_FIND}, None)
        if "\\Qc\\E.*" in script:
            return json.dumps([[["cpu", "a"]]])
        return json.dumps([[]])

    assert export.active_pairs("T", run, END, log=lambda *_: None) == ([["cpu", "a"]], [])


def test_batches_are_capped_in_classes():
    pairs = [[f"c{i:04d}", "a"] for i in range(250)]
    reqs = plan("o", pairs, END - HOUR_US, END, budget=10**9)
    assert [len(r.classes) for r in reqs] == [100, 100, 50]


def test_activity_filter_keeps_a_one_day_margin():
    s = fetch_script("T", Request("o", ("a",), (), END - HOUR_US, END, 1))
    assert f"'active.after' {END - HOUR_US} 1 d -" in s


def test_active_pairs_splits_on_timeout_and_sets_aside_failing_prefix():
    def run(script):
        if "'~.*'" in script:
            raise TimeoutError("The read operation timed out")
        if "\\Qc\\E.*" in script:
            return json.dumps([[["cpu", "a"]]])
        if "\\Qd\\E.*" in script:
            raise urllib.error.HTTPError("u", 500, "e", {"x-warp10-error-message": "boom TOKEN"}, None)
        return json.dumps([[]])

    pairs, missed = export.active_pairs("TOKEN", run, END, log=lambda *_: None)
    assert pairs == [["cpu", "a"]]
    assert [p for p, _ in missed] == ["d"] and "TOKEN" not in missed[0][1]


def test_plan_round_trip(tmp_path):
    reqs = plan("o", [["a", "x"], ["b", None], ["big", "y"]] + [["big", f"z{i}"] for i in range(20)],
                END - HOUR_US, END, budget=600)
    export.save_plan(reqs, tmp_path / "plan.json")
    assert export.load_plan(tmp_path / "plan.json") == reqs
    assert [r.ident for r in export.load_plan(tmp_path / "plan.json")] == [r.ident for r in reqs]


def test_resume_replays_only_missing_halves():
    r = Request("o", ("a", "b", "c", "d"), (), END - HOUR_US, END, 4, "000007")
    done = {("o", "000007a")}  # first half succeeded, second one failed
    todo = export.pending([r], done)
    assert [x.ident for x in todo] == ["000007b"] and todo[0].classes == ("c", "d")
    done = {("o", "000007aa"), ("o", "000007b")}
    assert [x.ident for x in export.pending([r], done)] == ["000007ab"]
    assert export.pending([r], {("o", "000007")}) == []
    assert export.pending([r], {("other", "000007a")}) == [r]


def test_network_outage_waits_then_succeeds(tmp_path, monkeypatch):
    monkeypatch.setattr(export, "NETWORK_WAIT", 0)
    reqs = [Request("o", ("a",), (), END - HOUR_US, END, 1, "000000")]
    attempts = []

    def run(script):
        attempts.append(1)
        if len(attempts) <= 3:
            raise urllib.error.URLError("[Errno 8] nodename nor servname provided, or not known")
        return json.dumps([[gts("a", "x", 2)]])

    ok, failed = run_requests("T", reqs, run, lambda p, k: None, tmp_path / "j.csv", tmp_path,
                              log=lambda *_: None)
    assert (ok, failed, len(attempts)) == (1, 0, 4)
    rows = list(csv.DictReader(open(tmp_path / "j.csv")))
    assert [r["status"] for r in rows] == ["ok"]


def test_network_outage_gives_up_after_max_waits(tmp_path, monkeypatch):
    monkeypatch.setattr(export, "NETWORK_WAIT", 0)
    monkeypatch.setattr(export, "NETWORK_MAX_WAITS", 2)
    reqs = [Request("o", ("a",), (), END - HOUR_US, END, 1, "000000")]

    def run(script):
        raise urllib.error.URLError("[Errno 8] nodename nor servname provided, or not known")

    assert run_requests("T", reqs, run, lambda p, k: None, tmp_path / "j.csv", tmp_path,
                        log=lambda *_: None) == (0, 1)


def test_listing_is_anchored_to_the_window_not_to_now():
    s = active_find_script("T", "~.*", END - HOUR_US)
    assert f"'active.after' {END - HOUR_US} 1 d -" in s and "NOW" not in s


def test_covers_handles_all_apps_listed_apps_and_no_app():
    assert export.covers(Request("o", ("a",), (), 0, 1, 1), "a", "x")
    assert export.covers(Request("o", ("a",), ("x",), 0, 1, 1), "a", "x")
    assert not export.covers(Request("o", ("a",), ("x",), 0, 1, 1), "a", "y")
    assert export.covers(Request("o", ("a",), ("",), 0, 1, 1), "a", None)
    assert not export.covers(Request("o", ("a",), ("x",), 0, 1, 1), "a", None)
    assert not export.covers(Request("o", ("a",), (), 0, 1, 1), "b", "x")


def test_complement_fetches_only_missing_pairs():
    existing = [Request("o", ("a", "b"), (), END - HOUR_US, END, 2, "000000"),
                Request("o", ("big",), ("x",), END - HOUR_US, END, 1, "000001")]
    pairs = [["a", "new"], ["big", "x"], ["big", "gone"], ["big", None], ["lost", "z"]]
    reqs = export.complement_plan("o", pairs, existing, END - HOUR_US, END)
    got = {(c, a) for c, a in [["big", "gone"], ["big", None], ["lost", "z"]]
           if any(export.covers(r, c, a) for r in reqs)}
    assert got == {("big", "gone"), ("big", None), ("lost", "z")}
    assert not any(export.covers(r, "a", "new") for r in reqs)
    assert all(r.ident.startswith("c") for r in reqs)
    assert export.complement_plan("o", [["a", "x"]], existing, END - HOUR_US, END) == []


MAXOPS = "Operation count (5000007) exceeded maximum of 5000000."


def maxops_error():
    return urllib.error.HTTPError("u", 500, "e", {"x-warp10-error-message": MAXOPS}, None)


def test_operation_limit_splits_deeper_than_timeouts():
    def run(script):
        if any(f"'~\\Q{x}\\E.*'" in script for x in ("p", "pr", "pro", "proc")):
            raise maxops_error()  # 4 letters: beyond MAX_PREFIX, still split
        if "'~\\Qprocs\\E.*'" in script:
            return json.dumps([[["procs", "a"], ["procs.total", "a"]]])
        return json.dumps([[]])

    pairs, missed = export.active_pairs("T", run, END, log=lambda *_: None, root="p")
    assert sorted(pairs) == [["procs", "a"], ["procs.total", "a"]] and missed == []


def test_operation_limit_at_five_letters_splits_by_app_id():
    def run(script):
        if "'labels' { }" in script:
            raise maxops_error()  # no list by class alone passes
        if "'app_id' '~\\Qa\\E.*'" in script:
            raise maxops_error()  # "a" too large: split in turn
        if "'app_id' '~\\Qap\\E.*'" in script:
            return json.dumps([[["prome.x", "app_1"]]])
        if "'app_id' '~^$'" in script:
            return json.dumps([[["prome.x", None]]])
        if "'app_id' '~\\Qp\\E.*'" in script:
            return json.dumps([[["prome.y", "postgresql_1"]]])
        return json.dumps([[]])

    pairs, missed = export.active_pairs("T", run, END, log=lambda *_: None, root="prome")
    assert sorted(pairs, key=str) == sorted([["prome.x", "app_1"], ["prome.x", None],
                                             ["prome.y", "postgresql_1"]], key=str)
    assert missed == []


def test_app_id_split_stops_at_max_depth(monkeypatch):
    monkeypatch.setattr(export, "MAX_APP_PREFIX", 1)

    def run(script):
        if "'~^$'" in script or "[^" in script or "\\E'" in script:
            return json.dumps([[]])  # without app_id, rest, exact value: small
        raise maxops_error()

    _, missed = export.active_pairs("T", run, END, log=lambda *_: None, root="prome")
    assert len(missed) == 65 and all(m.startswith("prome app_id ") and len(m) == 14 for m, _ in missed)


def test_app_selector_is_in_the_labels():
    s = active_find_script("T", "~\\Qprome\\E.*", END, "~\\Qa\\E.*")
    assert "'labels' { 'app_id' '~\\Qa\\E.*' }" in s
    assert "'labels' { }" in active_find_script("T", "~.*", END)


def test_split_also_lists_the_class_equal_to_the_prefix():
    def run(script):
        if "'~.*'" in script or "'~\\Qc\\E.*'" in script:
            raise maxops_error()  # "c" is split: the class "c" alone must stay listed
        if "'~\\Qc\\E'" in script:
            return json.dumps([[["c", "a"]]])
        return json.dumps([[]])

    assert export.active_pairs("T", run, END, log=lambda *_: None)[0] == [["c", "a"]]


def test_listing_can_start_from_a_prefix():
    seen = []

    def run(script):
        seen.append(script)
        return json.dumps([[]])

    export.active_pairs("T", run, END, root="pro")
    assert "'class' '~\\Qpro\\E.*'" in seen[0] and len(seen) == 1


def test_the_cellar_credentials_are_read_from_the_command_line_tool_only():
    class Done:
        stdout = 'CELLAR_ADDON_HOST="cellar.example"\nCELLAR_ADDON_KEY_ID="ABC"\nline without value\n'

    asked = []
    env = export.cellar_env("addon_00000000-0000-0000-0000-000000000000",
                            run=lambda command, **kw: asked.append((command, kw)) or Done())
    assert env == {"CELLAR_ADDON_HOST": "cellar.example", "CELLAR_ADDON_KEY_ID": "ABC"}
    assert asked[0][0] == ["clever", "addon", "env", "addon_00000000-0000-0000-0000-000000000000"]
    # captured, never shown, and bounded
    assert asked[0][1]["capture_output"] is True and asked[0][1]["timeout"]


def test_export_folder_is_a_setting_with_a_default_in_the_repository(tmp_path):
    default = export.export_dir({})
    assert default.name == "metrics-export" and default.parent.name == "work"
    assert (default.parents[1] / "scripts" / "verify.sh").is_file()  # the root of the repository
    assert export.export_dir({"EXPORT_DIR": str(tmp_path)}) == tmp_path
    assert export.export_dir({"EXPORT_DIR": "  "}) == default


def test_export_reads_nothing_from_another_repository():
    from pathlib import Path
    text = Path(export.__file__).read_text()
    assert "sys.path.insert" not in text and "import cellar_upload" not in text


class Cellar:
    def __init__(self, buckets=()):
        self.buckets, self.created, self.uploaded = list(buckets), [], []

    def list_buckets(self):
        return {"Buckets": [{"Name": b} for b in self.buckets]}

    def create_bucket(self, Bucket):
        self.created.append(Bucket)

    def upload_file(self, path, bucket, key):
        self.uploaded.append((bucket, key))


def test_the_bucket_is_created_when_missing():
    s3 = Cellar(["other"])
    export.ensure_bucket(s3, "metrics")
    assert s3.created == ["metrics"]
    s3 = Cellar(["metrics"])
    export.ensure_bucket(s3, "metrics")
    assert s3.created == []


def test_failed_requests_make_the_export_end_in_failure(tmp_path, monkeypatch):
    """A failed request, or a prefix set aside, is noted without stopping the extraction, and the exit code says that
    points are missing in the Cellar."""
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path))
    monkeypatch.setattr(export, "cellar_env", lambda addon: {})
    cellar = Cellar(["b"])
    monkeypatch.setattr(export, "cellar_client", lambda env: cellar)
    monkeypatch.setattr(inventory, "read_token", lambda org: "FAKETOKEN")
    outcome = {"missed": [], "failed": 0}
    monkeypatch.setattr(export, "active_pairs",
                        lambda token, run, start_us, root="", apps=None: ([["cpu", "a"]], outcome["missed"]))

    def requests(token, requests, run, store, journal, tmp):
        journal.write_text("request\n")
        return len(requests), outcome["failed"]

    monkeypatch.setattr(export, "run_requests", requests)
    assert export.main("addon", "b", 1, 1_700_000_000, ["orga_a"], {"orga_a": "A"}) == 0
    assert cellar.uploaded == [("b", "raw-metrics/1h-1700000000/journal.csv")]
    outcome["failed"] = 1
    assert export.main("addon", "b", 1, 1_700_000_000, ["orga_a"], {"orga_a": "A"}) == 1
    # a prefix set aside when the plan was made: the plan resumed later does not hold it, it is missing
    (tmp_path / "export_1h_1700000000" / "plan_orga_a.json").unlink()
    outcome["failed"], outcome["missed"] = 0, [("p", "timed out")]
    assert export.main("addon", "b", 1, 1_700_000_000, ["orga_a"], {"orga_a": "A"}) == 1
    # resumed, the plan does not read the list of the series again: the prefix set aside is still missing, and said
    outcome["missed"] = []
    assert export.main("addon", "b", 1, 1_700_000_000, ["orga_a"], {"orga_a": "A"}) == 1


def test_a_list_of_applications_keys_its_own_plan_and_folder(tmp_path, monkeypatch):
    """Two extractions of the same organisation, whole then for a list, never share a plan, a journal entry or a
    folder of the Cellar."""
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path))
    monkeypatch.setattr(export, "cellar_env", lambda addon: {})
    cellar = Cellar(["b"])
    monkeypatch.setattr(export, "cellar_client", lambda env: cellar)
    monkeypatch.setattr(inventory, "read_token", lambda org: "FAKETOKEN")
    asked = []
    monkeypatch.setattr(export, "active_pairs",
                        lambda token, run, start_us, root="", apps=None: asked.append(apps) or ([["cpu", "app_1"]], []))
    stored = []

    def requests(token, requests, run, store, journal, tmp):
        journal.write_text("request\n")
        for r in requests:
            store(journal, f"{r.org}/{r.ident}.ndjson.gz")
            stored.append(r)
        return len(requests), 0

    monkeypatch.setattr(export, "run_requests", requests)
    assert export.main("addon", "b", 1, 1_700_000_000, ["orga_a"], {"orga_a": "A"}) == 0
    assert export.main("addon", "b", 1, 1_700_000_000, ["orga_a"], {"orga_a": "A"},
                       apps={"orga_a": ["app_1"]}) == 0
    scope = inventory.scope_key("orga_a", ["app_1"])
    assert asked == [[], ["app_1"]]
    assert (tmp_path / "export_1h_1700000000" / "plan_orga_a.json").exists()
    assert (tmp_path / "export_1h_1700000000" / f"plan_{scope}.json").exists()
    keys = [k for _, k in cellar.uploaded if k.endswith(".ndjson.gz")]
    assert keys == ["raw-metrics/1h-1700000000/orga_a/000000.ndjson.gz",
                    f"raw-metrics/1h-1700000000/{scope}/000000.ndjson.gz"]
    assert stored[0].apps == () and stored[1].apps == ("app_1",)


def test_the_cellar_client_retries_by_itself(monkeypatch):
    """The Cellar sometimes answers 503 for a short while: the client retries, 10 attempts at most, in adaptive mode.
    The step of this folder does not install boto3: the client is built by a test boto3, which keeps its settings."""
    import sys
    import types
    made = {}
    fake_boto3 = types.ModuleType("boto3")
    fake_boto3.client = lambda *args, **kwargs: made.update(kwargs) or "client"
    fake_config = types.ModuleType("botocore.config")
    fake_config.Config = lambda **kwargs: kwargs
    monkeypatch.setitem(sys.modules, "boto3", fake_boto3)
    monkeypatch.setitem(sys.modules, "botocore", types.ModuleType("botocore"))
    monkeypatch.setitem(sys.modules, "botocore.config", fake_config)
    env = {"CELLAR_ADDON_HOST": "x", "CELLAR_ADDON_KEY_ID": "x", "CELLAR_ADDON_KEY_SECRET": "x"}
    assert export.cellar_client(env) == "client"
    assert made["config"]["retries"] == {"max_attempts": 10, "mode": "adaptive"}


def test_a_request_for_whole_classes_keeps_to_the_list_of_applications():
    reqs = plan("o", [["cpu", "app_1"], ["mem", "app_2"]], END - HOUR_US, END, apps=("app_1", "app_2"))
    assert [(r.classes, r.apps) for r in reqs] == [(("cpu", "mem"), ("app_1", "app_2"))]
    assert "'app_id' '~(\\Qapp_1\\E|\\Qapp_2\\E)'" in fetch_script("T", reqs[0])


def test_the_listing_keeps_to_the_list_of_applications():
    seen = []

    def run(script):
        seen.append(script)
        return json.dumps([[]])

    export.active_pairs("T", run, END, apps=["app_1", "app_2"])
    assert "'labels' { 'app_id' '~(\\Qapp_1\\E|\\Qapp_2\\E)' }" in seen[0]


def test_with_a_list_the_split_halves_the_list_never_an_app_id_prefix(monkeypatch):
    """An app_id prefix would reach applications outside the list: the list is halved, one pause before each
    request."""
    pauses = []
    monkeypatch.setattr(export.time, "sleep", lambda s: pauses.append(s))
    apps = ["app_1", "app_2", "app_3"]
    too_large = {"~.*"} | {f"~\\Q{'prome'[:n]}\\E.*" for n in range(1, 5)}
    calls = []

    def run(script):
        calls.append(script)
        cls = re.search(r"'class' '([^']*)'", script).group(1)
        app = re.search(r"'app_id' '([^']*)'", script).group(1)
        assert app.startswith("~(")  # always the list, or a part of it
        if cls in too_large:
            raise maxops_error()
        if cls == "~\\Qprome\\E.*":
            if app == any_of(["app_1"]):
                return json.dumps([[["prome.x", "app_1"]]])
            if app == any_of(["app_2"]):
                return json.dumps([[["prome.y", "app_2"]]])
            raise maxops_error()  # the whole list, and app_3 alone, are still too large
        return json.dumps([[]])

    pairs, missed = export.active_pairs("T", run, END, log=lambda *_: None, root="prome", apps=apps)
    assert sorted(pairs) == [["prome.x", "app_1"], ["prome.y", "app_2"]]
    assert [m for m, _ in missed] == ["prome app_id app_3"]
    assert len(pauses) == len(calls) - 1  # one pause between two requests, never two requests for one pause


def test_the_rest_of_a_prefix_is_never_split_by_prefix():
    def run(script):
        if "[^" in script:
            raise TimeoutError("The read operation timed out")
        if "'~.*'" in script:
            raise maxops_error()
        return json.dumps([[]])

    pairs, missed = export.active_pairs("T", run, END, log=lambda *_: None)
    assert pairs == [] and [m for m, _ in missed] == ["(rest)"]


def test_a_class_equal_to_its_prefix_and_too_large_goes_to_the_application_split():
    """A class exactly equal to a prefix goes to the split by app_id, never to a split by prefix that would list the
    same class again without end: the listing ends."""
    calls = []

    def run(script):
        calls.append(script)
        assert len(calls) < 500, "the listing does not end"
        if "'labels' { 'app_id'" in script:
            # the app_id prefix "a" holds the one application of "c"
            return json.dumps([[["c", "app_1"]]]) if "'app_id' '~\\Qa\\E.*'" in script else json.dumps([[]])
        if "'~.*'" in script or "'~\\Qc\\E.*'" in script or "'~\\Qc\\E'" in script:
            raise maxops_error()  # "c" and the class "c" alone are too large without an app_id selector
        return json.dumps([[]])

    pairs, missed = export.active_pairs("T", run, END, log=lambda *_: None)
    assert pairs == [["c", "app_1"]] and missed == []
