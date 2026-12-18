import json
import re
import urllib.error

import pytest

import active
import inventory
from active import active_script, count_active
from test_inventory import LIMIT_FIND, to_python_regex


@pytest.fixture(autouse=True)
def no_pause(monkeypatch):
    monkeypatch.setattr(inventory, "PAUSE_SECONDS", 0)


def fake(series, max_find):
    def run(script):
        sel = re.search(r"'class' '([^']*)'", script).group(1)
        assert "FIND SIZE" in script and "FETCH" not in script
        n = sum(1 for c in series if re.fullmatch(to_python_regex(sel), c))
        if n > max_find:
            raise urllib.error.HTTPError("u", 500, "e", {"x-warp10-error-message": LIMIT_FIND}, None)
        return json.dumps([n])
    return run


def test_active_script_uses_activity_filter():
    assert "'active.after' NOW 1 d -" in active_script("T", "~.*", "1 d")
    assert "'labels' {}" in active_script("T", "~.*", "1 d")


def test_active_script_keeps_to_a_list_of_applications():
    assert "'labels' { 'app_id' '~(\\Qapp_1\\E|\\Qapp_2\\E)' }" in active_script("T", "~.*", "1 d", ["app_1", "app_2"])


def test_small_org_one_query():
    assert count_active("T", fake(["a", "b"], 10), log=lambda *_: None) == (2, [])


def test_big_org_split_by_first_letter():
    series = ["a1", "a2", "b1"] + ["p%d" % i for i in range(5)] + ["#x"]
    n, missed = count_active("T", fake(series, 4), log=lambda *_: None)
    assert n == 4 and missed == ["p"]


def test_an_organisation_in_error_makes_the_count_end_in_failure(tmp_path, monkeypatch):
    """An organisation that fails is noted in the file without stopping the others, and the exit code says that the
    count is not whole."""
    monkeypatch.setattr(inventory, "read_token", lambda org: "FAKETOKEN")

    def count(token, run, since, apps=None):
        if count.calls:
            raise urllib.error.URLError("cut")
        count.calls += 1
        return 5, []

    count.calls = 0
    monkeypatch.setattr(active, "count_active", count)
    out = tmp_path / "active.csv"
    assert active.main(out, {"orga_a": "A", "orga_b": "B"}) == 1
    assert "cut" in out.read_text()
    seen = []
    monkeypatch.setattr(active, "count_active", lambda token, run, since, apps=None: seen.append(apps) or (5, []))
    assert active.main(out, {"orga_a": "A"}, apps={"orga_a": ["app_1"]}) == 0
    assert seen == [["app_1"]]
    # a prefix not counted (more than a million series): the count is incomplete
    monkeypatch.setattr(active, "count_active", lambda token, run, since, apps=None: (5, ["p"]))
    assert active.main(out, {"orga_a": "A"}) == 1


def test_the_folder_of_the_file_exists_before_the_first_request(tmp_path, monkeypatch):
    """A missing folder would fail the run at its end, after every request."""
    monkeypatch.setattr(inventory, "read_token", lambda org: "FAKETOKEN")
    out = tmp_path / "work" / "count" / "active.csv"
    seen = []
    monkeypatch.setattr(active, "count_active",
                        lambda token, run, since, apps=None: seen.append(out.parent.is_dir()) or (5, []))
    assert active.main(out, {"orga_a": "A"}) == 0
    assert seen == [True] and "orga_a,A,5" in out.read_text()


def test_the_scripts_without_their_arguments_stop_with_the_usage():
    """Without arguments, the scripts would exit on a traceback (IndexError, ValueError), after reading the
    configuration."""
    import os
    import subprocess
    import sys
    here = os.path.dirname(os.path.abspath(__file__))
    for script in ("active.py", "export.py", "inventory.py", "rate.py"):
        done = subprocess.run([sys.executable, os.path.join(here, script)], capture_output=True, text=True, cwd=here,
                              timeout=20)
        assert done.returncode != 0 and "Usage" in done.stderr and "Traceback" not in done.stderr, (script, done.stderr)
