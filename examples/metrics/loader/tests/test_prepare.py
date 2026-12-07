"""Tests of the preparation of the raw extraction (prepare.py)."""
import os
import subprocess
import sys

import pytest

import common
import prepare

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_merge_joins_a_series_split_over_lines_sorted_and_without_duplicates():
    lines = [
        '{"c":"cpu","l":{"b":"2","a":"1"},"a":{},"v":[[30,3.0],[10,1.0],[10,1.0],[20,null]]}',
        '{"c":"cpu","l":{"a":"1","b":"2"},"a":{},"v":[[20,2.0],[40,NaN],[50,"x"]]}',
        '{"c":"mem","l":{},"a":{},"v":[[5,true]]}',
        "",
    ]
    series, stats = prepare.merge(lines)
    assert [s["c"] for s in series] == ["cpu", "mem"]
    assert series[0]["v"] == [[10, 1.0], [20, 2.0], [30, 3.0], [50, "x"]]
    assert series[1]["v"] == [[5, True]]
    assert stats == {"lines": 3, "points_read": 8, "skipped": 2, "series": 2, "points": 5}


def test_last_value_wins_for_a_repeated_instant():
    series, _ = prepare.merge(['{"c":"a","l":{},"v":[[1,1.0]]}', '{"c":"a","l":{},"v":[[1,9.0]]}'])
    assert series[0]["v"] == [[1, 9.0]]


def test_key_matches_greycat_and_part_is_stable():
    assert prepare.key("cpu", {"b": "2", "a": "1"}) == "cpu{a=1,b=2}"
    p = prepare.part_of("cpu{a=1,b=2}", 256)
    assert 0 <= p < 256 and p == prepare.part_of("cpu{a=1,b=2}", 256)


def test_kept_drops_what_greycat_ignores():
    assert [prepare.kept(v) for v in (None, float("nan"), float("inf"), 0.0, False, "t", {})] == \
        [False, False, False, True, True, True, False]


def test_the_bucket_and_the_folders_are_required_before_any_work(monkeypatch, tmp_path):
    called = []
    monkeypatch.setattr(common, "s3_client", lambda: called.append("s3"))
    monkeypatch.setenv("WORK_DIR", str(tmp_path))
    full = {"CELLAR_BUCKET": "my-bucket", "SOURCE_PREFIX": "raw/", "PREPARE_PREFIX": "series/"}
    for missing in full:
        for name, value in full.items():
            monkeypatch.setenv(name, value)
        monkeypatch.delenv(missing)
        with pytest.raises(SystemExit, match=f"{missing} is required"):
            prepare.main()
    assert called == []
    assert not (tmp_path / "prepare").exists()


def test_a_part_count_badly_written_stops_the_preparation_at_once():
    """A part count badly written stops the preparation with its name: PARTS=-1 would make no part and end in success,
    PARTS=0 would divide by zero."""
    for value in ("0", "-1", "many"):
        env = {**os.environ, "PARTS": value}
        done = subprocess.run([sys.executable, "-c", "import prepare"], capture_output=True, text=True, env=env,
                              cwd=HERE, timeout=20)
        assert done.returncode != 0 and "PARTS" in done.stderr and "Traceback" not in done.stderr, done.stderr


def test_an_empty_source_stops_the_preparation(monkeypatch, tmp_path):
    """A SOURCE_PREFIX without a file (badly written) stops the preparation, rather than giving a manifest of zeros."""

    class Empty:
        def get_paginator(self, name):
            class Pages:
                def paginate(self, Bucket, Prefix):
                    return [{}]
            return Pages()

    monkeypatch.setattr(common, "s3_client", lambda: Empty())
    for name, value in {"WORK_DIR": str(tmp_path), "CELLAR_BUCKET": "b", "SOURCE_PREFIX": "raw/",
                        "PREPARE_PREFIX": "series/"}.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(SystemExit, match="raw/"):
        prepare.main()
