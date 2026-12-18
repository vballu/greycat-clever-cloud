import json
import urllib.error

import pytest

import export
import inventory
import rate
from export import HOUR_US, Request, fetch_script

END_S = 1_700_000_000
ORG = "orga_00000000-0000-0000-0000-000000000001"


@pytest.fixture
def warp10(monkeypatch):
    """The scripts sent to Warp 10; it answers the stack `answer` holds."""
    monkeypatch.setattr(inventory, "read_token", lambda org: "FAKETOKEN")
    sent = []
    answer = [[]]

    def run(script):
        sent.append(script)
        if isinstance(answer[0], Exception):
            raise answer[0]
        return json.dumps(answer[0])

    monkeypatch.setattr(export, "exec_with_timeout", run)
    return sent, answer


def test_the_rate_is_measured_on_the_window_of_the_extraction(warp10, capsys):
    sent, answer = warp10
    answer[0] = [36_000, 50]  # the top of the stack first: the points, then the series
    assert rate.main(24, END_S, ORG, "cpu.usage_idle", {ORG: "A"}) == 0
    window = Request(ORG, ("cpu.usage_idle",), (), (END_S - 24 * 3600) * 1_000_000, END_S * 1_000_000)
    assert sent == [fetch_script("FAKETOKEN", window).rstrip("\n") + " DUP SIZE SWAP 0 SWAP <% SIZE + %> FOREACH\n"]
    said = capsys.readouterr().out
    assert "A: 50 series of cpu.usage_idle, 36000 points in 24 h: 30 points per series and hour" in said
    assert "FAKETOKEN" not in said
    answer[0] = [50, 36_000]  # short-lived applications: a rate to copy as it is printed
    assert rate.main(24, END_S, ORG, "cpu.usage_idle", {ORG: "A"}) == 0
    assert "50 points in 24 h: 0.0000579 points per series and hour" in capsys.readouterr().out


def test_an_organisation_with_a_list_is_measured_on_its_applications(warp10):
    sent, answer = warp10
    answer[0] = [12, 4]
    assert rate.main(1, END_S, ORG, "cpu.usage_idle", {ORG: "A"}, apps={ORG: ["app_1", "app_2"]}) == 0
    assert "'app_id' '~(\\Qapp_1\\E|\\Qapp_2\\E)'" in sent[0]
    assert f"'end' {END_S * 1_000_000 - 1} 'timespan' {HOUR_US}" in sent[0]


def test_a_class_without_points_or_an_error_ends_in_failure_without_the_token(warp10, capsys):
    sent, answer = warp10
    answer[0] = [0, 0]
    assert rate.main(24, END_S, ORG, "cpu.usage_idle", {ORG: "A"}) == 1
    assert "no point of cpu.usage_idle in the window (0 series): measure another class" in capsys.readouterr().out
    answer[0] = urllib.error.HTTPError("u", 500, "e", {"x-warp10-error-message": "boom FAKETOKEN"}, None)
    assert rate.main(24, END_S, ORG, "cpu.usage_idle", {ORG: "A"}) == 1
    said = capsys.readouterr().out
    assert "FAILED: A: boom" in said and "FAKETOKEN" not in said


@pytest.mark.parametrize("argv", [
    ["24", str(END_S), ORG],
    ["0", str(END_S), ORG, "cpu"],  # an empty window
    ["24", "now", ORG, "cpu"],
])
def test_wrong_arguments_exit_on_the_usage(argv):
    with pytest.raises(SystemExit) as e:
        rate.parse_args(argv)
    assert e.value.code == rate.USAGE


@pytest.mark.parametrize("cls", ["cpu'", "cpu|mem", "\\E.*", "cpu idle"])
def test_a_class_outside_its_characters_exits_with_a_message(cls):
    """The class goes into the script sent to Warp 10."""
    with pytest.raises(SystemExit) as e:
        rate.parse_args(["24", str(END_S), ORG, cls])
    assert e.value.code == f"Error: CLASS takes letters, digits, '-', '_' and '.' only, got {cls!r}"


@pytest.mark.parametrize("value, shown", [(30, "30"), (0.0000579, "0.0000579"), (0.123456, "0.123"), (1234.5, "1234"),
                                          (2.5, "2.5")])
def test_the_rate_is_shown_as_a_plain_number_to_copy(value, shown):
    """organisations.toml takes the number as it is printed: no exponent."""
    assert rate.plain(value) == shown


def test_arguments_are_read():
    assert rate.parse_args(["720", str(END_S), ORG, "cpu.usage_idle"]) == (720, END_S, ORG, "cpu.usage_idle")
