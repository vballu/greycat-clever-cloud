import json
import re
import shutil
import subprocess
import urllib.error

import pytest

import inventory
from inventory import (DEFAULT_WARP10_URL, EXAMPLE_PATH, ConfigError, child_selectors, class_selector, find_pairs,
                       find_script, load_config, parse_exec_response, summarise)


@pytest.fixture(autouse=True)
def no_pause(monkeypatch):
    monkeypatch.setattr(inventory, "PAUSE_SECONDS", 0)


# --- Local file of the organisations ----------------------------------------

def test_example_config_is_read():
    orgs, skip, apps, rates = load_config(EXAMPLE_PATH)
    assert rates and set(rates) <= set(orgs) and all(v > 0 for v in rates.values())
    assert orgs
    assert all(o.startswith(("orga_00000000-", "user_00000000-")) for o in orgs)
    assert all(set(o.split("_", 1)[1]) <= set("0123456789-") for o in orgs)  # fake identifiers
    assert skip and set(skip) <= set(orgs)
    assert apps and set(apps) <= set(orgs) and all(a.startswith("app_00000000-") for v in apps.values() for a in v)


def test_missing_config_says_where_and_how(tmp_path):
    with pytest.raises(ConfigError) as e:
        load_config(tmp_path / "organisations.toml")
    msg = str(e.value)
    assert str(tmp_path / "organisations.toml") in msg
    assert str(EXAMPLE_PATH) in msg
    assert "[organisations]" in msg


@pytest.mark.parametrize("text", [
    "[organisations\n",                                   # invalid TOML
    "title = 'nothing'\n",                                # table missing
    "[organisations]\n",                                  # empty table
    "[organisations]\n'anything' = 'Name'\n",             # unknown identifier
    "[organisations]\n'orga_0000' = 3\n",                 # name that is not a text
    "[organisations]\n'orga_0000' = 'Name'\n[ignore]\n'orga_0000' = 'p'\n",  # ignore badly formed
    "[organisations]\n'orga_0000' = 'Name'\n[applications]\n'orga_0000' = []\n",  # empty list
    "[organisations]\n'orga_0000' = 'Name'\n[applications]\n'orga_0000' = ['nothing']\n",  # not an application
    "[organisations]\n'orga_0000' = 'Name'\n[applications]\n'orga_1111' = ['app_1']\n",  # unknown organisation
    "[organisations]\n'orga_0000' = 'Name'\n[points_per_series_hour]\n'orga_0000' = 0\n",  # not above 0
    "[organisations]\n'orga_0000' = 'Name'\n[points_per_series_hour]\n'orga_0000' = '5'\n",  # not a number
    "[organisations]\n'orga_0000' = 'Name'\n[points_per_series_hour]\n'orga_0000' = true\n",  # not a number
    "[organisations]\n'orga_0000' = 'Name'\n[points_per_series_hour]\n'orga_0000' = inf\n",  # not finite
    "[organisations]\n'orga_0000' = 'Name'\n[points_per_series_hour]\n'orga_0000' = nan\n",  # not a number
    "points_per_series_hour = 5\n[organisations]\n'orga_0000' = 'Name'\n",  # not a table
    "[organisations]\n'orga_0000' = 'Name'\n[points_per_series_hour]\n'orga_0000' = 3601\n",  # beyond one a second
    "[organisations]\n'orga_0000' = 'Name'\n[points_per_series_hour]\n'orga_0000' = 1" + "0" * 400 + "\n",  # huge
    "[organisations]\n'orga_0000' = 'Name'\n[points_per_series_hour]\n'orga_1111' = 5\n",  # unknown organisation
])
def test_malformed_config_is_refused(tmp_path, text):
    path = tmp_path / "organisations.toml"
    path.write_text(text)
    with pytest.raises(ConfigError) as e:
        load_config(path)
    assert str(path) in str(e.value)


def test_copied_example_works_as_local_file(tmp_path):
    path = tmp_path / "organisations.toml"
    shutil.copy(EXAMPLE_PATH, path)
    assert load_config(path) == load_config(EXAMPLE_PATH)


def test_an_organisation_without_a_list_is_read_whole(tmp_path):
    path = tmp_path / "organisations.toml"
    path.write_text("[organisations]\n'orga_0000' = 'A'\n'orga_1111' = 'B'\n"
                    "[applications]\n'orga_1111' = ['app_2', 'app_1', 'app_2']\n")
    _, _, apps, rates = load_config(path)
    assert apps == {"orga_1111": ["app_1", "app_2"]}
    assert rates == {}


