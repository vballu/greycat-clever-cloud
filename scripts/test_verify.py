"""Tests of the verification script (scripts/verify.sh), with fake suites.

The script stops at the first step that fails or that runs no test, stops before anything else if a tool is missing
(no cargo: the bridge tests would not run), and cleans up after itself even on an error.

Each test builds a fake repository: the script copied, a fake GreyCat, fake tools, and a plan of steps
(`VERIFY_PLAN`) made of small commands that print what a suite would print. A test plan makes a partial verification
(code 3): the tests pass `--accept-partial`, unless `accept=False`.

Run from the root of the repository: uv run --with pytest pytest -q scripts/test_verify.py
"""
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "verify.sh"
VERSION = "8.4.0-stable"


def make_repo(tmp_path):
    """A fake repository in `tmp_path`: the script copied, a fake GreyCat, a Cargo.toml."""
    root = tmp_path / "repo"
    (root / "scripts").mkdir(parents=True)
    shutil.copy(SCRIPT, root / "scripts" / "verify.sh")
    server = root / "extensions" / "sparql" / "server"
    (server / "bin").mkdir(parents=True)
    (server / "scripts").mkdir()
    (server / "lib").mkdir()
    (server / "bin" / "greycat").write_text("#!/usr/bin/env bash\nexit 0\n")
    (server / "bin" / "greycat").chmod(0o755)
    (server / "project.gcl").write_text(f'@library("std", "{VERSION}");\n')
    (server / "lib" / "installed").write_text(f"std={VERSION}\n")
    (root / "extensions" / "sparql" / "bridge").mkdir()
    (root / "extensions" / "sparql" / "bridge" / "Cargo.toml").write_text('[package]\nname = "bridge"\nrust-version = "1.88"\n')
    return root


@pytest.fixture
def repo(tmp_path):
    return make_repo(tmp_path)


def tools(tmp_path, missing=(), rustc="1.90.0"):
    """A PATH made of fake tools and of the system commands, except those in `missing`: a tool in `missing` is
    really absent from it, even when it is installed with the system (curl in /usr/bin)."""
    folder = tmp_path / ("tools-" + "-".join(missing) + rustc)
    if folder.exists():
        return f"{folder}:{folder / 'system'}"
    (folder / "system").mkdir(parents=True)
    # A link already there is seen by lexists, even when it points nowhere: on Linux, /bin is /usr/bin, and a broken
    # link from /usr/bin would otherwise be created twice (FileExistsError, and every test that uses it fails).
    for system in ("/usr/sbin", "/sbin", "/usr/bin", "/bin"):
        for entry in Path(system).iterdir():
            if entry.name not in missing and not os.path.lexists(folder / "system" / entry.name):
                os.symlink(entry, folder / "system" / entry.name)
    os.symlink(shutil.which("bash"), folder / "bash")
    for name in ("cargo", "cargo-nextest", "rustc", "uv", "curl", "gitleaks"):
        if name in missing:
            continue
        text = f'#!/bin/sh\necho "rustc {rustc} (test)"\n' if name == "rustc" else "#!/bin/sh\nexit 0\n"
        (folder / name).write_text(text)
        (folder / name).chmod(0o755)
    return f"{folder}:{folder / 'system'}"


def plan(tmp_path, *lines):
    path = tmp_path / "plan.sh"
    path.write_text("\n".join(lines) + "\n")
    return path


