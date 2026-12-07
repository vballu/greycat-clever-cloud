"""The deadline of a test (conftest.py): every wait ends before the test's pytest time limit, whatever its own bound,
so that a wait that runs out fails with its own errors.
Only the first test waits for a deadline set by pytest. The others set `conftest.deadline` themselves, a fraction of
a second past the margin, so that each wait ends at once."""
import subprocess
import time
from types import SimpleNamespace

import pytest

import conftest
from test_run import wait_for

FOREVER = ["tail", "-f", "/dev/null"]


def deadline_in(monkeypatch, seconds):
    monkeypatch.setattr(conftest, "deadline", time.monotonic() + seconds)


# real time is the subject: the deadline is the one set by pytest from this mark, a second past the margin
@pytest.mark.timeout(conftest.MARGIN + 1)
def test_the_deadline_is_set_from_the_time_limit_of_the_test():
    started = time.monotonic()
    assert not wait_for(lambda: False, 60)
    took = time.monotonic() - started
    assert took < 1.5, took


def test_a_wait_for_a_condition_ends_before_the_deadline_less_the_margin(monkeypatch):
    deadline_in(monkeypatch, conftest.MARGIN + 0.3)
    started = time.monotonic()
    assert not wait_for(lambda: False, 60)
    took = time.monotonic() - started
    assert took < 1, took


def test_two_waits_in_a_row_share_one_deadline(monkeypatch):
    deadline_in(monkeypatch, conftest.MARGIN + 0.5)
    started = time.monotonic()
    assert not wait_for(lambda: False, 0.2)
    assert not wait_for(lambda: False, 20)
    took = time.monotonic() - started
    assert took < 1.2, took


def test_a_wait_far_from_the_deadline_keeps_its_own_bound(monkeypatch):
    deadline_in(monkeypatch, 100)
    assert conftest.bounded(3) == 3
    assert conftest.bounded(100, 1) > conftest.bounded(100)


# a short limit of its own: a wait that the deadline fails to shorten stops here within seconds
@pytest.mark.timeout(5)
def test_a_wait_for_a_process_raises_before_the_deadline_and_gives_the_bound_written(monkeypatch):
    """With the real floor: a wait that starts just before the margin ends at the margin, not a floor later, and what
    is left then is enough for the stop in a `finally`."""
    deadline_in(monkeypatch, conftest.PROCESS_MARGIN + 0.3)
    process = subprocess.Popen(FOREVER)
    started = time.monotonic()
    try:
        with pytest.raises(subprocess.TimeoutExpired) as raised:
            process.wait(timeout=60)
        took = time.monotonic() - started
        assert took < 1, took
        assert conftest.deadline - time.monotonic() >= conftest.PROCESS_FLOOR
        assert any("bound of 60 s" in note for note in getattr(raised.value, "__notes__", [])), raised.value
    finally:
        process.kill()
        process.wait()


# a short limit of its own: a wait that the deadline fails to shorten stops here within seconds
@pytest.mark.timeout(5)
def test_a_run_with_a_long_timeout_raises_before_the_deadline(monkeypatch):
    deadline_in(monkeypatch, conftest.PROCESS_MARGIN + 0.3)
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        subprocess.run(FOREVER, timeout=60)
    took = time.monotonic() - started
    assert took < 1, took


# a short limit of its own: a wait that the deadline fails to shorten stops here within seconds
@pytest.mark.timeout(5)
def test_a_run_that_reads_the_output_raises_before_the_deadline(monkeypatch):
    """With pipes, `subprocess.run` waits through `Popen.communicate`, not `Popen.wait`."""
    deadline_in(monkeypatch, conftest.PROCESS_MARGIN + 0.3)
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        subprocess.run(FOREVER, timeout=60, capture_output=True)
    took = time.monotonic() - started
    assert took < 1, took


def test_a_wait_without_a_bound_keeps_none(monkeypatch):
    """`Popen.wait()` without a timeout is left as it is, even past the deadline: subprocess itself calls it so,
    after a kill."""
    monkeypatch.setattr(conftest, "PROCESS_FLOOR", 0.1)
    deadline_in(monkeypatch, -5)
    assert subprocess.Popen(["sleep", "0.5"]).wait() == 0


def test_a_wait_past_the_deadline_still_gets_the_floor(monkeypatch):
    """After a wait that ran out, the stop in a `finally` still collects its process."""
    deadline_in(monkeypatch, -5)
    assert subprocess.Popen(["sleep", "0.2"]).wait(timeout=10) == 0


@pytest.mark.parametrize("left", [100, -5], ids=["far from the deadline", "past the deadline"])
def test_a_short_wait_is_not_lengthened(monkeypatch, left):
    """Not to the margin far from the deadline, nor to the floor past it."""
    deadline_in(monkeypatch, left)
    process = subprocess.Popen(FOREVER)
    started = time.monotonic()
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            process.wait(timeout=0.05)
        took = time.monotonic() - started
        assert took < 0.3, took
    finally:
        process.kill()
        process.wait()


# a limit of its own, above the run's: the one read must be this one
@pytest.mark.timeout(45)
def test_the_limit_of_a_test_is_its_own_mark(request):
    assert conftest.time_limit(request.node) == 45
    assert conftest.bounded(100) <= 45 - conftest.MARGIN


def item(mark=None, option=None, ini=None):
    """A test item that only answers what `time_limit` reads."""
    def getini(name):
        if ini is None:
            raise ValueError(name)
        return ini
    return SimpleNamespace(
        get_closest_marker=lambda name: None if mark is None else SimpleNamespace(args=(mark,), kwargs={}),
        config=SimpleNamespace(getoption=lambda name, default=None: option, getini=getini))


@pytest.mark.parametrize("given, variable, expected", [
    (dict(mark=45, option=30, ini="20"), "10", 45),
    (dict(option=30, ini="20"), "10", 30),
    (dict(ini="20"), "10", 10),
    (dict(ini="20"), None, 20),
    (dict(), None, None),
    (dict(option=0), None, None),
    (dict(ini="0"), None, None),
])
def test_the_limit_is_read_as_pytest_timeout_reads_it(monkeypatch, given, variable, expected):
    """The mark, else `--timeout`, else PYTEST_TIMEOUT, else the configuration file; zero means no limit."""
    if variable is None:
        monkeypatch.delenv("PYTEST_TIMEOUT", raising=False)
    else:
        monkeypatch.setenv("PYTEST_TIMEOUT", variable)
    assert conftest.time_limit(item(**given)) == expected