def test_the_scope_key_names_the_organisation_and_its_list():
    assert inventory.scope_key("orga_0000") == "orga_0000"
    assert inventory.scope_key("orga_0000", []) == "orga_0000"
    key = inventory.scope_key("orga_0000", ["app_2", "app_1"])
    assert key == inventory.scope_key("orga_0000", ["app_1", "app_2"])
    assert re.fullmatch(r"orga_0000-[0-9a-f]{12}", key)
    assert key != inventory.scope_key("orga_0000", ["app_1"])


def test_find_script_reads_no_values():
    script = find_script("TOKEN")
    assert "FIND" in script
    assert "FETCH" not in script


def test_parse_and_summarise():
    body = json.dumps([[["cpu.usage_idle", "app_a"], ["cpu.usage_idle", "app_b"],
                        ["mem.used", "app_a"], ["disk.free", None]]])
    s = summarise(parse_exec_response(body))
    assert s["series"] == 4
    assert s["apps"] == 2
    assert s["classes"]["cpu.usage_idle"] == 2


def test_empty_stack():
    assert parse_exec_response("[]") == []


# --- Read token ----------------------------------------------------------------

def test_the_read_token_is_asked_to_the_v4_api_through_clever_tools():
    asked = []

    class Done:
        stdout = '{"token": "FAKETOKEN", "expirationDate": "x"}'

    assert inventory.read_token("orga_0000", run=lambda command, **kw: asked.append((command, kw)) or Done()) == "FAKETOKEN"
    command, kw = asked[0]
    assert command[:2] == ["clever", "curl"]
    assert command[-1] == "https://api.clever-cloud.com/v4/stats/organisations/orga_0000/tokens/read"
    assert command[command.index("-X") + 1] == "POST"
    assert command[command.index("-d") + 1] == '{"ttl":"P1D"}'
    assert "Content-Type: application/json" in command
    # captured, never shown, and bounded
    assert kw["capture_output"] is True and kw["check"] is True and kw["timeout"]


@pytest.mark.parametrize("body", ["", "not json", "[]", '{"error": "denied"}', '{"token": ""}', '{"token": 3}'])
def test_an_answer_without_a_token_stops_with_a_clear_message(body):
    with pytest.raises(ConfigError, match="no read token"):
        inventory.parse_token(body)


def test_a_failed_call_of_clever_tools_goes_up():
    def run(command, **kw):
        raise subprocess.CalledProcessError(1, command)

    with pytest.raises(subprocess.CalledProcessError):
        inventory.read_token("orga_0000", run=run)


# --- Split by class prefix ------------------------------------------------------

def to_python_regex(selector):
    """Converts a Warp 10 selector '~...' (with \\Q...\\E) into a Python regex."""
    body = selector[1:]
    return re.sub(r"\\Q(.*?)\\E", lambda m: re.escape(m.group(1)), body)


LIMIT_OPS = "Operation count (5000009) exceeded maximum of 5000000."
LIMIT_FIND = "FIND exceeded limit of 1000000 Geo Time Series, current count is 1000001."


def fake_warp10(series, max_per_call, max_find=10**9):
    """Simulates FIND, FINDSETS and SIZE with the two limits of Warp 10.

    `series`: [class, app_id]; max_per_call imitates the operations of LMAP, max_find the limit of series of a FIND
    (which also hits FINDSETS and SIZE).
    """
    calls = []

    def fail(msg):
        raise urllib.error.HTTPError("url", 500, "err", {"x-warp10-error-message": msg}, None)

    def run(script):
        m = re.search(r"\[ '[^']*' '([^']*)' \{(.*?)\} \] (FINDSETS|FIND)( SIZE)?", script)
        selector, labels, verb, size = m.groups()
        assert "AUTHENTICATE" not in script
        calls.append(selector)
        rx = re.compile(to_python_regex(selector))
        app = re.search(r"'app_id' '([^']*)'", labels)
        arx = re.compile(to_python_regex(app.group(1))) if app else None
        hits = [[c, a] for c, a in series
                if rx.fullmatch(c) and (arx is None or (a is not None and arx.fullmatch(a)))]
        if len(hits) > max_find:
            fail(LIMIT_FIND)
        if verb == "FINDSETS":
            apps = sorted({a for _, a in hits if a is not None})
            return json.dumps([[sorted({c for c, _ in hits}), apps or None]])
        if size:
            return json.dumps([len(hits)])
        if len(hits) > max_per_call:
            fail(LIMIT_OPS)
        return json.dumps([hits])

    return run, calls


SERIES = (
    [[f"cpu.usage_{i}", "app_a"] for i in range(30)]
    + [[f"cgroup.mem.{i}", "app_b"] for i in range(30)]
    + [["cpu", "app_c"], ["disk.free", "app_a"], ["Jvm.Heap", "app_d"], ["#odd", "app_e"]]
)


def test_no_split_when_under_limit():
    run, calls = fake_warp10(SERIES, 1000)
    assert sorted(find_pairs("T", run, log=lambda *_: None)) == sorted(SERIES)
    assert calls == ["~.*"]