def verify(repo, tmp_path, plan_file, *args, path=None, wait=True, accept=True, cwd=None, **extra):
    env = {"PATH": path or tools(tmp_path), "HOME": os.environ.get("HOME", "/tmp"), "VERIFY_PLAN": str(plan_file),
           "VERIFY_LOGS_DIR": str(tmp_path / "logs"), "VERIFY_FREE_DISK_GIB": "0", **extra}
    command = ["bash", str(repo / "scripts" / "verify.sh"), "quick", *args, *(["--accept-partial"] if accept else [])]
    if not wait:
        return subprocess.Popen(command, env=env, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    return subprocess.run(command, env=env, cwd=cwd, capture_output=True, text=True, timeout=120)


def marker(tmp_path, name):
    return f"touch {tmp_path / name}"


def test_tests_skipped_for_the_timing_of_the_machine_are_counted_and_bounded(repo, tmp_path):
    """A test that skips itself because the machine is too fast or too slow for its case says "timing:" in its reason.
    Two such skips in one verification pass; a third, in any step, fails the step that reaches it."""
    def skips(count):
        lines = "; ".join(f"echo 'SKIPPED [1] test_x.py:{n}: timing: slice too short on this machine'" for n in range(count))
        return f"echo 'collected 4 items'; echo '{4 - count} passed, {count} skipped in 0.10s'; {lines}"
    done = verify(repo, tmp_path, plan(tmp_path, f'step one pytest . "{skips(1)}"', f'step two pytest . "{skips(1)}"'))
    assert done.returncode == 0, done.stdout + done.stderr
    assert "timing: slice too short" in done.stdout
    done = verify(repo, tmp_path, plan(tmp_path, f'step one pytest . "{skips(2)}"', f'step two pytest . "{skips(1)}"'))
    assert done.returncode != 0
    assert "FAILURE of step two: 3 tests skipped for timing reasons in this verification, 2 at most" in done.stdout + done.stderr
    # a skip for another reason is not counted
    other = "echo 'collected 4 items'; echo '1 passed, 3 skipped in 0.10s'; echo 'SKIPPED [3] test_x.py:1: no words file'"
    assert verify(repo, tmp_path, plan(tmp_path, f'step one pytest . "{other}"')).returncode == 0


def test_timing_skips_grouped_on_one_line_count_one_by_one(repo, tmp_path):
    """pytest groups the skips of one place on one line: "SKIPPED [3] …" is three tests. Counting lines would take it
    for one, and a test run on two targets would pass the bound twice over. Only a reason that starts with "timing:"
    counts: the word elsewhere in the reason does not."""
    grouped = "echo 'collected 4 items'; echo '1 passed, 3 skipped in 0.10s'; echo 'SKIPPED [3] test_x.py:551: timing: slice too short'"
    done = verify(repo, tmp_path, plan(tmp_path, f'step one pytest . "{grouped}"'))
    assert done.returncode != 0
    assert "FAILURE of step one: 3 tests skipped" in done.stdout + done.stderr
    elsewhere = "echo 'collected 4 items'; echo '1 passed, 3 skipped in 0.10s'; echo 'SKIPPED [3] test_x.py:1: no words file, timing: none'"
    assert verify(repo, tmp_path, plan(tmp_path, f'step one pytest . "{elsewhere}"')).returncode == 0


def test_a_skipped_greycat_test_fails_the_step(repo, tmp_path):
    """A GreyCat test has no deliberate skip: one skipped is one that did not run, and the step fails, as build.sh
    does."""
    done = verify(repo, tmp_path, plan(tmp_path, "step one greycat . \"echo 'tests success: 7, failed: 0, skipped: 1'\""))
    assert done.returncode != 0
    assert "step one: 1 GreyCat tests skipped" in done.stdout + done.stderr


def test_all_steps_pass_and_their_counts_are_written(repo, tmp_path):
    p = plan(tmp_path,
             "step one pytest . \"echo 'collected 4 items'; echo '3 passed, 1 skipped in 0.10s'; echo 'SKIPPED [1] test_x.py:3: machine too slow'\"",
             "step two cargo . \"echo '     Summary [   1.000s] 6 tests run: 6 passed, 1 skipped'\"",
             "step three greycat . \"echo 'tests success: 7, failed: 0, skipped: 0'\"",
             "step four build . true")
    done = verify(repo, tmp_path, p)
    assert done.returncode == 0, done.stderr
    assert "3 tests, 1 skipped" in done.stdout and "machine too slow" in done.stdout
    assert "6 tests, 1 skipped" in done.stdout and "7 tests" in done.stdout and "built" in done.stdout
    assert "PARTIAL verification of the quick tier, 4 steps of 4 from the test plan: passed" in done.stdout
    # On Linux, the search for the mark reads /proc/NUMBER/environ, unreadable for a process of another user:
    # without care, one error line per process would fill the output on the platform
    assert "Permission denied" not in done.stderr


def test_a_failing_suite_stops_everything(repo, tmp_path):
    p = plan(tmp_path,
             "step one pytest . \"echo 'FAILED test_x.py::test_y - assert 1 == 2'; echo '1 failed, 147 passed in 1.00s'; exit 1\"",
             f"step two pytest . \"{marker(tmp_path, 'two')}; echo 'collected 1 item'; echo '1 passed in 0.1s'\"")
    done = verify(repo, tmp_path, p)
    assert done.returncode == 1
    assert "FAILURE of step one" in done.stderr and "test_x.py::test_y" in done.stderr
    assert "scripts/verify.sh quick --step one" in done.stderr
    assert not (tmp_path / "two").exists()


@pytest.mark.parametrize("cause", ["E   Failed: Timeout (>30.0s) from pytest-timeout",
                                   "E       Failed: the bridge never answered",
                                   "[gw3] node down: Not properly terminated",
                                   "run.sh: the storage lock could not be acquired: start-up error"],
                         ids=["pytest-timeout", "pytest.fail", "xdist worker lost", "lower-case error"])
def test_the_cause_of_a_failure_is_shown_even_far_from_the_end_of_the_log(repo, tmp_path, cause):
    """A cause that names no "Error" must still reach the failure report, not only the last lines of the log.

    A secondary exception written after a pytest-timeout line must not take its place.
    """
    p = plan(tmp_path,
             f"step one pytest . \"echo '{cause}'; for _ in \\$(seq 40); do echo 'filler line'; done; "
             "echo '1 failed, 3 passed in 31.00s'; exit 1\"")
    done = verify(repo, tmp_path, p)
    assert done.returncode == 1
    # the report repeats the step's command, which holds the cause: only the end of the output counts
    report = done.stderr.split("end of the output:", 1)[1]
    assert cause in report


def test_a_failure_written_in_the_output_stops_even_with_a_zero_exit_code(repo, tmp_path):
    """A suite that reports a failure but returns 0 (a script that swallows the code) is a failure."""
    p = plan(tmp_path, "step one greycat . \"echo 'tests success: 570, failed: 3, skipped: 0'\"",
             f"step two pytest . \"{marker(tmp_path, 'two')}; echo 'collected 1 item'; echo '1 passed in 0.1s'\"")
    done = verify(repo, tmp_path, p)
    assert done.returncode == 1 and "step one: 3 failed" in done.stderr
    assert not (tmp_path / "two").exists()


@pytest.mark.parametrize("output", ["no tests ran in 0.01s", "     Summary [   0.000s] 0 tests run: 0 passed, 0 skipped",
                                    "nothing at all"],
                         ids=["empty pytest", "empty cargo", "output without a number"])
def test_a_suite_that_runs_no_test_stops_everything(repo, tmp_path, output):
    kind = "cargo" if "Summary" in output else "pytest"
    p = plan(tmp_path, f"step one {kind} . \"echo '{output}'\"",
             f"step two pytest . \"{marker(tmp_path, 'two')}; echo 'collected 1 item'; echo '1 passed in 0.1s'\"")
    done = verify(repo, tmp_path, p)
    assert done.returncode == 1
    assert "zero tests passed" in done.stderr or "does not say how many tests" in done.stderr
    assert not (tmp_path / "two").exists()


@pytest.mark.parametrize("header", ["6 workers [4 items]", "collected 4 items", "collected 5 items / 1 deselected / 4 selected"],
                         ids=["parallel", "series", "series with a selection"])
def test_the_tests_read_by_pytest_all_give_a_result(repo, tmp_path, header):
    """The number of collected tests, written by pytest in series as by pytest-xdist in parallel, is that of the
    reported tests."""
    p = plan(tmp_path, f"step one pytest . \"echo '{header}'; echo '3 passed, 1 skipped in 0.10s'\"")
    done = verify(repo, tmp_path, p)
    assert done.returncode == 0, done.stderr
    assert "3 tests, 1 skipped" in done.stdout


def test_a_test_lost_by_a_parallel_suite_stops_everything(repo, tmp_path):
    """A pytest-xdist process that dies on the way does not lose a test silently: 812 collected, 811 reported,
    failure."""
    p = plan(tmp_path, "step one pytest . \"echo 'created: 6/6 workers'; echo '6 workers [812 items]'; echo '811 passed in 9.00s'\"",
             f"step two pytest . \"{marker(tmp_path, 'two')}; echo 'collected 1 item'; echo '1 passed in 0.1s'\"")
    done = verify(repo, tmp_path, p)
    assert done.returncode == 1 and "812 tests collected, 811 reported" in done.stderr
    assert not (tmp_path / "two").exists()


def test_a_parallel_suite_that_does_not_say_how_many_tests_it_collected_stops_everything(repo, tmp_path):
    """In -q, pytest-xdist does not write how many tests it collected: the parallel suite cannot be checked, so it
    fails."""
    p = plan(tmp_path, "step one pytest . \"echo 'bringing up nodes...'; echo '5 passed in 1.00s'\"")
    done = verify(repo, tmp_path, p)
    assert done.returncode == 1 and "without the number of collected tests" in done.stderr


@pytest.mark.parametrize("value", ["0", "six", "-2", "08", "65", ""])
def test_a_wrong_number_of_processes_stops_before_any_step(repo, tmp_path, value):
    p = plan(tmp_path, f"step one pytest . \"{marker(tmp_path, 'one')}; echo 'collected 1 item'; echo '1 passed in 0.1s'\"")
    done = verify(repo, tmp_path, p, VERIFY_PROCESSES=value)
    assert done.returncode == 1 and "VERIFY_PROCESSES" in done.stderr
    assert not (tmp_path / "one").exists()


def test_a_missing_folder_for_the_temporary_files_stops_before_any_step(repo, tmp_path):
    p = plan(tmp_path, f"step one pytest . \"{marker(tmp_path, 'one')}; echo 'collected 1 item'; echo '1 passed in 0.1s'\"")
    done = verify(repo, tmp_path, p, VERIFY_BASETEMP_DIR=str(tmp_path / "nowhere"))
    assert done.returncode == 1 and "VERIFY_BASETEMP_DIR is not an existing folder" in done.stderr
    assert not (tmp_path / "one").exists()


def test_a_folder_for_the_temporary_files_inside_the_repository_stops_before_any_step(repo, tmp_path):
    """Inside the repository, the temporary files of the tests would be test files of the repository, and stay there
    after a run that is killed."""
    (repo / "work").mkdir()
    p = plan(tmp_path, f"step one pytest . \"{marker(tmp_path, 'ran')}\"")
    done = verify(repo, tmp_path, p, VERIFY_BASETEMP_DIR=str(repo / "work"))
    assert done.returncode == 1 and "VERIFY_BASETEMP_DIR is inside the repository" in done.stderr, done.stderr
    assert not (tmp_path / "ran").exists()


def test_the_tests_of_the_verification_scripts_write_under_the_folder_given_for_them():
    """Under the folder of the run in VERIFY_BASETEMP_DIR when it is set; else nowhere fixed: pytest picks a new folder
    under the TMPDIR of the run, and two runs never share one."""
    steps = {line.split()[0]: line for line in listed("quick", "--list")}
    assert ' ${VERIFY_BASETEMP_DIR:+--basetemp="$VERIFY_BASETEMP_DIR/verify-scripts"} ' in steps["verify-scripts"]


def test_a_relative_folder_for_the_temporary_files_is_read_from_the_caller(repo, tmp_path):
    """VERIFY_BASETEMP_DIR=base, relative, is read from the folder of the caller: the steps, run from their own folder,
    receive the folder of the run inside it, as an absolute path, removed at the end."""
    (tmp_path / "base").mkdir()
    seen = tmp_path / "seen"
    p = plan(tmp_path, f"step one pytest . \"echo \\$VERIFY_BASETEMP_DIR > {seen}; echo 'collected 1 item'; echo '1 passed in 0.1s'\"")
    done = verify(repo, tmp_path, p, cwd=tmp_path, VERIFY_BASETEMP_DIR="base")
    assert done.returncode == 0, done.stderr
    given = seen.read_text().strip()
    assert given.startswith(os.path.realpath(tmp_path / "base") + "/verify."), given
    assert not os.path.exists(given) and list((tmp_path / "base").iterdir()) == []


def test_the_long_suites_run_in_parallel_unless_one_process_is_asked():
    """Tools, integration and server scripts run with pytest -n; VERIFY_PROCESSES=1 runs them in series, without
    pytest-xdist."""
    def listed(**extra):
        env = {key: value for key, value in os.environ.items() if key != "VERIFY_PROCESSES"}
        done = subprocess.run(["bash", str(SCRIPT), "full", "--list"], capture_output=True, text=True, check=True,
                              env={**env, **extra})
        return {line.split()[0]: line for line in done.stdout.splitlines()}
    default, alone, four = listed(), listed(VERIFY_PROCESSES="1"), listed(VERIFY_PROCESSES="4")
    for name, spread in (("tools", "loadscope"), ("tools-store", "loadscope"), ("integration", "loadscope"), ("launcher", "load"), ("linux", "load"), ("verify-scripts", "load")):
        assert f" -n 8 --dist {spread}" in default[name] and " -q " not in default[name]
        assert f" -n 4 --dist {spread}" in four[name]
        assert " -n " not in alone[name] and "-p no:xdist" in alone[name]
    assert " -n " not in default["greycat"] and " -n " not in default["guard"]
    # the GCL modules run in parallel too, 8 processes at most
    sixteen = listed(VERIFY_PROCESSES="16")
    for processes, steps in (("8", default), ("4", four), ("1", alone), ("8", sixteen)):
        assert steps["greycat"].endswith(f"/scripts/greycat_test_parallel.sh {processes})"), steps["greycat"]


@pytest.mark.parametrize("missing", ["cargo", "cargo-nextest", "rustc", "uv", "curl", "gitleaks", "timeout", "ps"])
def test_a_missing_tool_stops_before_any_step(repo, tmp_path, missing):
    p = plan(tmp_path, f"step one pytest . \"{marker(tmp_path, 'one')}; echo 'collected 1 item'; echo '1 passed in 0.1s'\"")
    done = verify(repo, tmp_path, p, path=tools(tmp_path, missing=(missing,)))
    assert done.returncode == 1 and f"{missing} not found" in done.stderr
    assert not (tmp_path / "one").exists()


@pytest.mark.parametrize("name", ["cke", "default-settings", "values-in-plans"])
def test_a_pytest_step_that_runs_tofu_needs_tofu(repo, tmp_path, name):
    """The tests of these steps run tofu themselves: without it, the run stops before any step. Another pytest step runs
    without tofu."""
    path = tools(tmp_path, missing=("tofu",))
    p = plan(tmp_path, f"step {name} pytest . \"{marker(tmp_path, 'one')}; echo 'collected 1 item'; echo '1 passed in 0.1s'\"")
    done = verify(repo, tmp_path, p, path=path)
    assert done.returncode == 1 and "tofu not found" in done.stderr
    assert not (tmp_path / "one").exists()
    p = plan(tmp_path, f"step other pytest . \"{marker(tmp_path, 'one')}; echo 'collected 1 item'; echo '1 passed in 0.1s'\"")
    assert verify(repo, tmp_path, p, path=path).returncode == 0
    assert (tmp_path / "one").exists()


def test_an_old_rust_toolchain_stops_before_any_step(repo, tmp_path):
    p = plan(tmp_path, f"step one pytest . \"{marker(tmp_path, 'one')}; echo 'collected 1 item'; echo '1 passed in 0.1s'\"")
    done = verify(repo, tmp_path, p, path=tools(tmp_path, rustc="1.87.9"))
    assert done.returncode == 1 and "at least 1.88" in done.stderr
    assert not (tmp_path / "one").exists()


def test_a_greycat_of_another_version_stops_before_any_step(repo, tmp_path):
    (repo / "extensions" / "sparql" / "server" / "lib" / "installed").write_text("std=8.3.9-stable\n")
    p = plan(tmp_path, f"step one pytest . \"{marker(tmp_path, 'one')}; echo 'collected 1 item'; echo '1 passed in 0.1s'\"")
    done = verify(repo, tmp_path, p)
    assert done.returncode == 1 and "Reinstall" in done.stderr
    assert not (tmp_path / "one").exists()


def test_too_little_disk_stops_before_any_step(repo, tmp_path):
    p = plan(tmp_path, f"step one pytest . \"{marker(tmp_path, 'one')}; echo 'collected 1 item'; echo '1 passed in 0.1s'\"")
    done = verify(repo, tmp_path, p, VERIFY_FREE_DISK_GIB="999999")
    assert done.returncode == 1 and "GiB free" in done.stderr
    assert not (tmp_path / "one").exists()


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # a finished process that nobody has reaped yet is no longer alive
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(state) and not state.startswith("Z")


def test_the_cleanup_happens_on_error(repo, tmp_path):
    """The step starts a process that would outlive it, creates gcdata and files, then fails: everything is removed."""
    pid_file = tmp_path / "pid"
    p = plan(tmp_path, f"step one pytest extensions/sparql/server \"mkdir gcdata files; sleep 300 & echo \\$! > {pid_file}; exit 1\"")
    done = verify(repo, tmp_path, p)
    assert done.returncode == 1
    pid = int(pid_file.read_text())
    deadline = time.time() + 10
    while alive(pid) and time.time() < deadline:
        time.sleep(0.1)
    assert not alive(pid)
    assert not (repo / "extensions" / "sparql" / "server" / "gcdata").exists()
    assert not (repo / "extensions" / "sparql" / "server" / "files").exists()


def test_the_cleanup_happens_on_interruption(repo, tmp_path):
    pid_file = tmp_path / "pid"
    p = plan(tmp_path, f"step one pytest extensions/sparql/server \"mkdir gcdata; sleep 300 & echo \\$! > {pid_file}; wait\"")
    running = verify(repo, tmp_path, p, wait=False)
    deadline = time.time() + 20
    while not pid_file.exists() and time.time() < deadline:
        time.sleep(0.1)
    assert pid_file.exists()
    running.send_signal(signal.SIGTERM)
    running.wait(timeout=60)
    assert running.returncode != 0
    pid = int(pid_file.read_text())
    deadline = time.time() + 10
    while alive(pid) and time.time() < deadline:
        time.sleep(0.1)
    assert not alive(pid)
    assert not (repo / "extensions" / "sparql" / "server" / "gcdata").exists()


def test_a_greycat_folder_already_there_stops_before_any_step(repo, tmp_path):
    (repo / "extensions" / "sparql" / "server" / "gcdata").mkdir()
    p = plan(tmp_path, f"step one pytest . \"{marker(tmp_path, 'one')}; echo 'collected 1 item'; echo '1 passed in 0.1s'\"")
    done = verify(repo, tmp_path, p)
    assert done.returncode == 1 and "gcdata already exists" in done.stderr
    # the folder found on arrival does not belong to the verification: it stays
    assert (repo / "extensions" / "sparql" / "server" / "gcdata").exists()


def test_an_unknown_step_name_is_refused(repo, tmp_path):
    p = plan(tmp_path, "step one pytest . \"echo 'collected 1 item'; echo '1 passed in 0.1s'\"")
    done = verify(repo, tmp_path, p, "--step", "two")
    assert done.returncode == 2 and "no step 'two'" in done.stderr


def test_one_step_alone_and_a_resumption(repo, tmp_path):
    p = plan(tmp_path, *(f"step {n} pytest . \"{marker(tmp_path, n)}; echo 'collected 1 item'; echo '1 passed in 0.1s'\"" for n in ("one", "two", "three")))
    assert verify(repo, tmp_path, p, "--step", "two", "--accept-partial").returncode == 0
    assert sorted(f.name for f in tmp_path.iterdir() if f.name in ("one", "two", "three")) == ["two"]
    (tmp_path / "two").unlink()
    assert verify(repo, tmp_path, p, "--from", "two", "--accept-partial").returncode == 0
    assert sorted(f.name for f in tmp_path.iterdir() if f.name in ("one", "two", "three")) == ["three", "two"]


def test_a_reduced_verification_never_says_it_passed_the_whole_tier(repo, tmp_path):
    """After `--step`, the summary does not say "full verification passed": it gives the tier and the steps run
    out of the total, and a reduced verification says it is partial."""
    p = plan(tmp_path, *(f"step {n} pytest . \"echo 'collected 1 item'; echo '1 passed in 0.1s'\"" for n in ("one", "two", "three")))
    whole = verify(repo, tmp_path, p)
    assert whole.returncode == 0, whole.stderr
    assert "PARTIAL verification of the quick tier, 3 steps of 3 from the test plan: passed" in whole.stdout
    for args, steps in ((("--step", "two"), "1 step of 3 (--step two)"), (("--from", "two"), "2 steps of 3 (--from two)")):
        done = verify(repo, tmp_path, p, *args, accept=False)
        assert done.returncode == 3, done.stderr
        assert "quick verification passed" not in done.stdout, done.stdout
        assert f"PARTIAL verification of the quick tier, {steps}" in done.stdout, done.stdout
        assert "the tier did not run in full" in (tmp_path / "logs" / "summary.txt").read_text()


def test_a_partial_verification_never_returns_0_unless_asked_on_the_workstation(repo, tmp_path):
    """A partial verification never returns 0 by default: a job of the continuous integration that ran it
    would be green. It returns 3; only `--accept-partial`, asked for on the workstation, makes it return 0.
    A failing step always returns 1, with or without it."""
    p = plan(tmp_path, *(f"step {n} pytest . \"echo 'collected 1 item'; echo '1 passed in 0.1s'\"" for n in ("one", "two")),
             "step three pytest . \"echo 'collected 1 item'; echo '1 failed in 0.1s'\"")
    for args in (("--step", "two"), ("--from", "two")):
        done = verify(repo, tmp_path, p, *args, accept=False)
        if args[0] == "--step":
            assert done.returncode == 3, done.stdout + done.stderr
            assert "partial verification, code 3" in done.stderr
            assert verify(repo, tmp_path, p, *args, "--accept-partial").returncode == 0
        else:
            assert done.returncode == 1, done.stdout + done.stderr
            assert verify(repo, tmp_path, p, *args, "--accept-partial").returncode == 1
    # the local mode only goes with a reduced verification: it changes nothing for a whole tier
    done = verify(repo, tmp_path, p, "--accept-partial", accept=False, VERIFY_PLAN="")
    assert done.returncode == 1 and "can only be combined with --step, --from or VERIFY_PLAN" in done.stderr


def test_a_test_plan_is_a_partial_verification(repo, tmp_path):
    """Under VERIFY_PLAN, all the steps of the test plan passing does not make it say "quick verification passed,
    1 step of 1" nor return 0. A test plan replaces the whole tier: the verification
    is partial, and returns 3 as under --step, unless --accept-partial is asked for on the workstation."""
    p = plan(tmp_path, "step one pytest . \"echo 'collected 1 item'; echo '1 passed in 0.1s'\"")
    done = verify(repo, tmp_path, p, accept=False)
    assert done.returncode == 3, done.stdout + done.stderr
    assert "quick verification passed" not in done.stdout, done.stdout
    assert "PARTIAL verification of the quick tier, 1 step of 1 from the test plan" in done.stdout, done.stdout
    assert "partial verification, code 3" in done.stderr
    assert "the tier did not run in full" in (tmp_path / "logs" / "summary.txt").read_text()
    assert verify(repo, tmp_path, p).returncode == 0


def git_repo(repo):
    report = repo / "extensions" / "sparql" / "w3c-conformance" / "reports" / "sparql_test.csv"
    report.parent.mkdir(parents=True)
    report.write_text("test,status,detail\nservice1,failed,http://127.0.0.1:20001/sparql refuses\n")
    (repo / "extensions" / "sparql" / "w3c-conformance" / "data" / "rdf-tests" / "sparql").mkdir(parents=True)
    for command in (["init", "-q"], ["add", "-A"], ["-c", "user.name=test", "-c", "user.email=test@example.invalid",
                                                    "-c", "commit.gpgsign=false", "commit", "-q", "-m", "test"]):
        subprocess.run(["git", "-C", str(repo), *command], check=True)
    return report


def conformance_step(name, expected, line, report, text):
    return f"step {name} conformance:{expected} . \"printf '%s' '{text}' > {report}; echo '{line}'\""


def test_the_conformance_numbers_must_be_exact_and_reports_changed_by_ports_only_are_given_back(repo, tmp_path):
    report = git_repo(repo)
    original = report.read_text()
    ported = original.replace("20001", "31337")
    p = plan(tmp_path, conformance_step("suite", "5:7", "oxigraph-bridge-federation: 2 failed, 5 passed", report, ported))
    done = verify(repo, tmp_path, p)
    assert done.returncode == 0, done.stderr
    assert "5 passed out of 7" in done.stdout
    assert report.read_text() == original


def test_the_conformance_line_is_read_with_every_count(repo, tmp_path):
    """Passed, failed, skipped and out of scope all count in the total."""
    report = git_repo(repo)
    line = "greycat-engine: 4 failed, 88 out of scope, 1030 passed, 31 skipped"
    p = plan(tmp_path, conformance_step("suite", "1030:1153", line, report, report.read_text()))
    done = verify(repo, tmp_path, p)
    assert done.returncode == 0, done.stderr
    assert "1030 passed out of 1153" in done.stdout


@pytest.mark.parametrize("line", ["greycat-engine: 4 failed, 1029 passed", "oxigraph-bridge-federation: 1 failed, 1030 passed"],
                         ids=["one passed fewer", "the right number, but another total"])
def test_a_gap_to_the_expected_conformance_numbers_is_a_failure(repo, tmp_path, line):
    report = git_repo(repo)
    p = plan(tmp_path, conformance_step("suite", "1030:1034", line, report, report.read_text()))
    done = verify(repo, tmp_path, p)
    assert done.returncode == 1 and "expected" in done.stderr


def test_reports_changed_by_more_than_ports_are_kept_and_fail(repo, tmp_path):
    report = git_repo(repo)
    changed = report.read_text().replace("failed", "passed")
    p = plan(tmp_path, conformance_step("suite", "5","oxigraph-bridge: 5 passed", report, changed))
    done = verify(repo, tmp_path, p)
    assert done.returncode == 1 and "by more than their ports" in done.stderr
    assert report.read_text() == changed


def test_the_real_plans_list_their_steps_in_order():
    """The real plan: the expected numbers of the conformance suite are written in it, and the bridge is built before
    any suite that starts it."""
    out = {}
    for level in ("quick", "full"):
        done = subprocess.run(["bash", str(SCRIPT), level, "--list"], capture_output=True, text=True, check=True)
        out[level] = [line.split()[0] for line in done.stdout.splitlines()]
    assert out["quick"] == ["coverage", "guard", "links", "verify-scripts", "format", "clippy", "build", "conformance-build",
                            "bridge", "greycat", "greycat-hello", "greycat-metrics", "launcher", "server", "linux",
                            "linux-tofu", "linux-standalone-tofu", "cke", "cke-tofu", "cke-standalone-tofu", "sparql-deploy",
                            "sparql-deploy-tofu", "hello-tofu",
                            "metrics-data", "metrics-extract", "metrics-loader", "metrics-tofu", "sparql-example",
                            "sparql-example-tofu", "compare-oxigraph", "compare-oxigraph-tofu", "compare-oxigraph-examples-tofu",
                            "default-settings", "values-in-plans"]
    full = out["full"]
    assert set(out["quick"]) <= set(full)
    for user in ("integration", "smoke-test", "conformance-greycat", "conformance-bridge", "tools"):
        assert full.index("build") < full.index(user)
    text = SCRIPT.read_text()
    for expected in ("conformance:1030:1153 ", "conformance:1009:1153 ", "conformance:5:7 "):
        assert expected in text
    assert text.count("--federation --accounts") == 2


def test_the_bridge_and_greycat_steps_run_these_commands_word_for_word():
    """The coverage check compares the cargo and greycat steps with BRIDGE_TESTS, BRIDGE_DEBUG_TESTS and greycat_tests,
    which the plan reads too: the commands are written here in full, so that a filter added to those (`-E …`, a test
    name, a module) fails here."""
    env = {**os.environ, "VERIFY_PROCESSES": "8"}
    done = subprocess.run(["bash", str(SCRIPT), "full", "--list"], capture_output=True, text=True, check=True, env=env)
    steps = {line.split()[0]: line for line in done.stdout.splitlines()}
    assert steps["bridge"].endswith("(cd extensions/sparql/bridge && cargo nextest run --release)"), steps["bridge"]
    assert steps["bridge-debug"].endswith("(cd extensions/sparql/bridge && cargo nextest run --profile debug)"), \
        steps["bridge-debug"]
    assert steps["greycat"].endswith(
        "(cd extensions/sparql/server && hooks/generate_tests.sh && ../../../scripts/greycat_test_parallel.sh 8)"), steps["greycat"]
    assert steps["greycat-hello"].endswith("(cd examples/hello && ../../scripts/greycat_test_parallel.sh 8)"), \
        steps["greycat-hello"]
    assert steps["linux-tofu"].endswith(
        "(cd deploy/linux && export DBUS_SESSION_BUS_ADDRESS=unix:path=/nonexistent/verify-no-session-bus && tofu fmt "
        "-check -recursive -no-color && tofu init -backend=false -input=false -no-color > /dev/null && tofu validate "
        "-no-color && tofu test -no-color)"), steps["linux-tofu"]


def test_no_test_is_skipped_because_greycat_is_missing():
    """A test that cannot run must never count as a pass. An integration test without GreyCat installed fails, it
    is not skipped: the script counts only a deliberate skip (a machine too slow for a timing case), reported with the
    reason it was skipped."""
    files = subprocess.run(["git", "-C", str(HERE.parent), "ls-files", "*test_*.py"], capture_output=True, text=True, check=True)
    offenders = []
    for name in files.stdout.split():
        text = (HERE.parent / name).read_text()
        if re.search(r"""pytest\.skip\(\s*f?["']GreyCat""", text):
            offenders.append(name)
    assert offenders == []


def test_the_gcl_project_of_the_conformance_suite_builds():
    """extensions/sparql/w3c-conformance/project.gcl includes server/src: it must declare the permissions that the
    exposed functions carry. The script builds it in a copy, without writing anything to the repository."""
    conformance = HERE.parent / "extensions" / "sparql" / "w3c-conformance"
    before = sorted(path.name for path in conformance.iterdir())
    done = subprocess.run(["bash", str(SCRIPT), "_conformance_build"], capture_output=True, text=True, timeout=300)
    assert done.returncode == 0, done.stdout + done.stderr
    assert sorted(path.name for path in conformance.iterdir()) == before


def test_the_conformance_build_without_greycat_says_how_to_install_it(repo):
    """Without bin/greycat, the build of the conformance project stops at once and names install_greycat.sh, instead
    of "No such file or directory" with code 127."""
    (repo / "extensions" / "sparql" / "server" / "bin" / "greycat").unlink()
    done = subprocess.run(["bash", str(repo / "scripts" / "verify.sh"), "_conformance_build"], capture_output=True,
                          text=True, timeout=30)
    assert done.returncode == 1, done.stdout + done.stderr
    assert "GreyCat is not installed" in done.stderr and "install_greycat.sh" in done.stderr, done.stderr


# --- deselected tests, Python of the steps ------------------------------------------------------------------------------

def test_tests_removed_by_the_environment_are_a_failure_and_a_test_plan_is_said(repo, tmp_path):
    """A PYTEST_ADDOPTS left in the terminal would remove failing tests. The script unsets PYTEST_ADDOPTS, reads
    "deselected", counts a deselected test as a failure, and says that it follows a test plan (VERIFY_PLAN) instead
    of the steps of the tier."""
    p = plan(tmp_path, "step one pytest . \"echo \\\"options: [${PYTEST_ADDOPTS:-none}]\\\"; echo '1 passed, 2 deselected in 0.00s'\"")
    done = verify(repo, tmp_path, p, PYTEST_ADDOPTS="-k one")
    assert done.returncode == 1 and "step one: 2 failed" in done.stderr
    assert "options: [none]" in (tmp_path / "logs" / "one.log").read_text()
    assert "test plan" in done.stderr
    ok = plan(tmp_path, "step one pytest . \"echo 'collected 1 item'; echo '1 passed in 0.00s'\"")
    done = verify(repo, tmp_path, ok)
    assert done.returncode == 0 and "test plan" in done.stderr and "(test plan" in done.stdout


@pytest.mark.parametrize("name, value", [("MODULE_TIMEOUT_SECONDS", "999999"), ("PYTEST_PLUGINS", "deselecting"),
                                         ("NEXTEST_RETRIES", "3"), ("NEXTEST_FLAKY_RESULT", "pass"),
                                         ("NEXTEST_PROFILE", "lenient"), ("NEXTEST_TEST_THREADS", "1"),
                                         ("RUSTFLAGS", "--cfg skip_slow"), ("CARGO_PROFILE_RELEASE_OPT_LEVEL", "0"),
                                         ("CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_RUNNER", "true"),
                                         ("CARGO_ENCODED_RUSTFLAGS", "--cfg\x1fskip_slow"),
                                         ("CARGO_BUILD_RUSTFLAGS", "--cfg skip_slow"),
                                         ("CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_RUSTFLAGS", "--cfg skip_slow"),
                                         ("RUSTC_WRAPPER", "wrapper"), ("RUSTC_WORKSPACE_WRAPPER", "wrapper"),
                                         ("CARGO_BUILD_RUSTC_WRAPPER", "wrapper"),
                                         ("CARGO_BUILD_RUSTC_WORKSPACE_WRAPPER", "wrapper"), ("RUSTC", "wrapper"),
                                         ("CARGO_BUILD_RUSTC", "wrapper")])
def test_a_setting_left_in_the_terminal_does_not_reach_the_steps(repo, tmp_path, name, value):
    """A MODULE_TIMEOUT_SECONDS left in the terminal would replace the timeout of each GCL module
    (greycat_test_parallel.sh), a PYTEST_PLUGINS would load a plugin into every pytest step, a NEXTEST_RETRIES would
    count a bridge test that failed then passed as passed ("flaky"), a NEXTEST_PROFILE would replace the profile and its
    timeouts; every NEXTEST_ variable goes, whatever its name (NEXTEST_TEST_THREADS). RUSTFLAGS can set a --cfg, and so
    can a wrapper of the compiler or another compiler, a CARGO_PROFILE_ setting changes the build, a runner of the
    target wraps every test binary: the script unsets them, as it does PYTEST_ADDOPTS."""
    p = plan(tmp_path, f"step one pytest . \"echo \\\"seen: [${{{name}-none}}]\\\"; "
                       "echo 'collected 1 item'; echo '1 passed in 0.00s'\"")
    done = verify(repo, tmp_path, p, **{name: value})
    assert done.returncode == 0, done.stderr
    assert "seen: [none]" in (tmp_path / "logs" / "one.log").read_text()


def test_every_step_takes_the_python_of_uv_whatever_ran_before_it(repo, tmp_path):
    """uv takes a managed Python when it finds one, otherwise the system one: without a setting, a step of the quick
    tier would run under the system Python, with the COLUMNS of the terminal. Each step, run alone or after the others,
    receives the same Python (UV_PYTHON, managed Python only), without COLUMNS or LINES, whatever the terminal or a
    variable of the user has set."""
    p = plan(tmp_path, "step one pytest . \"echo \\\"python=[${UV_PYTHON-}] preference=[${UV_PYTHON_PREFERENCE-}] "
                       "columns=[${COLUMNS-none}] lines=[${LINES-none}]\\\"; echo 'collected 1 item'; echo '1 passed in 0.00s'\"")
    done = verify(repo, tmp_path, p, UV_PYTHON="3.13", UV_PYTHON_PREFERENCE="system", COLUMNS="80", LINES="24")
    assert done.returncode == 0, done.stderr
    log = (tmp_path / "logs" / "one.log").read_text()
    assert "python=[3.15] preference=[only-managed] columns=[none] lines=[none]" in log, log
    # no step chooses its own Python: the common setting is the only one
    for level in ("quick", "full"):
        listing = subprocess.run(["bash", str(SCRIPT), level, "--list"], capture_output=True, text=True, check=True).stdout
        assert "--python" not in listing, listing


def test_a_files_folder_already_there_stops_before_any_step_and_is_kept(repo, tmp_path):
    files = repo / "extensions" / "sparql" / "server" / "files"
    files.mkdir()
    (files / "report.pdf").write_text("to keep")
    p = plan(tmp_path, f"step one pytest . \"{marker(tmp_path, 'one')}; echo 'collected 1 item'; echo '1 passed in 0.1s'\"")
    done = verify(repo, tmp_path, p)
    assert done.returncode == 1 and "extensions/sparql/server/files already exists" in done.stderr
    assert (files / "report.pdf").read_text() == "to keep"
    assert not (tmp_path / "one").exists()


def test_a_missing_cargo_toml_is_said(repo, tmp_path):
    (repo / "extensions" / "sparql" / "bridge" / "Cargo.toml").unlink()
    p = plan(tmp_path, "step one pytest . \"echo 'collected 1 item'; echo '1 passed in 0.1s'\"")
    done = verify(repo, tmp_path, p)
    assert done.returncode == 1 and "Cargo.toml cannot be read" in done.stderr


# --- two verifications at the same time --------------------------------------------------------------------------------

def test_two_runs_at_the_same_time_from_two_copies_each_read_their_own_numbers(tmp_path):
    """Two `verify.sh quick` started at the same time from two working copies must each give their own numbers. Two
    outputs sent to the same file, opened by two ">", overwrite each other, which the script cannot help; but it must
    share no state: here, each step writes its number into a fixed-name file of the temporary folder, waits for the
    other run, then reads it back. With a common temporary folder, one reads the number of the other. Each run has its
    own, removed at the end, and its summary in its own log folder."""
    shared = tmp_path / "shared-tmp"
    shared.mkdir()
    runs = {}
    for name, number in (("a", 25), ("b", 28)):
        root = tmp_path / name
        root.mkdir()
        copy = make_repo(root)
        # the step writes its number, waits until the other run has written its own, then reads it back
        step = (f"step one pytest . \"echo {number} > \\$TMPDIR/number; touch {shared}/{name}.ready; "
                f"for _ in \\$(seq 100); do [ -e {shared}/a.ready ] && [ -e {shared}/b.ready ] && break; sleep 0.1; done; sleep 0.3; "
                f"echo \\\"collected \\$(cat \\$TMPDIR/number) items\\\"; echo \\\"\\$(cat \\$TMPDIR/number) passed in 0.10s\\\"\"")
        runs[name] = (number, root, verify(copy, root, plan(root, step), wait=False, TMPDIR=str(shared)))
    for name, (number, root, running) in runs.items():
        out, err = running.communicate(timeout=60)
        assert running.returncode == 0, err
        assert f"ok: {number} tests" in out, out
        summary = (root / "logs" / "summary.txt").read_text()
        assert f"{number} tests" in summary and "passed" in summary, summary
    # the folders of the runs are removed: nothing but the markers stays in the shared folder
    assert sorted(p.name for p in shared.iterdir()) == ["a.ready", "b.ready"]


def test_a_step_that_leaves_a_process_behind_fails_and_the_process_is_stopped(repo, tmp_path):
    """A test that leaves a process behind it is a broken test: the step fails, and the process is stopped and named
    in the log."""
    pid_file = tmp_path / "pid"
    p = plan(tmp_path, f"step one pytest . \"sleep 300 & echo \\$! > {pid_file}; echo 'collected 1 item'; echo '1 passed in 0.1s'\"",
             f"step two pytest . \"{marker(tmp_path, 'two')}; echo 'collected 1 item'; echo '1 passed in 0.1s'\"")
    done = verify(repo, tmp_path, p)
    assert done.returncode == 1 and "FAILURE of step one" in done.stderr and "outlived it" in done.stderr, done.stderr
    pid = int(pid_file.read_text())
    deadline = time.time() + 10
    while alive(pid) and time.time() < deadline:
        time.sleep(0.1)
    assert not alive(pid)
    assert "sleep 300" in (tmp_path / "logs" / "one.log").read_text()
    assert not (tmp_path / "two").exists()


# --- processes left in a new session, number of collected tests --------------------------------------------------------

LEAVE = """import subprocess, sys
# a forgotten test server, started the way the real test GreyCats are: in a new session
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(97)"], start_new_session=True)
open(sys.argv[1], "w").write(str(child.pid))
"""


def test_a_process_left_in_a_new_session_fails_the_step_and_is_stopped(repo, tmp_path):
    """A child started in a new session (`start_new_session=True`) changes group: looking for the remaining processes
    in the group of the step alone would not see it. Each step carries a mark drawn at random, which the
    new session keeps: the child is seen, stopped, and the step fails."""
    import sys
    script, pid_file = tmp_path / "leave.py", tmp_path / "pid"
    script.write_text(LEAVE)
    p = plan(tmp_path, f"step one pytest . \"{sys.executable} {script} {pid_file}; echo 'collected 1 item'; echo '1 passed in 0.1s'\"",
             f"step two pytest . \"{marker(tmp_path, 'two')}; echo 'collected 1 item'; echo '1 passed in 0.1s'\"")
    done = verify(repo, tmp_path, p)
    pid = int(pid_file.read_text())
    try:
        assert done.returncode == 1 and "FAILURE of step one" in done.stderr and "outlived it" in done.stderr, done.stderr
        deadline = time.time() + 10
        while alive(pid) and time.time() < deadline:
            time.sleep(0.1)
        assert not alive(pid)
        assert "time.sleep(97)" in (tmp_path / "logs" / "one.log").read_text()
        assert not (tmp_path / "two").exists()
    finally:
        if alive(pid):
            os.kill(pid, signal.SIGKILL)


def test_the_mark_goes_through_a_new_session(tmp_path):
    """The mark goes through the environment: a child started in a new session keeps it."""
    import sys
    done = subprocess.run([sys.executable, "-c", "import os, subprocess, sys; print(subprocess.run([sys.executable, '-c', "
                           "'import os; print(os.environ.get(\"VERIFY_STEP_MARK\"), os.getsid(0) == os.getpid())'], "
                           "start_new_session=True, capture_output=True, text=True).stdout)"],
                          env={**os.environ, "VERIFY_STEP_MARK": "test-mark"}, capture_output=True, text=True, check=True)
    assert done.stdout.split() == ["test-mark", "True"]


def test_a_pytest_step_that_does_not_say_how_many_tests_it_collected_fails(repo, tmp_path):
    """In -q, pytest does not write how many tests it collected. A test that ends the session (`pytest.exit`, code 0)
    skips the rest of the suite: one test reported out of three collected, step passed without this number. Every
    pytest step must give this number, and it must equal that of the reported tests."""
    quiet = plan(tmp_path, "step one pytest . \"echo '1 passed in 0.1s'\"")
    done = verify(repo, tmp_path, quiet)
    assert done.returncode == 1 and "how many tests pytest collected" in done.stderr
    lost = plan(tmp_path, "step one pytest . \"echo 'collected 3 items'; echo '1 passed in 0.1s'\"")
    done = verify(repo, tmp_path, lost)
    assert done.returncode == 1 and "3 tests collected, 1 reported" in done.stderr


def test_no_step_of_the_real_plans_runs_in_quiet_mode():
    for level in ("quick", "full"):
        done = subprocess.run(["bash", str(SCRIPT), level, "--list"], capture_output=True, text=True, check=True)
        steps = [line for line in done.stdout.splitlines() if "pytest" in line]
        assert len(steps) >= (4 if level == "quick" else 9), steps
        for line in steps:
            assert " -q " not in line and " -q\"" not in line, line


# --- processes with an explicit environment, package versions ---------------------------------------------------------------

LEAVE_EXPLICIT = """import os, subprocess, sys
# like start() in test_run.py: an explicit environment, without the mark of the step, and a new session
where = sys.argv[2]
cwd = {"temporary": os.environ["TMPDIR"], "basetemp": os.environ.get("VERIFY_BASETEMP_DIR")}.get(where)
out = None if where == "output" else subprocess.DEVNULL
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(97)"], env={"PATH": os.environ["PATH"]},
                         start_new_session=True, cwd=cwd, stdout=out, stderr=out)
open(sys.argv[1], "w").write(str(child.pid))
"""


@pytest.mark.parametrize("where", ["output", "temporary", "basetemp"],
                         ids=["inherited output", "temporary folder of the step", "folder of VERIFY_BASETEMP_DIR"])
def test_a_process_with_an_explicit_environment_in_a_new_session_fails_the_step(repo, tmp_path, where):
    """The mark of the step goes through the environment. A child started with an explicit environment and a new
    session (the form of the run.sh tests, and of the steps of a fake verification) does not carry it. It is found
    through the log of the step that it holds open (its inherited output), or through its current folder under the
    temporary folder of the run or under the folder of the run in VERIFY_BASETEMP_DIR, where the verify-scripts step
    puts the folders of its tests (output closed, like a test server)."""
    import sys
    script, pid_file = tmp_path / "leave.py", tmp_path / "pid"
    script.write_text(LEAVE_EXPLICIT)
    base = tmp_path / "base"
    base.mkdir()
    p = plan(tmp_path, f"step one pytest . \"{sys.executable} {script} {pid_file} {where}; echo 'collected 1 item'; echo '1 passed in 0.1s'\"",
             f"step two pytest . \"{marker(tmp_path, 'two')}; echo 'collected 1 item'; echo '1 passed in 0.1s'\"")
    done = verify(repo, tmp_path, p, VERIFY_BASETEMP_DIR=str(base))
    pid = int(pid_file.read_text())
    try:
        assert done.returncode == 1 and "FAILURE of step one" in done.stderr and "outlived it" in done.stderr, done.stderr
        deadline = time.time() + 10
        while alive(pid) and time.time() < deadline:
            time.sleep(0.1)
        assert not alive(pid)
        assert "time.sleep(97)" in (tmp_path / "logs" / "one.log").read_text()
        assert not (tmp_path / "two").exists()
    finally:
        if alive(pid):
            os.kill(pid, signal.SIGKILL)


def test_a_process_of_the_user_outside_the_step_is_left_alone(repo, tmp_path):
    """A process of the workstation started during the step, outside its paths, is neither counted nor
    stopped, even with its current folder in VERIFY_BASETEMP_DIR (which may be /tmp): only the folder that the run makes
    inside it is searched, and removed at the end."""
    import sys
    outside = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], cwd=tmp_path, start_new_session=True,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        p = plan(tmp_path, "step one pytest . \"sleep 1; echo 'collected 1 item'; echo '1 passed in 0.1s'\"")
        done = verify(repo, tmp_path, p, VERIFY_BASETEMP_DIR=str(tmp_path))
        assert done.returncode == 0, done.stderr
        assert outside.poll() is None
        assert list(tmp_path.glob("verify.*")) == []
    finally:
        outside.kill()
        outside.wait()


def test_every_python_package_of_the_steps_has_its_version_and_the_tools_use_their_lock():
    """Without a version, pytest, boto3, rdflib and pyyaml would be downloaded at the latest version of the day. Each
    package passed by --with has its version, and the steps in the tools folders take the packages of the automate
    from their uv.lock (`uv run --locked`), whose hashes uv checks."""
    for level in ("quick", "full"):
        done = subprocess.run(["bash", str(SCRIPT), level, "--list"], capture_output=True, text=True, check=True)
        for line in done.stdout.splitlines():
            for package in re.findall(r"--with(?:=| )(\S+)", line):
                assert re.fullmatch(r"[a-z0-9-]+==[0-9][0-9.]*", package), line
            if "(cd extensions/sparql/tools " in line:
                assert "uv run --locked " in line and "boto3" not in line and "pyoxigraph" not in line, line


# --- the search for leftover processes, on Linux ---------------------------------------------------------------------------

SEARCH = ("proc_numbers", "marked", "left_behind", "strays")


def search_functions(fake_proc):
    """The search functions of verify.sh, as they are, with /proc replaced by a sample folder."""
    text = SCRIPT.read_text()
    parts = []
    for name in SEARCH:
        if f"\n{name}() {{\n" not in text:
            continue  # a search function absent from verify.sh is left out
        start = text.index(f"\n{name}() {{\n") + 1
        parts.append(text[start:text.index("\n}\n", start) + 3])
    return "".join(parts).replace("/proc/", f"{fake_proc}/").replace("/proc[", f"{fake_proc}[")