def test_split_finds_every_series_once():
    run, calls = fake_warp10(SERIES, 10)
    pairs = find_pairs("T", run, log=lambda *_: None)
    assert sorted(pairs) == sorted(SERIES)  # neither loss nor duplicate
    assert len(calls) > 1


def test_a_list_of_applications_reads_only_those():
    run, _ = fake_warp10(SERIES + [["cpu", None]], 10)
    pairs = find_pairs("T", run, log=lambda *_: None, apps=["app_a", "app_c"])
    assert sorted(pairs) == sorted(p for p in SERIES if p[1] in ("app_a", "app_c"))


def test_children_are_disjoint_and_cover_all():
    names = ["cpu", "cpu.x", "cpuZ", "cpu-1", "cpu#", "cp"]
    for name in names:
        matches = [s for _, s in child_selectors("cp")
                   if re.fullmatch(to_python_regex(s), name)]
        expected = 0 if name == "cp" else 1
        assert len(matches) == expected, (name, matches)


def test_class_selector_root():
    assert class_selector("") == "~.*"


def test_split_root_skips_global_query():
    run, calls = fake_warp10(SERIES, 1000)
    pairs = find_pairs("T", run, log=lambda *_: None, split_root=True)
    assert sorted(pairs) == sorted(SERIES)
    assert calls.count("~.*") <= 1  # FINDSETS only, never the whole FIND


def test_network_retry_then_success():
    attempts = []

    def flaky(script):
        attempts.append(1)
        if len(attempts) < 3:
            raise urllib.error.URLError("nodename nor servname provided")
        return "[[]]"

    assert inventory.with_network_retry(flaky, wait=0)("x") == "[[]]"
    assert len(attempts) == 3


def test_http_error_is_not_retried():
    attempts = []

    def failing(script):
        attempts.append(1)
        raise urllib.error.HTTPError("u", 500, "e", {}, None)

    with pytest.raises(urllib.error.HTTPError):
        inventory.with_network_retry(failing, wait=0)("x")
    assert len(attempts) == 1


def test_mask_token_hides_truncated_token():
    msg = "Exception at 'FAKEfragmentOfTokenXYZ0123' =>AUTHENTICATE<= on cpu.usage_idle"
    out = inventory.mask_token(msg, "FULLTOKEN")
    assert "FAKEfragmentOfTokenXYZ0123" not in out
    assert "cpu.usage_idle" in out


# --- Real limits: a single class too large, more than a million series ---------

BIG = (
    [["lb.count", f"app_{i % 7}"] for i in range(70)]   # one class, 7 applications
    + [["lb.count", "app_huge"]] * 25                   # one application too large
    + [["lb.count", None]] * 3                          # series without app_id
    + [[f"p.metric_{i}", "app_p"] for i in range(40)]
    + [["small", "app_s"]]
)


def test_single_class_split_by_app_without_loss():
    run, calls = fake_warp10(BIG, max_per_call=20, max_find=100)
    pairs = find_pairs("T", run, log=lambda *_: None)
    assert sorted(pairs, key=str) == sorted(BIG, key=str)
    # no letter-by-letter descent in the name of the class
    assert not any("lb.co" in c and c.endswith(".*") for c in calls)
    assert len(calls) < 100  # one level of prefixes (66), then split by app_id


def test_find_limit_is_splittable():
    err = urllib.error.HTTPError("u", 500, "e", {"x-warp10-error-message": LIMIT_FIND}, None)
    assert inventory.is_limit_error(err)


def test_call_budget_stops_exploration(monkeypatch):
    monkeypatch.setattr(inventory, "MAX_CALLS", 5)
    run, calls = fake_warp10(BIG, max_per_call=2, max_find=60)
    with pytest.raises(inventory.TooManyCalls):
        find_pairs("T", run, log=lambda *_: None)
    assert len(calls) == 5


def test_any_of_matches_exact_values_only():
    rx = to_python_regex(inventory.any_of(["a.b", "c"]))
    assert re.fullmatch(rx, "a.b") and re.fullmatch(rx, "c")
    assert not re.fullmatch(rx, "axb") and not re.fullmatch(rx, "cc")


def test_mask_token_hides_dotted_fragment():
    token = "abcdEFGH1234.zz.FAKE00000.xyzXYZ0987654321"  # fake local test value (gitleaks:allow)
    msg = "Exception at 'zz.FAKE00000' '~\\Qp\\E.*' {} ] =>FIND<= on loadbalancer_client_http"
    out = inventory.mask_token(msg, token)
    assert "zz.FAKE00000" not in out
    assert "loadbalancer_client_http" in out