def fake_proc_tree(root, processes, descriptors, own, base, log, mark):
    """A /proc in the Linux format: NUMBER/environ with null bytes, NUMBER/cwd and NUMBER/fd/N as symbolic links.
    Four processes carry a trace of the step: 501 the mark, 502 a current folder under `own`, 503 the log, 504 a
    current folder under `base`."""
    (root / "self").mkdir(parents=True)
    (root / "self" / "environ").write_bytes(b"A=1\0")
    for number in range(1000, 1000 + processes):
        (root / str(number) / "fd").mkdir(parents=True)
        (root / str(number) / "environ").write_bytes(b"PATH=/usr/bin\0HOME=/srv/test\0VERIFY_STEP_MARK=other\0")
        os.symlink("/srv/test/project", root / str(number) / "cwd")
        for fd in range(descriptors):
            os.symlink(f"/srv/test/file.{fd}", root / str(number) / "fd" / str(fd))
    for number, environ, cwd, fd in ((501, f"VERIFY_STEP_MARK={mark}", "/srv/test", "/dev/null"),
                                     (502, "A=1", f"{own}/pytest-0/test", "/dev/null"),
                                     (503, "A=1", "/srv/test", log),
                                     (504, "A=1", f"{base}/verify-scripts/test", "/dev/null")):
        (root / str(number) / "fd").mkdir(parents=True)
        (root / str(number) / "environ").write_bytes(environ.encode() + b"\0")
        os.symlink(cwd, root / str(number) / "cwd")
        os.symlink(fd, root / str(number) / "fd" / "1")


def test_the_linux_search_runs_a_fixed_number_of_commands(tmp_path):
    """On Linux, one command per process and per descriptor would make 6,000 commands for 100 processes of 60
    descriptors, several times per step. Each search is one command for all processes: the number of commands does not
    depend on the number of processes."""
    proc = tmp_path / "proc"
    own, base, log, mark = "/tmp/verify.AbC[1]", "/srv/job/verify-tmp.x?Y", "/tmp/logs/one.log", "0123456789abcdef"
    fake_proc_tree(proc, 40, 15, own, base, log, mark)
    shims = tmp_path / "shims"
    shims.mkdir()
    launched = tmp_path / "commands.txt"
    for name in ("tr", "grep", "readlink", "find", "sed", "sort"):
        real = shutil.which(name, path="/usr/bin:/bin")
        (shims / name).write_text(f'#!/bin/sh\necho {name} >> "{launched}"\nexec {real} "$@"\n')
        (shims / name).chmod(0o755)
    script = (search_functions(proc) + f"own_real='{own}'\nbase_real='{base}'\nstep_log='{log}'\nmark='{mark}'\nstrays\n")
    done = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60,
                          env={"PATH": f"{shims}:/usr/bin:/bin", "HOME": str(tmp_path)})
    assert done.returncode == 0, done.stderr
    assert done.stdout.split() == ["501", "502", "503", "504"], done.stdout
    commands = launched.read_text().split()
    assert len(commands) <= 10, f"{len(commands)} commands for 44 processes: {sorted(set(commands))}"


def test_a_process_of_the_user_started_in_the_repository_during_the_step_is_left_alone(repo, tmp_path):
    """The remaining form (explicit environment, new session, output closed,
    current folder in the repository) has no trace of its own to the step. The repository folder is not one: a terminal
    or an editor open in the repository during the step also has its current folder there. This process, started during
    the step from the repository, outside the environment of the step, is neither counted nor stopped
    (docs/verification.md)."""
    import sys
    started = tmp_path / "started"
    p = plan(tmp_path, f"step one pytest . \"touch {started}; sleep 2; echo 'collected 1 item'; echo '1 passed in 0.1s'\"")
    running = verify(repo, tmp_path, p, wait=False)
    outside = None
    try:
        for _ in range(100):
            if started.exists():
                break
            time.sleep(0.1)
        outside = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], cwd=repo,
                                   env={"PATH": os.environ["PATH"]}, start_new_session=True,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        out, err = running.communicate(timeout=120)
        assert running.returncode == 0, err
        assert outside.poll() is None
    finally:
        if running.poll() is None:
            running.kill()
        if outside is not None:
            outside.kill()
            outside.wait()


# --- the groups of the continuous integration ------------------------------------------------------------------------------

def listed(level, *args):
    done = subprocess.run(["bash", str(SCRIPT), level, *args], capture_output=True, text=True, check=True)
    return done.stdout.splitlines()


@pytest.mark.parametrize("level", ["quick", "full"])
def test_the_groups_cover_every_step_of_the_tier_once(level):
    """Each job of the continuous integration runs one group: the union of the groups is exactly the tier, with no
    duplicate and no omission, in the order of the tier, and each group has at least one step."""
    steps = [line.split()[0] for line in listed(level, "--list")]
    groups = {line.split()[0]: line.split()[1:] for line in listed(level, "--groups")}
    union = [step for members in groups.values() for step in members]
    assert sorted(union) == sorted(steps) and len(union) == len(set(union))
    for name, members in groups.items():
        assert members, name
        assert members == [step for step in steps if step in members], name
        assert [line.split()[0] for line in listed(level, "--group", name, "--list")] == members
    assert set(groups) <= {"greycat", "tools", "tools-store", "bridge", "bridge-stack", "bridge-debug", "deploy", "other"}


def test_the_groups_of_the_two_tiers():
    """At the quick tier, only four groups have steps; each group that starts the optimised bridge builds it first:
    the bridge group in its build step, the bridge-stack, tools and tools-store groups in their first step."""
    quick = {line.split()[0]: line.split()[1:] for line in listed("quick", "--groups")}
    full = {line.split()[0]: line.split()[1:] for line in listed("full", "--groups")}
    assert list(quick) == ["greycat", "bridge", "deploy", "other"]
    assert list(full) == ["greycat", "tools", "tools-store", "bridge", "bridge-stack", "bridge-debug", "deploy", "other"]
    # the checks of the bridge sources come first: they take seconds, the builds minutes
    assert full["bridge"][:3] == quick["bridge"][:3] == ["format", "clippy", "build"]
    # the local walkthrough builds its own bridge in its copy: it goes with the shortest group
    assert full["greycat"] == ["greycat", "greycat-hello", "greycat-metrics", "walkthrough"]
    assert quick["greycat"] == ["greycat", "greycat-hello", "greycat-metrics"]
    assert full["bridge"] == ["format", "clippy", "build", "conformance-build", "conformance-tests", "smoke-test", "bridge"]
    assert full["bridge-stack"][0] == "integration"
    assert full["bridge-stack"][1:] == [line.split()[0] for line in listed("full", "--list") if line.startswith("conformance-")
                                        and "run_local.sh" in line]
    for group, step in (("tools", "tools"), ("tools-store", "tools-store"), ("bridge-stack", "integration")):
        line = [line for line in listed("full", "--group", group, "--list") if line.split()[0] == step][0]
        assert "(cd ../bridge && cargo build --release) && " in line, line


def test_a_broken_command_of_the_local_walkthrough_fails_its_step(repo, tmp_path):
    """The walkthrough step, with its real command, on a copy of deployment.md where one command is broken: the step
    fails, and its failure names the broken command. Every installation command of the walkthrough is broken, so the
    first block run fails whatever the machine, before anything is downloaded."""
    root = HERE.parent
    listed_step = [line for line in listed("full", "--list") if line.split()[0] == "walkthrough"]
    assert len(listed_step) == 1, listed_step
    command = re.fullmatch(r"walkthrough +\(cd \. && (.*)\)", listed_step[0]).group(1)
    text = (root / "extensions" / "sparql" / "docs" / "deployment.md").read_text()
    assert text.count("./scripts/install_greycat.sh\n") == 2
    broken = tmp_path / "deployment.md"
    broken.write_text(text.replace("./scripts/install_greycat.sh\n", "./scripts/no_such_installer.sh\n"))
    p = plan(tmp_path, f'step walkthrough pytest . "cd {root} && WALKTHROUGH_DOCUMENT={broken} {command}" greycat')
    # the real uv, ahead of the fake one
    real = tmp_path / "real-uv"
    real.mkdir()
    os.symlink(shutil.which("uv"), real / "uv")
    done = verify(repo, tmp_path, p, path=f"{real}:{tools(tmp_path)}")
    assert done.returncode == 1, done.stdout + done.stderr
    assert "FAILURE of step walkthrough" in done.stderr
    assert "./scripts/no_such_installer.sh` failed" in done.stderr, done.stderr


def group_repo(tmp_path):
    """The fake repository, with what the real plan reads (the pyoxigraph version), and a fake cargo that reports
    tests."""
    root = make_repo(tmp_path)
    (root / "extensions" / "sparql" / "tools").mkdir()
    (root / "extensions" / "sparql" / "tools" / "pyproject.toml").write_text('dependencies = ["pyoxigraph==0.5.0"]\n')
    fakes = tmp_path / "cargo-test"
    fakes.mkdir()
    (fakes / "cargo").write_text(f"#!/bin/sh\necho \"$*\" >> {tmp_path / 'cargo.txt'}\n"
                                 f"echo \"$UV_PYTHON $UV_PYTHON_PREFERENCE ${{COLUMNS-unset}} ${{LINES-unset}}\" > {tmp_path / 'python.txt'}\n"
                                 "echo '     Summary [   0.100s] 3 tests run: 3 passed, 0 skipped'\n")
    (fakes / "cargo").chmod(0o755)
    return root, f"{fakes}:{tools(tmp_path)}"


def test_a_group_passes_whole_and_its_final_line_says_the_tier_and_the_group(tmp_path):
    """A group is not a partial verification: it returns 0, and its final line gives the tier, the group, "N
    steps of N in the group", and that the tier passes only when each group passes."""
    root, path = group_repo(tmp_path)
    env = {"PATH": path, "HOME": os.environ.get("HOME", "/tmp"), "VERIFY_LOGS_DIR": str(tmp_path / "logs"),
           "VERIFY_FREE_DISK_GIB": "0", "COLUMNS": "80", "LINES": "24"}
    done = subprocess.run(["bash", str(root / "scripts" / "verify.sh"), "full", "--group", "bridge-debug"],
                          env=env, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stdout + done.stderr
    # the prerequisites ask cargo whether rustfmt and clippy run, then the group runs its single step
    assert (tmp_path / "cargo.txt").read_text().splitlines() == ["fmt --version", "clippy --version",
                                                                  "nextest run --profile debug"]
    # each group starts from a new machine: it takes the same Python as the tier in one go, without COLUMNS
    assert (tmp_path / "python.txt").read_text().split() == ["3.15", "only-managed", "unset", "unset"]
    total = len(listed("full", "--list"))
    headline = (f"full verification, group bridge-debug, 1 step of 1 in the group: passed. The tier, {total} steps "
                "in 8 groups (greycat tools tools-store bridge bridge-stack bridge-debug deploy other), passes only when each group passes")
    assert headline in done.stdout
    assert "PARTIAL" not in done.stdout + done.stderr
    assert headline in (tmp_path / "logs" / "summary.txt").read_text()


def test_a_failing_step_of_a_group_says_how_to_replay_the_group(repo, tmp_path):
    p = plan(tmp_path, "step one pytest . \"echo 'collected 1 item'; echo '1 failed in 0.1s'\" bridge")
    done = verify(repo, tmp_path, p, "--group", "bridge")
    assert done.returncode == 1
    assert "scripts/verify.sh quick --group bridge" in done.stderr


def test_a_group_under_a_test_plan_is_partial(repo, tmp_path):
    p = plan(tmp_path, *(f"step {n} pytest . \"{marker(tmp_path, n)}; echo 'collected 1 item'; echo '1 passed in 0.1s'\" {g}"
                         for n, g in (("one", "bridge"), ("two", "other"), ("three", "bridge"))))
    done = verify(repo, tmp_path, p, "--group", "bridge", accept=False)
    assert done.returncode == 3, done.stdout + done.stderr
    assert "PARTIAL verification of the quick tier, group bridge, 2 steps of 2 in the group from the test plan" in done.stdout
    assert sorted(f.name for f in tmp_path.iterdir() if f.name in ("one", "two", "three")) == ["one", "three"]


@pytest.mark.parametrize("args, said", [
    (("quick", "--group", "no-such-group"), "unknown group 'no-such-group'"),
    (("quick", "--group", "tools"), "group tools has no step at the quick tier"),
    (("quick", "--group", "bridge-debug", "--list"), "group bridge-debug has no step at the quick tier"),
], ids=["unknown", "tools at the quick tier", "bridge-debug at the quick tier"])
def test_an_unknown_group_or_a_group_without_step_is_refused(args, said):
    done = subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True, timeout=60)
    assert done.returncode == 2 and said in done.stderr, done.stderr


@pytest.mark.parametrize("extra", [("--step", "guard"), ("--from", "guard"), ("--accept-partial",)],
                         ids=["step", "resume", "local mode"])
def test_a_group_does_not_go_with_a_reduction_nor_the_local_mode(repo, tmp_path, extra):
    p = plan(tmp_path, f"step guard pytest . \"{marker(tmp_path, 'guard')}; echo 'collected 1 item'; echo '1 passed in 0.1s'\" other")
    done = verify(repo, tmp_path, p, "--group", "other", *extra, accept=False, VERIFY_PLAN="" if extra[0] == "--accept-partial" else str(p))
    assert done.returncode == 1, done.stdout + done.stderr
    assert "be combined with" in done.stderr
    assert not (tmp_path / "guard").exists()


def test_a_step_in_an_undeclared_group_is_refused(repo, tmp_path):
    p = plan(tmp_path, f"step one pytest . \"{marker(tmp_path, 'one')}; echo 'collected 1 item'; echo '1 passed in 0.1s'\" elsewhere")
    done = verify(repo, tmp_path, p)
    assert done.returncode == 1 and "is not in CI_GROUPS" in done.stderr
    assert not (tmp_path / "one").exists()


# --- fail fast in each suite (docs/verification.md, "Fail fast in the tests") ---------------------------------------

@pytest.mark.parametrize("summary, said", [
    ("     Summary [  30.002s] 7 tests run: 5 passed, 1 failed, 1 timed out, 2 skipped", "step one: 2 failed"),
    ("     Summary [   3.021s] 2/9 tests run: 1 passed, 1 failed, 1 skipped", "step one: 8 failed"),
    ("     Summary [  30.002s] 4 tests run: 3 passed (1 slow), 1 timed out, 0 skipped", "step one: 1 failed"),
], ids=["failure and timeout", "stop at the first failure", "timeout alone"])
def test_a_rust_test_over_its_timeout_or_not_run_is_a_failure(repo, tmp_path, summary, said):
    """cargo-nextest counts a test stopped at its timeout apart ("timed out"), and does not start the next ones after
    the first failure ("2/9 tests run"): each test to run that did not pass is a failure, even under a code 0."""
    p = plan(tmp_path, f"step one cargo . \"echo '{summary}'\"",
             f"step two pytest . \"{marker(tmp_path, 'two')}; echo 'collected 1 item'; echo '1 passed in 0.1s'\"")
    done = verify(repo, tmp_path, p)
    assert done.returncode == 1 and said in done.stderr, done.stderr
    assert not (tmp_path / "two").exists()


def test_a_greycat_launch_over_its_timeout_is_stopped_and_fails(repo, tmp_path):
    """GreyCat has no timeout per test: a run of `greycat test` that goes over its own is stopped, and the step
    fails with the reason. The fake run sleeps 97 s; the test timeout is 1 s."""
    p = plan(tmp_path, "step one greycat . \"sleep 97; echo 'tests success: 7, failed: 0, skipped: 0'\"",
             f"step two pytest . \"{marker(tmp_path, 'two')}; echo 'collected 1 item'; echo '1 passed in 0.1s'\"")
    started = time.monotonic()
    done = verify(repo, tmp_path, p, VERIFY_GREYCAT_TIMEOUT_SECONDS="1")
    assert done.returncode == 1 and "timeout of 1 s exceeded" in done.stderr, done.stderr
    assert time.monotonic() - started < 60
    assert not (tmp_path / "two").exists()


def test_a_greycat_launch_within_its_timeout_leaves_no_watchdog(repo, tmp_path):
    """The timeout watchdog leaves with the step: no sleep of the timeout stays, and the next step runs at once.
    Without that, a watchdog that slept through the whole timeout in one sleep would stay behind on Linux."""
    p = plan(tmp_path, "step one greycat . \"echo 'tests success: 7, failed: 0, skipped: 0'\"",
             f"step two pytest . \"{marker(tmp_path, 'two')}; echo 'collected 1 item'; echo '1 passed in 0.1s'\"")
    started = time.monotonic()
    done = verify(repo, tmp_path, p, VERIFY_GREYCAT_TIMEOUT_SECONDS="1000")
    assert done.returncode == 0, done.stderr
    assert time.monotonic() - started < 30
    assert (tmp_path / "two").exists()
    listing = subprocess.run(["ps", "-axww", "-o", "command="], capture_output=True, text=True, check=True).stdout
    assert "sleep 1000" not in listing


@pytest.mark.parametrize("value", ["0", "abc", ""], ids=["zero", "text", "empty"])
def test_a_wrong_greycat_timeout_stops_before_any_step(repo, tmp_path, value):
    p = plan(tmp_path, f"step one pytest . \"{marker(tmp_path, 'one')}; echo 'collected 1 item'; echo '1 passed in 0.1s'\"")
    done = verify(repo, tmp_path, p, VERIFY_GREYCAT_TIMEOUT_SECONDS=value)
    assert done.returncode == 1 and "VERIFY_GREYCAT_TIMEOUT_SECONDS" in done.stderr
    assert not (tmp_path / "one").exists()


def test_a_check_of_the_sources_over_its_timeout_is_stopped_and_fails(repo, tmp_path):
    """A check of the bridge sources (kind lint) has no test to time: it has its own timeout. The fake check sleeps
    97 s; the test timeout is 1 s."""
    p = plan(tmp_path, "step one lint . \"sleep 97\"",
             f"step two pytest . \"{marker(tmp_path, 'two')}; echo 'collected 1 item'; echo '1 passed in 0.1s'\"")
    started = time.monotonic()
    done = verify(repo, tmp_path, p, VERIFY_LINT_TIMEOUT_SECONDS="1")
    assert done.returncode == 1 and "timeout of 1 s exceeded: the check was stopped" in done.stderr, done.stderr
    assert time.monotonic() - started < 60
    assert not (tmp_path / "two").exists()


@pytest.mark.parametrize("value", ["0", "abc", ""], ids=["zero", "text", "empty"])
def test_a_wrong_check_timeout_stops_before_any_step(repo, tmp_path, value):
    p = plan(tmp_path, f"step one pytest . \"{marker(tmp_path, 'one')}; echo 'collected 1 item'; echo '1 passed in 0.1s'\"")
    done = verify(repo, tmp_path, p, VERIFY_LINT_TIMEOUT_SECONDS=value)
    assert done.returncode == 1 and "VERIFY_LINT_TIMEOUT_SECONDS" in done.stderr
    assert not (tmp_path / "one").exists()


@pytest.mark.parametrize("component", ["fmt", "clippy"])
def test_a_missing_rustfmt_or_clippy_stops_before_any_step(repo, tmp_path, component):
    """Without the rustfmt or clippy component, `cargo fmt` or `cargo clippy` does not run: the prerequisites stop
    everything before the first step, saying which component to install."""
    fakes = tmp_path / "cargo-without"
    fakes.mkdir()
    (fakes / "cargo").write_text(f'#!/bin/sh\n[ "$1 $2" = "{component} --version" ] && exit 1\nexit 0\n')
    (fakes / "cargo").chmod(0o755)
    p = plan(tmp_path, f"step one pytest . \"{marker(tmp_path, 'one')}; echo 'collected 1 item'; echo '1 passed in 0.1s'\"")
    done = verify(repo, tmp_path, p, path=f"{fakes}:{tools(tmp_path)}")
    tool = "rustfmt" if component == "fmt" else "clippy"
    assert done.returncode == 1, done.stdout + done.stderr
    assert f"cargo {component} does not run ({tool} missing)" in done.stderr, done.stderr
    assert f"rustup component add {tool}" in done.stderr, done.stderr
    assert not (tmp_path / "one").exists()


# A tiny crate for the format and clippy steps, with the real cargo. Each case gives its files: clean; badly
# formatted; a clippy warning (two nested `if`, clippy::collapsible_if) in the program; the same warning in an
# integration test only, which only `--all-targets` reads. Each source is formatted as cargo fmt writes it, except
# that of the format case.
CLEAN = 'fn main() {\n    println!("checked");\n}\n'
NESTED = ("    let count = std::env::args().count();\n    if count > 0 {\n        if count > 1 {\n"
          '            println!("{count}");\n        }\n    }\n')
CRATES = {
    "clean": ({"src/main.rs": CLEAN}, None),
    "format": ({"src/main.rs": 'fn main() {   println!("checked");}\n'}, "format"),
    "clippy": ({"src/main.rs": "fn main() {\n" + NESTED + "}\n"}, "clippy"),
    "clippy in a test": ({"src/main.rs": CLEAN, "tests/t.rs": "#[test]\nfn nested() {\n" + NESTED + "}\n"}, "clippy"),
}