def test_timeout_is_not_retried():
    for exc in (TimeoutError("The read operation timed out"),
                urllib.error.URLError(TimeoutError("timed out"))):
        attempts = []

        def slow(script):
            attempts.append(1)
            raise exc

        with pytest.raises((TimeoutError, urllib.error.URLError)):
            inventory.with_network_retry(slow, wait=0)("x")
        assert len(attempts) == 1, exc


def test_failed_or_skipped_prefix_keeps_the_rest():
    series = [["cpu", "a"], ["disk", "b"], ["prom.x", "c"], ["prom.y", "d"]]
    run, calls = fake_warp10(series, 1000)

    def flaky(script):
        if "\\Qd\\E.*" in script:
            raise TimeoutError("The read operation timed out")
        return run(script)

    skipped = []
    pairs = find_pairs("T", flaky, log=lambda *_: None, split_root=True,
                       skip={"p": "too large"}, skipped=skipped)
    assert sorted(pairs) == [["cpu", "a"]]
    assert ("p", "too large") in skipped
    assert any(p == "d" and "timed out" in r for p, r in skipped)
    assert not any("\\Qp\\E" in c for c in calls)


def test_series_appearing_during_inventory_never_count_negative():
    series = [["lb", f"app_{i}"] for i in range(30)]
    run, _ = fake_warp10(series, 10)

    def growing(script):  # SIZE gives a smaller total than the real one
        if "FIND SIZE" in script and "app_id" not in script:
            return json.dumps([25])
        return run(script)

    pairs = find_pairs("T", growing, log=lambda *_: None)
    assert len(pairs) == 30
    assert all(a is not None for _, a in pairs)


# --- Warp 10 endpoint ------------------------------------------------------------

def test_the_warp10_address_defaults_to_the_public_endpoint_and_can_be_changed():
    assert inventory.warp10_exec({}) == DEFAULT_WARP10_URL + "/exec"
    assert DEFAULT_WARP10_URL == "https://c2-warp10-clevercloud-customers.services.clever-cloud.com/api/v0"
    assert inventory.warp10_exec({"WARP10_URL": " "}) == DEFAULT_WARP10_URL + "/exec"
    assert inventory.warp10_exec({"WARP10_URL": "https://warp10.example/api/v0/"}) == "https://warp10.example/api/v0/exec"
    assert inventory.warp10_exec({"WARP10_URL": "https://warp10.example:8443"}) == "https://warp10.example:8443/exec"
    for wrong in ("http://warp10.example", "warp10.example", "https://a.example?x=1", "https://account@a.example"):
        with pytest.raises(ConfigError, match="WARP10_URL must be"):
            inventory.warp10_exec({"WARP10_URL": wrong})


def test_scripts_stop_before_any_call_with_a_wrong_warp10_address(monkeypatch):
    monkeypatch.setenv("WARP10_URL", "http://warp10.example")
    with pytest.raises(SystemExit, match="WARP10_URL must be"):
        inventory.load_config_or_exit()


def test_an_organisation_in_error_makes_the_inventory_end_in_failure(tmp_path, monkeypatch):
    """An organisation or a prefix that fails is noted without stopping the inventory, and the exit code says the
    inventory is not whole. A prefix set aside by the configuration (`ignore`) is wanted: it is not a failure."""
    monkeypatch.setattr(inventory, "read_token", lambda org: "FAKETOKEN")
    seen = []

    def pairs(token, split_root=False, skip=None, skipped=None, apps=None):
        seen.append(apps)
        for prefix, reason in pairs.skipped:
            skipped.append((prefix, reason))
        if pairs.error:
            raise pairs.error
        return [["cpu", "app_1"]]

    monkeypatch.setattr(inventory, "find_pairs", pairs)
    pairs.skipped, pairs.error = [], None
    assert inventory.main(tmp_path, {"orga_a": "A"}, apps={"orga_a": ["app_1"]}) == 0
    assert seen == [["app_1"]]
    pairs.skipped = [("p", "wanted")]
    assert inventory.main(tmp_path, {"orga_a": "A"}, skip={"orga_a": {"p": "wanted"}}) == 0
    pairs.skipped = [("q", "timed out")]
    assert inventory.main(tmp_path, {"orga_a": "A"}, skip={"orga_a": {"p": "wanted"}}) == 1
    pairs.skipped, pairs.error = [], RuntimeError("boom")
    assert inventory.main(tmp_path, {"orga_a": "A"}) == 1
    assert "boom" in (tmp_path / "inventory_organisations.csv").read_text()


def test_an_organisation_named_but_absent_from_the_file_is_refused():
    names = {"orga_a": "A", "orga_b": "B"}
    assert inventory.chosen(names, []) == names
    assert inventory.chosen(names, ["orga_b"]) == {"orga_b": "B"}
    with pytest.raises(SystemExit, match="orga_c is not in organisations.toml"):
        inventory.chosen(names, ["orga_b", "orga_c"])