def source_checks():
    """The format and clippy steps of the real quick plan, as `--list` prints them: (name, folder, command)."""
    found = []
    for line in listed("quick", "--group", "bridge", "--list"):
        name, rest = line.split(None, 1)
        if name in ("format", "clippy"):
            folder, command = re.fullmatch(r"\(cd (\S+) && (.*)\)", rest).groups()
            found.append((name, folder, command))
    return found


# The real cargo builds the tiny crate: 90 s leaves room on a loaded machine, and the verification under test bounds
# each check itself (LINT_TIMEOUT_SECONDS).
@pytest.mark.timeout(90)
@pytest.mark.parametrize("crate", list(CRATES))
def test_a_formatting_difference_or_a_clippy_warning_fails_the_verification(repo, tmp_path, crate):
    """The format and clippy steps of the real plan, run as written with the real cargo on a tiny crate: a
    formatting difference fails the format step, and the clippy step does not start; a clippy warning fails the
    clippy step, in the program as in an integration test (--all-targets); a clean crate passes both."""
    files, failing = CRATES[crate]
    checks = source_checks()
    assert [name for name, _, _ in checks] == ["format", "clippy"]
    assert all(folder == "extensions/sparql/bridge" for _, folder, _ in checks)
    assert SCRIPT.read_text().count("\n  step format lint extensions/sparql/bridge ") == 1
    assert SCRIPT.read_text().count("\n  step clippy lint extensions/sparql/bridge ") == 1
    for tool in ("cargo", "cargo-nextest", "rustc", "uv", "curl", "gitleaks"):
        assert shutil.which(tool), f"{tool} not found: this test runs the real cargo fmt and cargo clippy"
    bridge = repo / "extensions" / "sparql" / "bridge"
    (bridge / "Cargo.toml").write_text('[package]\nname = "bridge"\nversion = "0.1.0"\nedition = "2024"\nrust-version = "1.88"\n')
    for name, text in files.items():
        (bridge / name).parent.mkdir(parents=True, exist_ok=True)
        (bridge / name).write_text(text)
    p = plan(tmp_path, *(f'step {name} lint {folder} "{command}"' for name, folder, command in checks))
    # the real tools, with the homes of rustup and cargo (set apart on the platform)
    homes = {name: os.environ[name] for name in ("RUSTUP_HOME", "CARGO_HOME") if name in os.environ}
    done = verify(repo, tmp_path, p, path=os.environ["PATH"], CARGO_TARGET_DIR=str(tmp_path / "target"), **homes)
    if failing is None:
        assert done.returncode == 0, done.stderr
        assert done.stdout.count("ok: checked") == 2, done.stdout
    else:
        assert done.returncode == 1, done.stdout
        assert f"FAILURE of step {failing}" in done.stderr, done.stderr
    if failing == "format":
        # cargo fmt says where the file differs: the step failed on the format, not on another cause
        assert "Diff in" in done.stderr, done.stderr
        assert "] clippy: (cd" not in done.stdout, done.stdout
    if failing == "clippy":
        assert "collapsible_if" in done.stderr or "can be collapsed" in done.stderr, done.stderr


def test_the_slow_tests_and_the_last_line_of_each_test_runner_are_in_the_output(repo, tmp_path):
    """Tests over 10 s are named, with their duration: pytest (--durations) and cargo-nextest (PASS lines). The last
    line of pytest and of cargo-nextest follows, with their own duration: the step less this one is its build."""
    p = plan(tmp_path,
             "step one pytest . \"echo 'collected 2 items'; echo '12.50s call     test_x.py::test_slow'; "
             "echo '==== 2 passed in 13.00s ===='\"",
             "step two cargo . \"echo '        PASS [  14.250s] (1/2) bridge::operations slow'; "
             "echo '        PASS [   0.010s] (2/2) bridge::operations fast'; "
             "echo '     Summary [  14.300s] 2 tests run: 2 passed, 0 skipped'\"")
    done = verify(repo, tmp_path, p)
    assert done.returncode == 0, done.stderr
    assert "slow: 12.50s call     test_x.py::test_slow" in done.stdout
    assert "slow: PASS [  14.250s] (1/2) bridge::operations slow" in done.stdout
    assert "slow: PASS [   0.010s]" not in done.stdout
    assert "\n    pytest: 2 passed in 13.00s\n" in done.stdout, done.stdout
    assert "\n    nextest: Summary [  14.300s] 2 tests run: 2 passed, 0 skipped\n" in done.stdout, done.stdout


def test_every_suite_of_the_tiers_stops_at_the_first_failure_and_has_a_timeout():
    """Each pytest suite of the tier passes -x and a timeout per test (pytest-timeout), each bridge suite goes through
    cargo-nextest (without --no-fail-fast), and none goes back to `cargo test`."""
    for level in ("quick", "full"):
        for line in listed(level, "--list"):
            if "pytest" in line:
                assert " -x " in line and " --timeout=30 " in line and "pytest-timeout==" in line, line
            assert "cargo test" not in line and "--no-fail-fast" not in line, line
        steps = {line.split()[0]: line for line in listed(level, "--list")}
        assert "cargo nextest run" in steps["bridge"]


# --- coverage of the test files (docs/verification.md, "Each test file runs once") ----------------------------------------

def coverage(tmp_path, files, *lines, ignored=(), contents=None, links=None):
    """The coverage check (`verify.sh _coverage`) on a fake git repository holding `files`, with the steps `lines` as
    its test plan, `contents[name]` written in the file of that name and `links[name]` a symbolic link to that target.
    The files are left untracked: a new test file counts before its first commit."""
    root = make_repo(tmp_path)
    subprocess.run(["git", "-C", str(root), "init", "-q"], check=True)
    for name in (*files, *ignored, *(contents or {})):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text((contents or {}).get(name, ""))
    # the version of pyoxigraph that the steps may pin, read where the plan reads it
    tools_project = root / "extensions" / "sparql" / "tools" / "pyproject.toml"
    if not tools_project.exists():
        tools_project.parent.mkdir(parents=True, exist_ok=True)
        tools_project.write_text('dependencies = ["pyoxigraph==0.5.3"]\n')
    for name, target in (links or {}).items():
        (root / name).symlink_to(target)
    if ignored:
        (root / ".gitignore").write_text("\n".join(ignored) + "\n")
    # without the global git settings of the workstation: their ignore file would leave out some of the fake files
    env = {"PATH": os.environ["PATH"], "HOME": os.environ.get("HOME", "/tmp"), "GIT_CONFIG_GLOBAL": "/dev/null",
           "VERIFY_PLAN": str(plan(tmp_path, *lines))}
    return subprocess.run(["bash", str(root / "scripts" / "verify.sh"), "_coverage"], env=env, capture_output=True,
                          text=True, timeout=60)


FILES = ("tests/test_a.py", "pkg/test_b.py", "pkg/test_c.py", "pkg/sub/test_d.py", "pkg/e_test.py",
         "server/src/x_test.gcl", "crate/tests/one.rs", "crate/tests/helpers/mod.rs")
# A pytest step is launched as the plan launches it, then given $PYTEST_OPTIONS (defined by verify.sh, which sources
# the plan).
UV = "uv run --with pytest==9.2.0 pytest"
STEPS = (f'step a pytest . "{UV} $PYTEST_OPTIONS" other "tests/test_a.py"',
         f'step pkg pytest pkg "{UV} $PYTEST_OPTIONS" other "./"',
         'step gcl greycat server "../scripts/greycat_test_parallel.sh 8" greycat "src/*_test.gcl"',
         'step rust cargo crate "cargo nextest run --release" bridge "tests/*.rs"',
         'step rust-debug cargo crate "cargo nextest run --profile debug" bridge-debug "rerun-of:rust"',
         'step check lint . "true" other')


def with_pkg(command=f"{UV} $PYTEST_OPTIONS", tests="./"):
    """STEPS, with the step of the folder pkg written otherwise."""
    return (*STEPS[:1], f'step pkg pytest pkg "{command}" other "{tests}"', *STEPS[2:])


def test_every_test_file_run_by_exactly_one_step_passes(tmp_path):
    """Each file is covered once; a folder covers the test files pytest collects under it, in a subfolder and named
    *_test.py too; a helper module of a Rust tests/ folder and an ignored file are not test files; a step that reruns
    another on purpose counts no file."""
    done = coverage(tmp_path, FILES, *STEPS, ignored=("pkg/work/test_ignored.py",))
    assert done.returncode == 0, done.stdout + done.stderr
    assert "coverage: 7 test files, each run by exactly one step of the full tier" in done.stdout


@pytest.mark.parametrize("files, steps, said", [
    ((*FILES, "scripts/test_new.py"), STEPS, "scripts/test_new.py is run by no step of the full tier"),
    (FILES, (*STEPS, f'step again pytest pkg "{UV} $PYTEST_OPTIONS" other "test_b.py"'),
     "pkg/test_b.py is run by 2 steps ( pkg again ): it would run 2 times"),
    (FILES, (*STEPS, f'step again pytest pkg "{UV} $PYTEST_OPTIONS" other "sub/test_d.py"'),
     "pkg/sub/test_d.py is run by 2 steps ( pkg again ): it would run 2 times"),
    (FILES, (*STEPS, f'step again pytest pkg "{UV} $PYTEST_OPTIONS" other "e_test.py"'),
     "pkg/e_test.py is run by 2 steps ( pkg again ): it would run 2 times"),
    (FILES, (*STEPS, f'step again pytest pkg "{UV} $PYTEST_OPTIONS" other "test_b*.py"'),
     "step again declares test_b*.py: a pytest step declares files and folders (DIR/), without a pattern"),
    (FILES, with_pkg(tests="./ !test_c.py"), "pkg/test_c.py is run by no step of the full tier"),
    (FILES, with_pkg(tests="!test_c.py ./"), "pkg/test_c.py is run by no step of the full tier"),
    ((*FILES, "scripts/test_é.py"), STEPS, "scripts/test_é.py is run by no step of the full tier"),
    (FILES, with_pkg(tests="./ !sub"), "step pkg declares !sub, which matches no test file of the repository"),
    (FILES, with_pkg(tests="./ !./test_c.py"), "step pkg declares !./test_c.py, which matches no test file of the repository"),
    (FILES, with_pkg(tests="./ !'test_c.py'"), "step pkg declares !'test_c.py', which matches no test file of the repository"),
    (FILES, with_pkg(tests="./ !test_c*"), "step pkg declares !test_c*: a pytest step declares files and folders"),
    (FILES, (f'step a pytest . "{UV} $PYTEST_OPTIONS" other "tests/test_a.py !tests/test_a.py"', *STEPS[1:]),
     "step a declares tests/test_a.py and !tests/test_a.py: a file is run or left out, not both"),
    (FILES, (*STEPS, f'step again pytest pkg "{UV} $PYTEST_OPTIONS" other "rerun-of:pkg"'),
     "step again declares rerun-of:pkg: a pytest step declares the files and folders it runs"),
    (FILES, (*STEPS, f'step only pytest pkg "{UV} $PYTEST_OPTIONS" other "!test_b.py"'),
     "step only runs tests but declares no test file"),
    ((*FILES, 'scripts/test_q"uote.py'), STEPS, 'scripts/test_q"uote.py is run by no step of the full tier'),
    ((*FILES, "scripts/test_back\\slash.py"), STEPS, "scripts/test_back\\slash.py is run by no step of the full tier"),
    (FILES, (*STEPS, f'step gone pytest . "{UV} $PYTEST_OPTIONS" other "tests/test_gone.py"'),
     "step gone declares tests/test_gone.py, which matches no test file of the repository"),
    (FILES, (*STEPS, f'step silent pytest . "{UV} $PYTEST_OPTIONS" other'), "step silent runs tests but declares no test file"),
    (FILES, (*STEPS[:4], 'step rust-debug cargo crate "cargo nextest run --profile debug" bridge-debug "rerun-of:nothing"', STEPS[5]),
     "step rust-debug reruns the tests of nothing, which is not a step of the full tier"),
], ids=["new file", "two steps", "subfolder in two steps", "*_test.py in two steps", "pattern", "left out",
        "left out before the folder", "non-ASCII name", "ignore a folder", "ignore ./name",
        "ignore a quoted name", "ignore a pattern", "run and left out", "rerun in a pytest step", "only an exclusion",
        "quote", "backslash", "missing file", "no declaration", "rerun of nothing"])
def test_a_test_file_run_by_no_step_or_by_two_fails_with_its_name(tmp_path, files, steps, said):
    done = coverage(tmp_path, files, *steps)
    assert done.returncode == 1, done.stdout + done.stderr
    assert f"verify: coverage: {said}" in done.stderr, done.stderr
    # one problem, or two when the fault also leaves a file to no step
    assert re.search(r"coverage of the test files: [12] problem\(s\), named above", done.stderr), done.stderr


@pytest.mark.parametrize("folder", ["build", "dist", "venv", "node_modules", "CVS", "_darcs", "{arch}", ".hidden", "x.egg"])
def test_a_test_file_in_a_folder_pytest_never_collects_fails(tmp_path, folder):
    done = coverage(tmp_path, (*FILES, f"pkg/{folder}/test_f.py"), *STEPS)
    assert done.returncode == 1, done.stdout + done.stderr
    assert f"verify: coverage: pkg/{folder}/test_f.py is in a folder that pytest never collects" in done.stderr, done.stderr


@pytest.mark.parametrize("command", [
    f"{UV} $PYTEST_OPTIONS --ignore=test_c.py", f"{UV} $PYTEST_OPTIONS --ignore test_c.py",
    f"{UV} $PYTEST_OPTIONS --ignore-glob=test_c*", f"{UV} $PYTEST_OPTIONS test_b.py", f"{UV} $PYTEST_OPTIONS e_test.py",
    f"{UV} $PYTEST_OPTIONS sub::x", f"{UV} $PYTEST_OPTIONS -k nothing", f"{UV} $PYTEST_OPTIONS --deselect=test_b.py::test_0",
    f"{UV} $PYTEST_OPTIONS -mslow", f"{UV} $PYTEST_OPTIONS -m slow", f"{UV} -n 2 $PYTEST_OPTIONS",
    f"{UV} $PYTEST_OPTIONS 2>&1 | tee x.log", f"{UV} $PYTEST_OPTIONS && true", f"{UV} $PYTEST_OPTIONS || true",
    f"{UV} $PYTEST_OPTIONS ; true", f"{UV} $PYTEST_OPTIONS &", f"{UV} $PYTEST_OPTIONS;",
    f"true # {UV} $PYTEST_OPTIONS", f"{UV} $PYTEST_OPTIONS\ntrue",
    f"{UV} $PYTEST_OPTIONS -x &true", f"{UV} $PYTEST_OPTIONS -xk nothing", f"{UV} $PYTEST_OPTIONS sub/",
    f"{UV} $PYTEST_OPTIONS -o python_files=x.py", f"{UV} $PYTEST_OPTIONS --lf", f"{UV} $PYTEST_OPTIONS --sw",
    f"{UV} $PYTEST_OPTIONS --keep-duplicates", f"{UV} $PYTEST_OPTIONS @args",
    "uv run --with pytest==9.2.0 .venv/bin/pytest $PYTEST_OPTIONS",
    f"{UV} -k nothing && {UV} $PYTEST_OPTIONS", f"{UV} $PYTEST_OPTIONS $(spread load) --basetemp=x",
    f"PYTEST_ADDOPTS=-knothing {UV} $PYTEST_OPTIONS", f"cd sub && {UV} $PYTEST_OPTIONS",
    f"python test_b.py && {UV} $PYTEST_OPTIONS", "uv run --python 3.13 pytest $PYTEST_OPTIONS",
    f"(cd sub && true) && {UV} $PYTEST_OPTIONS", "uv run --with pytest-randomly pytest $PYTEST_OPTIONS",
    "uv run --with pytest==8.0.0 pytest $PYTEST_OPTIONS", "uv run --with . pytest $PYTEST_OPTIONS",
    "pytest $PYTEST_OPTIONS", "python -m pytest $PYTEST_OPTIONS",
    "uv run pytest $PYTEST_OPTIONS", "uv run --with pytest-timeout==2.4.0 pytest $PYTEST_OPTIONS",
    "uv run --with pytest==9.2.0 --with pyoxigraph==0.5.2 pytest $PYTEST_OPTIONS",
], ids=["--ignore=", "bare --ignore", "--ignore-glob=", "file named", "*_test.py named", "test id named", "-k",
        "--deselect=", "-m glued", "bare -m", "option before", "pipe", "and", "or", "semicolon", "background",
        "glued semicolon", "comment", "new line", "glued &", "combined flags", "folder", "-o", "--lf", "--sw",
        "--keep-duplicates", "@args", "by a path", "pytest twice", "own basetemp", "PYTEST_ADDOPTS before",
        "cd into a subfolder", "test file run before", "other uv option", "other build", "unpinned plugin",
        "other pin", "local package", "without uv", "python -m", "bare uv run pytest", "pytest not pinned",
        "pyoxigraph not the tools' version"])
def test_a_pytest_command_other_than_the_plan_writes_it_fails(tmp_path, command):
    """A pytest step is written `[build of the tools &&] uv run [--locked] --with pytest==VERSION [--with PACKAGE]...
    pytest $PYTEST_OPTIONS [$(spread …)] [its --basetemp]`, each PACKAGE pinned, pyoxigraph at the version of the tools:
    anything else could select tests, leave some out, run a test file outside pytest, run another pytest than the
    pinned one, or give the declared files to another command."""
    done = coverage(tmp_path, FILES, *with_pkg(command))
    assert done.returncode == 1, done.stdout + done.stderr
    assert "verify: coverage: step pkg " in done.stderr, done.stderr
    assert "coverage of the test files: 1 problem(s), named above" in done.stderr, done.stderr


@pytest.mark.parametrize("command", [
    f"{UV} $PYTEST_OPTIONS $(spread loadscope)",
    "(cd ../bridge && cargo build --release) && uv run --locked --with pytest==9.2.0 pytest $PYTEST_OPTIONS "
    "$(spread load) \\${VERIFY_BASETEMP_DIR:+--basetemp=\\\"\\$VERIFY_BASETEMP_DIR/pkg\\\"}",
    "uv run --with pytest==9.2.0 --with pytest-xdist==3.8.0 --with pyoxigraph==0.5.3 --with pytest-timeout==2.4.0 "
    "pytest $PYTEST_OPTIONS",
], ids=["uv and spread", "build, uv, spread and basetemp", "pinned packages"])
def test_a_pytest_command_written_as_the_plan_writes_it_passes(tmp_path, command):
    """The launchers of the real plan; a package named pytest==… is not pytest."""
    done = coverage(tmp_path, FILES, *with_pkg(command))
    assert done.returncode == 0, done.stdout + done.stderr


@pytest.mark.parametrize("name, text", [
    ("pkg/conftest.py", "collect_ignore = ['test_c.py']\n"),
    ("conftest.py", "collect_ignore_glob = ['pkg/*']\n"),
    ("pkg/conftest.py", "def pytest_ignore_collect(collection_path, config):\n    return None\n"),
    ("pkg/sub/conftest.py", "def pytest_collect_file(parent, file_path):\n    return None\n"),
    ("pytest.ini", "[pytest]\npython_files = check_*.py\n"),
    ("pkg/pyproject.toml", "[tool.pytest.ini_options]\ntestpaths = [\"sub\"]\n"),
    ("tox.ini", "[pytest]\naddopts = -k nothing\n"),
    ("setup.cfg", "[tool:pytest]\nnorecursedirs = sub\n"),
    ("pytest.toml", "[pytest]\ntestpaths = [\"sub\"]\n"),
    ("pkg/.pytest.toml", "[pytest]\npython_files = [\"check_*.py\"]\n"),
    (".pytest.ini", "[pytest]\naddopts = -k nothing\n"),
    ("pytest.ini", "[pytest]\naddopts: -k nothing\n"),
    ("pkg/conftest.py", "def pytest_collect_directory(path, parent):\n    return None\n"),
    ("conftest.py", "pytest_plugins = ['collection']\n"),
    ("pkg/conftest.py", "def pytest_collection_modifyitems(config, items):\n    items.clear()\n"),
    ("pkg/conftest.py", "def pytest_pycollect_makemodule(module_path, parent):\n    return None\n"),
    ("pkg/conftest.py", "def pytest_configure(config):\n    config.option.ignore = ['test_c.py']\n"),
    ("pytest.ini", ""),
    ("pyproject.toml", "[tool.pytest]\naddopts = [\"-k\", \"nothing\"]\n"),
    ("pyproject.toml", "tool.pytest.ini_options.addopts = \"-k nothing\"\n"),
    ("pyproject.toml", "[tool]\n\"pytest\" = { ini_options = { addopts = \"-k nothing\" } }\n"),
    ("pyproject.toml", "[tool]\npytest = { ini_options = { addopts = \"-k nothing\" } }\n"),
    ("tox.ini", "[pytest]\nminversion = 9\n"),
], ids=["collect_ignore", "collect_ignore_glob", "pytest_ignore_collect", "pytest_collect_file", "python_files",
        "testpaths", "addopts", "norecursedirs", "pytest.toml", ".pytest.toml", ".pytest.ini", "ini colon",
        "pytest_collect_directory", "pytest_plugins", "pytest_collection_modifyitems", "pytest_pycollect_makemodule",
        "pytest_configure", "empty pytest.ini", "[tool.pytest] table", "dotted key", "quoted key", "inline table",
        "tox.ini section"])
def test_a_setting_that_changes_what_pytest_collects_fails(tmp_path, name, text):
    """A folder stands for the files that pytest collects by default: no setting of the repository may change them."""
    done = coverage(tmp_path, FILES, *STEPS, contents={name: text})
    assert done.returncode == 1, done.stdout + done.stderr
    assert f"verify: coverage: {name} changes the files that pytest collects (" in done.stderr, done.stderr


def test_the_hooks_and_pins_of_the_repository_pass(tmp_path):
    """The hooks of the repository's conftest.py files change nothing collected, a conftest.py of fixtures only or
    empty holds no setting, and a dependency, a string value or a comment that names pytest is no key."""
    done = coverage(tmp_path, FILES, *STEPS, contents={
        "pkg/conftest.py": "def pytest_runtest_setup(item):\n    pass\n\n\ndef pytest_sessionfinish(session):\n    pass\n",
        "pkg/sub/conftest.py": "import pytest\n\n\ndef value():\n    return 1\n\n\nvalue = pytest.fixture(value)\n",
        "conftest.py": "",
        "pyproject.toml": "[project]\ndescription = \"runs under pytest.main\"  # see pytest.ini\n"
                          "dependencies = [\"pytest==9.2.0\", \"pytest-xdist>=3\"]\n"
                          "[dependency-groups]\ndev = [\"pytest\"]\n"})
    assert done.returncode == 0, done.stdout + done.stderr


@pytest.mark.parametrize("line, said", [
    ('PYTEST_OPTIONS="$PYTEST_OPTIONS -k nothing"', "verify: coverage: PYTEST_OPTIONS is "),
    ('PYTEST_OPTIONS="--lf $PYTEST_OPTIONS"', "verify: coverage: PYTEST_OPTIONS is "),
    ('spread() { echo "-n 2 --dist load --deselect test_b.py::test_0"; }', "verify: coverage: spread gives "),
    ('spread() { echo "-n 2 --dist load --ignore=test_c.py"; }', "verify: coverage: spread gives "),
    ('PYTEST="pytest"', 'verify: coverage: the pin "pytest" is not NAME==VERSION'),
    ('XDIST="pytest-xdist>=3.8"', 'verify: coverage: the pin "pytest-xdist>=3.8" is not NAME==VERSION'),
], ids=["-k in the options", "--lf in the options", "--deselect from spread", "--ignore= from spread", "unpinned pytest",
        "pin with a range"])
def test_options_that_select_tests_fail(tmp_path, line, said):
    """$PYTEST_OPTIONS and $(spread …) reach every pytest step, and the command check takes them as they are: they are
    checked once, and select nothing."""
    done = coverage(tmp_path, FILES, line, *STEPS)
    assert done.returncode == 1, done.stdout + done.stderr
    assert said in done.stderr, done.stderr


@pytest.mark.parametrize("link, target", [("pkg/test_again.py", "test_b.py"), ("pkg/again", "sub")],
                         ids=["to a test file", "to a folder"])
def test_a_symbolic_link_under_a_folder_of_a_pytest_step_fails(tmp_path, link, target):
    """pytest follows the link and runs the tests behind it a second time; the check would count the file once."""
    done = coverage(tmp_path, FILES, *STEPS, links={link: target})
    assert done.returncode == 1, done.stdout + done.stderr
    assert f"verify: coverage: step pkg runs ./, which holds the symbolic link {link}: pytest" in done.stderr, done.stderr


@pytest.mark.parametrize("files, link, target, steps", [
    ((*FILES, "tests/test_z.py"), "tests/test_link.py", "test_z.py",
     (f'step a pytest . "{UV} $PYTEST_OPTIONS" other "tests/test_a.py tests/test_z.py tests/test_link.py"', *STEPS[1:])),
    (FILES, "server/src/y_test.gcl", "x_test.gcl", STEPS),
    (FILES, "crate/tests/two.rs", "one.rs", STEPS),
], ids=["declared by name", "GCL module", "Rust test"])
def test_a_test_file_that_is_a_symbolic_link_fails(tmp_path, files, link, target, steps):
    """A test file that is a link runs the file behind it: the check would count the link, not that file."""
    done = coverage(tmp_path, files, *steps, links={link: target})
    assert done.returncode == 1, done.stdout + done.stderr
    assert f"verify: coverage: the test file {link} is a symbolic link" in done.stderr, done.stderr


def rust_step(command):
    """STEPS, with the step of the crate written otherwise."""
    return (*STEPS[:3], f'step rust cargo crate "{command}" bridge "tests/*.rs"', *STEPS[4:])


@pytest.mark.parametrize("steps, contents, said", [
    *[(rust_step(f"cargo nextest run --release {extra}"), None, "step rust writes \"cargo nextest run --release ")
      for extra in ("-E test(=x)", "--filterset test(=x)", "nesting", "--test nesting", "-- --skip slow",
                    "--partition count:1/2", "--run-ignored only", "--config-file other.toml")],
    (rust_step("cargo nextest run"), None, 'step rust writes "cargo nextest run": a cargo step runs exactly'),
    (rust_step("cargo test --release"), None, 'step rust writes "cargo test --release": a cargo step runs exactly'),
    ((*STEPS[:2], 'step gcl greycat server "greycat test one_test" greycat "src/*_test.gcl"', *STEPS[3:]), None,
     'step gcl writes "greycat test one_test": a greycat step runs exactly'),
    ((*STEPS[:2], 'step gcl greycat server "../scripts/greycat_test_parallel.sh 8 one_test" greycat "src/*_test.gcl"', *STEPS[3:]), None,
     "step gcl writes \"../scripts/greycat_test_parallel.sh 8 one_test\""),
    (STEPS, {"crate/.config/nextest.toml": '[profile.default]\ndefault-filter = "test(=x)"\n'},
     'crate/.config/nextest.toml holds `default-filter = "test(=x)"`'),
    (STEPS, {"crate/.config/nextest.toml": 'profile.default = { default-filter = "test(=x)" }\n'},
     'crate/.config/nextest.toml holds `profile.default = { default-filter = "test(=x)" }`'),
    (STEPS, {"crate/.config/nextest.toml": '[profile.default]\nretries = 2\n'},
     "crate/.config/nextest.toml holds `retries = 2`"),
    (STEPS, {"crate/.config/nextest.toml": 'profile.default.retries = { backoff = "fixed", count = 2 }\n'},
     "crate/.config/nextest.toml holds `profile.default.retries = "),
    (STEPS, {"crate/.config/nextest.toml": '[profile.default.retries]\ncount = 2\n'},
     "crate/.config/nextest.toml holds `[profile.default.retries]`"),
    (STEPS, {"crate/.config/nextest.toml": '[profile.default]\nretries.count = 2\n'},
     "crate/.config/nextest.toml holds `retries.count = 2`"),
    (STEPS, {"crate/.config/nextest.toml": '[profile.default.overrides.retries]\ncount = 2\n'},
     "crate/.config/nextest.toml holds `[profile.default.overrides.retries]`"),
    (STEPS, {"crate/.config/nextest.toml":
             '[profile.default]\nslow-timeout = { period = "30s", terminate-after = 1, on-timeout = "pass" }\n'},
     'crate/.config/nextest.toml holds `slow-timeout = { period = "30s", terminate-after = 1, on-timeout = "pass" }`'),
    (STEPS, {"crate/.config/nextest.toml": '[profile.default]\nrun-extra-args = ["--list"]\n'},
     'crate/.config/nextest.toml holds `run-extra-args = ["--list"]`'),
    (STEPS, {"crate/.config/nextest.toml": '[[profile.default.scripts]]\nfilter = "all()"\nrun-wrapper = "w"\n'},
     'crate/.config/nextest.toml holds `run-wrapper = "w"`'),
    (STEPS, {"crate/.config/nextest.toml": '[[profile.default.scripts]]\nfilter = "binary(x)"\nlist-wrapper = "w"\n'},
     'crate/.config/nextest.toml holds `list-wrapper = "w"`'),
    (STEPS, {"crate/.cargo/config.toml": '[build]\nrustflags = ["--cfg", "skip_slow"]\n'},
     "crate/.cargo/config.toml is a cargo configuration in the repository"),
    (STEPS, {".cargo/config": '[build]\nrustflags = ["--cfg", "skip_slow"]\n'},
     ".cargo/config is a cargo configuration in the repository"),
], ids=["-E", "--filterset", "test name", "--test", "--skip", "--partition", "--run-ignored", "--config-file",
        "without --release", "cargo test", "greycat test MODULE", "greycat module added", "default-filter",
        "default-filter in an inline table", "retries", "retries as a dotted key", "retries table",
        "retries.count", "retries table of an override", "on-timeout", "run-extra-args", "run-wrapper", "list-wrapper",
        ".cargo/config.toml", ".cargo/config"])
def test_a_cargo_or_greycat_step_other_than_the_plan_writes_it_fails(tmp_path, steps, contents, said):
    """The cargo and greycat steps run every test of the files they declare: their command is exactly the one the plan
    writes, and no nextest setting of the repository filters the tests."""
    done = coverage(tmp_path, FILES, *steps, contents=contents)
    assert done.returncode == 1, done.stdout + done.stderr
    assert f"verify: coverage: {said}" in done.stderr, done.stderr


def test_a_default_filter_in_a_comment_of_nextest_passes(tmp_path):
    done = coverage(tmp_path, FILES, *STEPS, contents={"crate/.config/nextest.toml": "# no default-filter = here\n"})
    assert done.returncode == 0, done.stdout + done.stderr


@pytest.mark.parametrize("ignored, contents, links, said", [
    (("crate/.cargo/config.toml",), None, None, "crate/.cargo/config.toml is a cargo configuration in the repository"),
    ((".cargo/config",), None, None, ".cargo/config is a cargo configuration in the repository"),
    (("crate/.config/nextest.toml",), {"crate/.config/nextest.toml": '[profile.default]\nretries = 2\n'}, None,
     "crate/.config/nextest.toml holds `retries = 2`"),
    ((), None, {"crate/.cargo": "../elsewhere"}, "crate/.cargo is a symbolic link"),
    ((), None, {".config": "elsewhere"}, ".config is a symbolic link"),
], ids=["ignored .cargo/config.toml", "ignored .cargo/config above the crate", "ignored nextest.toml",
        ".cargo link", ".config link above the crate"])
def test_a_cargo_or_nextest_setting_that_git_does_not_list_fails(tmp_path, ignored, contents, links, said):
    """cargo and nextest read their settings on the disk, in the folder of a cargo step and above it: a file that git
    ignores, or a .cargo or .config folder that is a symbolic link, would reach the cargo steps unseen."""
    done = coverage(tmp_path, FILES, *STEPS, ignored=ignored, contents=contents, links=links)
    assert done.returncode == 1, done.stdout + done.stderr
    assert f"verify: coverage: {said}" in done.stderr, done.stderr


@pytest.mark.parametrize("name, text, said", [
    ("crate/.cargo/config.toml", "[build]\n", "crate/.cargo/config.toml is a cargo configuration in the repository"),
    ("crate/.config/nextest.toml", "[profile.default]\nretries = 2\n", "crate/.config/nextest.toml holds `retries = 2`"),
], ids=[".cargo/config.toml", "nextest.toml"])
def test_a_setting_that_git_lists_is_reported_once(tmp_path, name, text, said):
    """A file that git lists is read from the list, and the walk on the disk leaves it to that reading."""
    done = coverage(tmp_path, FILES, *STEPS, contents={name: text})
    assert done.returncode == 1, done.stdout + done.stderr
    assert done.stderr.count(f"verify: coverage: {said}") == 1, done.stderr


@pytest.mark.parametrize("first", [True, False], ids=["server2 last", "server2 first"])
def test_steps_in_neighbouring_folders_pass(tmp_path, first):
    """A folder is compared with its trailing `/`, both ways: server2 is not inside server, nor crate2 inside crate,
    whichever is declared first."""
    files = (*FILES, "server2/src/y_test.gcl", "crate2/tests/two.rs")
    neighbours = (f'step gcl2 greycat server2 "{GCL_STEP}" greycat "src/*_test.gcl"',
                  'step rust2 cargo crate2 "cargo nextest run --release" bridge "tests/*.rs"')
    steps = (*STEPS, *neighbours) if first else (*neighbours, *STEPS)
    done = coverage(tmp_path, files, *steps)
    assert done.returncode == 0, done.stdout + done.stderr


GCL_STEP = "../scripts/greycat_test_parallel.sh 8"


@pytest.mark.parametrize("steps, said", [
    ((*STEPS, f'step extra pytest . "{UV} $PYTEST_OPTIONS" other "crate/tests/one.rs"'),
     "step extra (pytest) declares crate/tests/one.rs, which only a cargo step runs"),
    ((*STEPS[:2], f'step gcl greycat . "{GCL_STEP}" greycat "server/src/*_test.gcl crate/tests/one.rs"', *STEPS[3:]),
     "step gcl (greycat) declares crate/tests/one.rs, which only a cargo step runs"),
    ((*STEPS[:2], f'step gcl greycat . "{GCL_STEP}" greycat "server/src/*_test.gcl tests/test_a.py"', *STEPS[3:]),
     "step gcl (greycat) declares tests/test_a.py, which only a pytest step runs"),
    ((*STEPS[:2], f'step gcl cargo server "cargo nextest run --profile debug" greycat "src/*_test.gcl"', *STEPS[3:]),
     "step gcl (cargo) declares server/src/x_test.gcl, which only a greycat step runs"),
    ((*STEPS, 'step rust-again cargo crate "cargo nextest run --release" bridge "tests/one.rs"'),
     "steps rust and rust-again both run the cargo tests of crate: one cargo step per crate"),
    ((*STEPS[:3], 'step rust cargo crate "cargo nextest run --release" bridge "tests/one.rs"',
      'step rust-debug cargo crate "cargo nextest run --profile debug" bridge-debug "tests/*.rs"', *STEPS[5:]),
     "steps rust and rust-debug both run the cargo tests of crate: one cargo step per crate"),
    ((*STEPS, 'step rust-twice cargo crate "cargo nextest run --release" bridge-debug "rerun-of:rust"'),
     "steps rust and rust-twice both run the cargo tests of crate: one cargo step per crate"),
    ((*STEPS, 'step rust-twice cargo ./crate "cargo nextest run --release" bridge-debug "rerun-of:rust"'),
     "steps rust and rust-twice both run the cargo tests of crate: one cargo step per crate"),
    ((*STEPS, 'step rust-twice cargo crate/ "cargo nextest run --release" bridge-debug "rerun-of:rust"'),
     "steps rust and rust-twice both run the cargo tests of crate: one cargo step per crate"),
    ((*STEPS, 'step rust-twice cargo crate/src "cargo nextest run --release" bridge-debug "rerun-of:rust"'),
     "steps rust and rust-twice both run the cargo tests of crate: one cargo step per crate"),
    ((*STEPS, 'step rust-twice cargo crate/tests "cargo nextest run --release" bridge-debug "rerun-of:rust"'),
     "steps rust and rust-twice both run the cargo tests of crate: one cargo step per crate"),
    ((*STEPS, f'step gcl-again greycat server "{GCL_STEP}" greycat "rerun-of:gcl"'),
     "steps gcl and gcl-again both run the GCL tests of server: one greycat step per folder"),
    ((*STEPS, f'step gcl-again greycat ./server/ "{GCL_STEP}" greycat "rerun-of:gcl"'),
     "steps gcl and gcl-again both run the GCL tests of server: one greycat step per folder"),
    (with_pkg(tests="./ test_b.py"), "step pkg declares pkg/test_b.py 2 times: declare each file once"),
], ids=["rust file in a pytest step", "rust file in a greycat step", "python file in a greycat step",
        "gcl file in a cargo step", "two cargo steps in a crate", "debug step that declares files",
        "rerun in the same build", "./crate", "crate/", "crate/src", "crate/tests", "greycat rerun",
        "greycat rerun in ./server/", "file declared twice"])
def test_a_declaration_that_does_not_fit_its_step_fails(tmp_path, steps, said):
    """Each kind of test file is run by its own kind of step, once: a cargo or greycat step runs every test of its
    folder, so a second one there would run them again (a rerun in the other build aside), and a file declared twice
    in a step would count once."""
    done = coverage(tmp_path, FILES, *steps)
    assert done.returncode == 1, done.stdout + done.stderr
    assert f"verify: coverage: {said}" in done.stderr, done.stderr


@pytest.mark.parametrize("name, text, said", [
    ("crate/Cargo.toml", '[package]\nname = "c"\nautotests = false\n', "holds `autotests = false`"),
    ("crate/Cargo.toml", '[package]\nname = "c"\n\n[[test]]\nname = "one"\npath = "tests/one.rs"\n', "holds `[[test]]`"),
    ("crate/Cargo.toml", '[package]\nname = "c"\n\n[lib]\ntest = false\n', "holds `test = false`"),
    ("crate/Cargo.toml", '[package]\nname = "c"\n\n[[bin]]\nname = "b"\nrequired-features = ["x"]\n',
     'holds `required-features = ["x"]`'),
    ("crate/Cargo.toml", 'package.name = "c"\npackage.autotests = false\n', "holds `package.autotests = false`"),
    ("crate/Cargo.toml", '[package]\nname = "c"\nlib.test = false\n', "holds `lib.test = false`"),
    ("crate/Cargo.toml", '[package]\nname = "c"\nlib = { test = false }\n', "holds `lib = { test = false }`"),
    ("crate/Cargo.toml", '[package]\nname = "c"\n\n[[ test ]]\nname = "one"\n', "holds `[[ test ]]`"),
    ("crate/Cargo.toml", '[package]\nname = "c"\n\n[["test"]]\nname = "one"\n', 'holds `[["test"]]`'),
    ("crate/tests/one.rs", '#![cfg(feature = "slow")]\n#[test]\nfn t() {}\n', '(#![cfg(feature = "slow")])'),
    ("crate/tests/one.rs", '#! [ cfg(feature = "slow")]\n#[test]\nfn t() {}\n', '(#! [ cfg(feature = "slow")])'),
    ("crate/tests/one.rs", '# ![cfg(feature = "slow")]\n#[test]\nfn t() {}\n', '(# ![cfg(feature = "slow")])'),
    ("crate/tests/one.rs", '#![allow(dead_code)] #![cfg(feature = "slow")]\n#[test]\nfn t() {}\n',
     '(#![allow(dead_code)] #![cfg(feature = "slow")])'),
], ids=["autotests", "[[test]]", "test = false", "required-features", "dotted autotests", "dotted test",
        "inline table", "spaced [[ test ]]", "quoted [[\"test\"]]", "file-level cfg", "spaced cfg", "cfg spaced after #",
        "second attribute on a line"])
def test_a_setting_that_chooses_which_rust_tests_build_fails(tmp_path, name, text, said):
    """The cargo steps count every file of tests/: a Cargo.toml that chooses the test targets, or a test file compiled
    only under a condition, would leave tests out without a word."""
    done = coverage(tmp_path, FILES, *STEPS, contents={name: text})
    assert done.returncode == 1, done.stdout + done.stderr
    assert f"verify: coverage: {name} " in done.stderr and said in done.stderr, done.stderr


def test_a_cargo_toml_that_leaves_the_tests_to_cargo_passes(tmp_path):
    """A comment, a profile named test, a dependency whose name ends in -test and a cfg inside a test file are no choice
    of the test targets."""
    done = coverage(tmp_path, FILES, *STEPS, contents={
        "crate/Cargo.toml": '[package]\nname = "c"\n# autotests = false\n\n[profile.test]\nopt-level = 1\n\n'
                            '[dev-dependencies]\ntokio-test = "0.4"\n',
        "crate/tests/one.rs": '#[cfg(unix)]\n#[test]\nfn t() {}\n'})
    assert done.returncode == 0, done.stdout + done.stderr


def test_a_debug_rerun_declared_before_the_step_it_reruns_passes(tmp_path):
    """The rerun in the other build is allowed in either order of the plan."""
    steps = (*STEPS[:3], 'step rust-debug cargo crate "cargo nextest run --profile debug" bridge-debug "rerun-of:rust"',
             'step rust cargo crate "cargo nextest run --release" bridge "tests/*.rs"', *STEPS[5:])
    done = coverage(tmp_path, FILES, *steps)
    assert done.returncode == 0, done.stdout + done.stderr


def test_a_pytest_step_receives_the_test_files_it_declares(tmp_path):
    """The declaration of a pytest step is written once: `step` adds it to the end of the command, each file and folder
    as it is, --ignore for each exclusion. A step of another kind receives nothing."""
    p = plan(tmp_path, 'step one pytest pkg "pytest -x" other "test_a.py sub/ ./ !test_b.py"',
             'step two cargo crate "cargo nextest run" bridge "tests/*.rs"')
    done = subprocess.run(["bash", str(SCRIPT), "quick", "--list"], capture_output=True, text=True, check=True,
                          env={**os.environ, "VERIFY_PLAN": str(p)})
    assert done.stdout.splitlines() == [f"{'one':<26} (cd pkg && pytest -x test_a.py sub/ ./ --ignore=test_b.py)",
                                        f"{'two':<26} (cd crate && cargo nextest run)"]


# A pytest-xdist run of its own: two Python workers to start, slow on a machine that runs the suite in parallel
@pytest.mark.timeout(120)
def test_pytest_xdist_does_not_report_a_deselected_test(tmp_path):
    """Why the coverage check refuses --deselect, -k and -m in the command of a pytest step: under pytest-xdist, the
    log of a real run says neither "deselected" nor anything count_pytest could read; the counts agree, with a test
    less."""
    (tmp_path / "test_x.py").write_text("def test_a():\n    pass\n\n\ndef test_b():\n    pass\n\n\ndef test_c():\n    pass\n")
    done = subprocess.run([sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-n", "2", "--deselect",
                           "test_x.py::test_c", "test_x.py"], cwd=tmp_path, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stdout + done.stderr
    assert re.search(r"^2 workers \[2 items\]", done.stdout, re.MULTILINE), done.stdout
    assert re.search(r"2 passed in", done.stdout) and "deselected" not in done.stdout, done.stdout


def test_the_test_files_of_the_repository_each_run_in_exactly_one_step():
    """The real plan: every test file of the repository is run by one step of the full tier, and the check is the first
    step of both tiers, in the group `other`."""
    done = subprocess.run(["bash", str(SCRIPT), "_coverage"], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "each run by exactly one step of the full tier" in done.stdout
    for level in ("quick", "full"):
        assert listed(level, "--list")[0].split()[:4] == ["coverage", "(cd", ".", "&&"]
        assert listed(level, "--groups")[-1].split()[:2] == ["other", "coverage"]
