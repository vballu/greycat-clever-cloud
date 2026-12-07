"""Tests of the parallel run of the GCL tests (scripts/greycat_test_parallel.sh), with a fake GreyCat.

Each module runs once, in its own server folder with a new storage. A failure, a missing summary,
a module that runs fewer tests than its file declares or passes its timeout fails the run; once a module fails, the
modules still running are stopped and no other one starts. A @test outside a *_test.gcl file stops the run.
"""
import os
import re
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

HERE = Path(__file__).parent
SCRIPT = HERE / "greycat_test_parallel.sh"
# The modules of the fake server, in the order the script takes them (the order of their files): src/api/a_first_test,
# src/api/a_second_test, src/api/writer_test, then src/sparql/parser_test.
FIRST, SECOND = "a_first_test", "a_second_test"


def server(tmp_path, modules, outputs=None, before=None, twin=None):
    """A fake server folder: the script, a fake GreyCat, and a test file per module under src/ with `modules[name]`
    @test functions. `outputs[name]` replaces the output of that module (with its exit code), `before[name]` is bash
    run by the fake GreyCat before its output, `twin` adds a second file of that module name in another folder."""
    root = tmp_path / "server"
    (root / "scripts").mkdir(parents=True)
    (root / "bin").mkdir()
    shutil.copy(SCRIPT, root / "scripts" / SCRIPT.name)
    (root / "lib").mkdir()
    (root / "project.gcl").write_text('@library("std", "8.4.666-stable");\n@include("src");\n')
    specs = tmp_path / "specs"
    specs.mkdir()
    for name, count in modules.items():
        folder = root / "src" / ("sparql" if name == "parser_test" else "api")
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{name}.gcl").write_text("".join(f"@test\nfn test_{n}() {{}}\n" for n in range(count)))
        output, code = (outputs or {}).get(name, (f"tests success: {count}, failed: 0, skipped: 0", 0))
        (specs / name).write_text(output + "\n")
        (specs / f"{name}.code").write_text(str(code))
        (specs / f"{name}.before").write_text((before or {}).get(name, "") + "\n")
    if twin:
        (root / "src" / "other").mkdir()
        (root / "src" / "other" / f"{twin}.gcl").write_text("@test\nfn test_0() {}\n")
    # a file of the program folder that a test reads (words_test.gcl reads generated/word_table.tsv)
    (root / "generated").mkdir()
    (root / "generated" / "word_table.tsv").write_text("")
    runs = tmp_path / "runs.txt"
    (root / "bin" / "greycat").write_text(f"""#!/usr/bin/env bash
[ "$1" = test ] || exit 9
echo "$2 $PWD $$" >> {runs}
[ -f {specs}/"$2" ] || {{ echo "No test function or module named: $2"; exit 5; }}
[ ! -e gcdata/used ] || echo "storage reused"
[ -f generated/word_table.tsv ] || echo "no program data"
mkdir -p gcdata && touch gcdata/used
. {specs}/"$2".before
cat {specs}/"$2"
exit "$(cat {specs}/"$2".code)"
""")
    (root / "bin" / "greycat").chmod(0o755)
    return root, runs


def environment(tmp_path, **extra):
    temporary = tmp_path / "tmp"
    temporary.mkdir(exist_ok=True)
    return {"PATH": "/usr/bin:/bin:" + str(Path(shutil.which("bash")).parent), "TMPDIR": str(temporary), **extra}


def run(root, tmp_path, processes="4", **extra):
    done = subprocess.run(["bash", str(root / "scripts" / SCRIPT.name), processes], capture_output=True, text=True,
                          timeout=60, env=environment(tmp_path, **extra), cwd=root)
    return done, tmp_path / "tmp"


def modules(**extra):
    return {FIRST: 2, SECOND: 2, "parser_test": 3, "writer_test": 1, **extra}


def ran(runs):
    return [line.split()[0] for line in runs.read_text().splitlines()]


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def fake_pids(runs, module):
    return [int(line.split()[2]) for line in runs.read_text().splitlines() if line.split()[0] == module]


def logged_ps(tmp_path, hold=None):
    """A `ps` put first in PATH: it runs the system's, then writes its arguments in a log, so that a fake GreyCat can
    tell that the script has read its process. While the file `hold` exists, it waits for its removal (10 s at most)
    before it runs. Returns the PATH to give the script, and the log."""
    folder = tmp_path / "logged_ps"
    folder.mkdir()
    log = tmp_path / "ps.log"
    held = f'for _ in $(seq 100); do [ -e "{hold}" ] || break; sleep 0.1; done\n' if hold else ""
    (folder / "ps").write_text(f'#!/usr/bin/env bash\n{held}"{shutil.which("ps", path="/usr/bin:/bin")}" "$@"\n'
                               f'code=$?\necho "$*" >> "{log}"\nexit "$code"\n')
    (folder / "ps").chmod(0o755)
    return {"PATH": f"{folder}:{environment(tmp_path)['PATH']}"}, log


# The first module of the only worker takes its own entry away and makes running/ read-only: the worker then cannot
# write the entry of its next module (as on a full disk), and dies (set -e).
LOCK_OUT = ('for _ in $(seq 100); do [ -e ../../running/1 ] && break; sleep 0.1; done; '
            '/bin/rm -f ../../running/1; chmod 555 ../../running')


def test_every_module_runs_once_in_its_own_folder_and_the_counts_add_up(tmp_path):
    """Two processes for four modules: a process runs several modules in its folder, each on a new storage."""
    root, runs = server(tmp_path, modules())
    done, temporary = run(root, tmp_path, processes="2")
    assert done.returncode == 0, done.stdout + done.stderr
    assert done.stdout.strip().splitlines()[-1] == "tests success: 8, failed: 0, skipped: 0"
    assert "4 modules of 4 run, each once, by 2 processes" in done.stdout
    assert sorted(ran(runs)) == sorted(modules())
    # each start is written
    assert all(f"greycat_test_parallel: start {name} (worker " in done.stdout for name in modules())
    # never in the server folder itself, never on a storage left by another module, and nothing left behind
    folders = {line.split()[1] for line in runs.read_text().splitlines()}
    assert str(root) not in folders and len(folders) <= 2
    assert "storage reused" not in done.stdout and "no program data" not in done.stdout
    assert not (root / "gcdata").exists() and list(temporary.iterdir()) == []


@pytest.mark.parametrize("output, code, said", [
    ("tests success: 2, failed: 1, skipped: 0", 0, "parser_test: 1 tests failed"),
    ("tests success: 3, failed: 0, skipped: 0", 1, "parser_test: exit code 1"),
    ("tests success: 2, failed: 0, skipped: 0", 0, "parser_test: 2 tests run, src/sparql/parser_test.gcl declares 3 @test functions"),
    ("tests success: 2, failed: 0, skipped: 1", 0, "parser_test: 1 tests skipped"),
    ("compiled, then nothing", 0, "parser_test: 0 summary lines in its output, 1 expected"),
], ids=["failed test", "exit code", "test missing", "skipped test", "no summary"])
def test_a_failing_module_fails_the_run_and_is_named(tmp_path, output, code, said):
    """The exit code is 1 and the module is named. The summary gives the true numbers of tests; the problems are
    written apart."""
    root, _ = server(tmp_path, modules(), outputs={"parser_test": (output, code)})
    done, _ = run(root, tmp_path)
    assert done.returncode == 1, done.stdout + done.stderr
    last = done.stdout.strip().splitlines()[-1]
    assert re.fullmatch(r"tests success: \d+, failed: \d+, skipped: \d+", last), last
    assert f"greycat_test_parallel: error: {said}" in done.stderr, done.stderr
    assert re.search(r"greycat_test_parallel: \d+ problem\(s\), written above", done.stderr), done.stderr
    assert "greycat_test_parallel: FAILED parser_test (worker" in done.stdout


def test_once_a_module_fails_no_other_starts(tmp_path):
    order = modules()
    root, runs = server(tmp_path, order, outputs={FIRST: ("tests success: 1, failed: 1, skipped: 0", 1)})
    done, _ = run(root, tmp_path, processes="1")
    assert done.returncode == 1
    assert ran(runs) == [FIRST]
    assert (f"{len(order) - 1} modules not run to their end (0 stopped): a module failed, and the others were stopped "
            "or not started (fail fast)") in done.stderr


@pytest.mark.parametrize("columns", [None, "40"], ids=["any width", "COLUMNS=40"])
def test_a_failure_stops_the_modules_still_running_at_once(tmp_path, columns):
    """Two workers: one runs a module of 30 s, the other a module that fails at once. The slow one is stopped, without
    waiting for its end, and its process does not outlive the run. A narrow COLUMNS changes nothing: the script reads
    the command line of a module wide (`ps -ww`); cut at 40 columns, it would no longer name `bin/greycat test`. The
    command line of a module is short, so this case holds with a single `-w` too: the case of a module not yet become
    `timeout` pins `-ww`."""
    slow, failing = FIRST, SECOND
    # the failing module waits until the slow one has started, 10 s at most
    wait_slow = f'for _ in $(seq 100); do grep -q "^{slow} " "{tmp_path / "runs.txt"}" && break; sleep 0.1; done'
    root, runs = server(tmp_path, modules(), before={slow: "exec sleep 30", failing: wait_slow},
                        outputs={failing: ("tests success: 1, failed: 1, skipped: 0", 1)})
    started = time.monotonic()
    done, _ = run(root, tmp_path, processes="2", **({"COLUMNS": columns} if columns else {}))
    assert done.returncode == 1, done.stdout + done.stderr
    assert time.monotonic() - started < 20
    assert f"== {slow} (src/api/{slow}.gcl), worker" in done.stdout and "stopped after another module failed" in done.stdout
    assert not any(alive(pid) for pid in fake_pids(runs, slow))


def test_a_module_over_its_timeout_fails_and_its_log_is_written_at_once(tmp_path):
    root, runs = server(tmp_path, modules(), before={"writer_test": "echo 'working on it'; exec sleep 30"})
    started = time.monotonic()
    done, _ = run(root, tmp_path, processes="1", MODULE_TIMEOUT_SECONDS="1")
    assert done.returncode == 1, done.stdout + done.stderr
    assert time.monotonic() - started < 20
    assert "greycat_test_parallel: FAILED writer_test (worker 1, timeout of 1 s exceeded), its log:\n    working on it" in done.stdout
    assert "greycat_test_parallel: error: writer_test: timeout of 1 s exceeded" in done.stderr
    assert not any(alive(pid) for pid in fake_pids(runs, "writer_test"))


@pytest.mark.parametrize("sent, code, twice", [(signal.SIGTERM, 143, False), (signal.SIGINT, 130, False),
                                               (signal.SIGHUP, 129, False), (signal.SIGTERM, 143, True)],
                         ids=["TERM", "INT", "HUP", "TERM twice"])
def test_a_signal_stops_the_modules_running_and_the_script_leaves_after_them(tmp_path, sent, code, twice):
    """The fake GreyCat ignores TERM, as a busy one can: it is killed at most 2 s after being stopped
    (`--kill-after`), and the script leaves only once it is dead, even when a second signal comes during the wait.
    That KILL ends `timeout` too, which no longer waits for the fake GreyCat: the script waits for the group of the
    module (see the next test). Its folder, removed on exit, is never removed under a live module."""
    root, runs = server(tmp_path, modules(), before={FIRST: "trap '' TERM INT HUP; exec sleep 30"})
    script = subprocess.Popen(["bash", str(root / "scripts" / SCRIPT.name), "1"], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True, env=environment(tmp_path), cwd=root)
    try:
        assert script.stdout.readline().startswith(f"greycat_test_parallel: start {FIRST}")
        deadline = time.monotonic() + 10
        while not (runs.exists() and fake_pids(runs, FIRST)) and time.monotonic() < deadline:
            time.sleep(0.05)
        started = time.monotonic()
        script.send_signal(sent)
        if twice:
            try:
                script.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                script.send_signal(sent)
        _, errors = script.communicate(timeout=20)
        # checked at once: the module died before the script left
        left = [pid for pid in fake_pids(runs, FIRST) if alive(pid)]
    finally:
        if script.poll() is None:
            script.kill()
    assert script.returncode == code, errors
    assert "stopped by a signal" in errors
    assert left == []
    assert time.monotonic() - started < 10


def test_a_module_is_over_only_once_its_process_group_is_empty(tmp_path):
    """`timeout` stopped by its own KILL (`--kill-after`, which reaches its whole group) leaves without waiting for
    GreyCat, which may still be dying or not yet reaped. The script waits for the group of the module, `timeout`'s own:
    here a process of that group, left by the fake GreyCat, outlives it by 5 s, and the script leaves after it."""
    leftover = tmp_path / "leftover"
    root, _ = server(tmp_path, modules(), before={FIRST: f"(trap '' TERM INT HUP; exec sleep 5) & echo $! > {leftover}"})
    try:
        done, _ = run(root, tmp_path, processes="1")
        assert done.returncode == 0, done.stdout + done.stderr
        assert not alive(int(leftover.read_text()))
    finally:
        if leftover.exists() and alive(int(leftover.read_text())):
            os.kill(int(leftover.read_text()), signal.SIGKILL)


def test_a_process_left_in_the_group_of_a_module_is_killed_and_fails_the_run(tmp_path):
    """A process of the module's group that outlives it by more than 10 s is killed (KILL), not left behind with the
    folder of the run removed under it, and the run fails. Here it ignores TERM and would live 30 s."""
    leftover = tmp_path / "leftover"
    root, _ = server(tmp_path, modules(), before={FIRST: f"(trap '' TERM INT HUP; exec sleep 30) & echo $! > {leftover}"})
    started = time.monotonic()
    try:
        done, _ = run(root, tmp_path, processes="1")
        assert done.returncode == 1, done.stdout + done.stderr
        assert time.monotonic() - started < 20, done.stdout + done.stderr
        assert f"greycat_test_parallel: error: {FIRST}: processes left in its group 10 s after its end, killed" in done.stderr
        assert not alive(int(leftover.read_text()))
    finally:
        if leftover.exists() and alive(int(leftover.read_text())):
            os.kill(int(leftover.read_text()), signal.SIGKILL)


def test_the_group_of_the_module_of_a_killed_worker_is_waited_for(tmp_path):
    """The fake GreyCat leaves a process of 3 s in its group, kills the worker that runs it, ignores the stop, and ends
    once the script has read its process twice (the fake `ps`): to stop the modules still running, then as the entry
    of the killed worker in running/. That entry is thus still a module when the script reads it, however slow the
    machine, and the script waits for the group before it leaves: the process left there ends on its own, and writes
    its mark. Without that wait, the script leaves before the mark; with the entry read once the module has ended,
    the module is killed by `timeout` 2 s after the stop, that process with it, and the mark is never written."""
    leftover, mark = tmp_path / "leftover", tmp_path / "mark"
    path, log = logged_ps(tmp_path)
    reads = f'grep -cxF -- "-ww -o args= -p $PPID" "{log}" 2> /dev/null'
    behaviour = (f"(trap '' TERM INT HUP; sleep 3; : > {mark}) & echo $! > {leftover}; trap '' TERM INT HUP; "
                 'kill -9 "$(ps -o ppid= -p "$PPID" | tr -d " ")"; '
                 f'for _ in $(seq 100); do [ "$({reads})" -ge 2 ] && break; sleep 0.1; done')
    root, _ = server(tmp_path, modules(), before={FIRST: behaviour})
    try:
        done, _ = run(root, tmp_path, processes="1", **path)
        assert done.returncode == 1, done.stdout + done.stderr
        assert "greycat_test_parallel: error: worker 1 ended with exit code 137" in done.stderr, done.stderr
        assert mark.exists(), "the script left before the process left in the group of the module"
    finally:
        if leftover.exists() and alive(int(leftover.read_text())):
            os.kill(int(leftover.read_text()), signal.SIGKILL)


def test_a_module_killed_outside_its_timeout_is_reported_as_killed(tmp_path):
    root, _ = server(tmp_path, modules(), before={"writer_test": "kill -9 $$"})
    done, _ = run(root, tmp_path, processes="1")
    assert done.returncode == 1, done.stdout + done.stderr
    assert "greycat_test_parallel: error: writer_test: killed (code 137)" in done.stderr, done.stderr
    assert "timeout" not in done.stderr


def test_a_module_that_fails_on_its_own_after_another_is_not_said_stopped(tmp_path):
    """The second module ignores the stop and fails for its own reason (exit code 1) once the first has failed: its
    failure and its log are written, not "stopped"."""
    late, failing = FIRST, SECOND
    wait_late = f'for _ in $(seq 100); do grep -q "^{late} " "{tmp_path / "runs.txt"}" && break; sleep 0.1; done'
    root, _ = server(tmp_path, modules(), before={late: "trap '' TERM; sleep 1; echo 'late failure'", failing: wait_late},
                     outputs={failing: ("tests success: 1, failed: 1, skipped: 0", 1),
                              late: ("tests success: 1, failed: 1, skipped: 0", 1)})
    done, _ = run(root, tmp_path, processes="2")
    assert done.returncode == 1, done.stdout + done.stderr
    assert f"greycat_test_parallel: FAILED {late} (worker" in done.stdout and "    late failure" in done.stdout
    assert f"greycat_test_parallel: error: {late}: exit code 1" in done.stderr


def test_a_worker_that_dies_fails_the_run(tmp_path):
    """The fake GreyCat kills the worker that runs it (its grandparent, past `timeout`): the run fails, and says so."""
    kill_worker = 'kill -9 "$(ps -o ppid= -p "$PPID" | tr -d " ")"'
    root, _ = server(tmp_path, modules(), before={"writer_test": kill_worker})
    done, _ = run(root, tmp_path, processes="1")
    assert done.returncode == 1, done.stdout + done.stderr
    assert "greycat_test_parallel: error: worker 1 ended with exit code 137" in done.stderr, done.stderr


def test_a_worker_that_dies_on_an_error_stops_the_run(tmp_path):
    """Two workers: worker 1 runs a module of 30 s; worker 2 dies on an error of the script (set -e) once its module
    has ended: its server folder can no longer be emptied for the next module. The script waits for worker 1 first:
    only worker 2 can stop the slow module without waiting for its end. No worker takes another module, and the slow
    module is reported as stopped, not as a failure of its own: the dying worker wrote the stop file."""
    if os.geteuid() == 0:
        pytest.skip("root writes in a read-only folder")
    runs_file = tmp_path / "runs.txt"
    # the server folder of worker K is WORK/K/server: the module runs in it
    behaviour = ('if [ "$(basename "$(dirname "$PWD")")" = 1 ]; then exec sleep 30; fi; '
                 f'for _ in $(seq 100); do [ "$(wc -l < "{runs_file}")" -ge 2 ] && break; sleep 0.1; done; '
                 'mkdir -p files/locked; : > files/locked/f; chmod 555 files/locked')
    root, runs = server(tmp_path, modules(), before={FIRST: behaviour, SECOND: behaviour})
    started = time.monotonic()
    try:
        done, _ = run(root, tmp_path, processes="2")
    finally:
        for locked in (tmp_path / "tmp").rglob("locked"):
            locked.chmod(0o755)
    assert done.returncode == 1, done.stdout + done.stderr
    assert time.monotonic() - started < 20, done.stdout + done.stderr
    assert "greycat_test_parallel: error: worker 2 ended with exit code 1" in done.stderr, done.stderr
    assert sorted(ran(runs)) == sorted([FIRST, SECOND])
    assert not any(alive(pid) for pid in fake_pids(runs, FIRST) + fake_pids(runs, SECOND))
    assert ", worker 1, stopped after another module failed" in done.stdout, done.stdout
    assert "greycat_test_parallel: FAILED" not in done.stdout, done.stdout


@pytest.mark.parametrize("ignoring", [False, True], ids=["stops at once", "ignores TERM"])
def test_the_module_of_a_killed_worker_does_not_outlive_the_run(tmp_path, ignoring):
    """The fake GreyCat kills the worker that runs it, then goes on for 30 s: the module is stopped, not left running
    after the script has left. One that ignores TERM is killed 2 s later, and the script waits for it: no process
    waits for it any more."""
    kill_worker = (("trap '' TERM INT HUP; " if ignoring else "")
                   + 'kill -9 "$(ps -o ppid= -p "$PPID" | tr -d " ")"; exec sleep 30')
    root, runs = server(tmp_path, modules(), before={FIRST: kill_worker})
    started = time.monotonic()
    done, _ = run(root, tmp_path, processes="2")
    left = [pid for pid in fake_pids(runs, FIRST) if alive(pid)]
    for pid in left:
        os.kill(pid, signal.SIGKILL)
    assert done.returncode == 1, done.stdout + done.stderr
    assert time.monotonic() - started < 20, done.stdout + done.stderr
    assert re.search(r"greycat_test_parallel: error: worker \d ended with exit code 137", done.stderr), done.stderr
    assert left == []


def test_a_worker_that_cannot_list_its_module_stops_it(tmp_path):
    """A full disk: the worker cannot write the process ID of its module in running/, and dies (set -e). Its module is
    stopped through the ID the worker holds, before the script leaves. Here the first module of the only worker takes
    its own entry away and makes running/ read-only; the second, of 30 s, then cannot be listed."""
    if os.geteuid() == 0:
        pytest.skip("root writes in a read-only folder")
    root, runs = server(tmp_path, modules(), before={FIRST: LOCK_OUT, SECOND: "exec sleep 30"})
    started = time.monotonic()
    done, _ = run(root, tmp_path, processes="1")
    assert done.returncode == 1, done.stdout + done.stderr
    assert time.monotonic() - started < 20, done.stdout + done.stderr
    assert "greycat_test_parallel: error: worker 1 ended with exit code 1" in done.stderr, done.stderr
    # a module left running would write its start within this bound; a module stopped may never have written it
    deadline = time.monotonic() + 2
    while SECOND not in ran(runs) and time.monotonic() < deadline:
        time.sleep(0.1)
    left = [pid for pid in fake_pids(runs, SECOND) if alive(pid)]
    for pid in left:
        os.kill(pid, signal.SIGKILL)
    assert not left


def test_the_group_of_the_module_of_a_dying_worker_is_waited_for(tmp_path):
    """A worker that dies on an error (set -e) while its module runs stops that module and waits, in its EXIT trap,
    for the group of the module: once the worker is dead, no process waits for it. As in the previous test, the
    worker cannot write the entry of its second module. That module leaves a process of 3 s in its group, which ignores
    the stop, and ends at the stop. The fake `ps` holds the reads of the script until the module has started: without
    it, the stop would end the module before GreyCat starts. The script leaves after that process, which has written
    its mark; without the wait in the trap, it leaves before."""
    if os.geteuid() == 0:
        pytest.skip("root writes in a read-only folder")
    hold, leftover, mark = tmp_path / "hold", tmp_path / "leftover", tmp_path / "mark"
    path, _ = logged_ps(tmp_path, hold)
    survivor = (f"(trap '' TERM INT HUP; sleep 3; : > {mark}) & echo $! > {leftover}; trap 'exit 0' TERM; "
                f'/bin/rm -f "{hold}"; sleep 30 & wait $!')
    root, _ = server(tmp_path, modules(), before={FIRST: f'{LOCK_OUT}; : > "{hold}"', SECOND: survivor})
    try:
        done, _ = run(root, tmp_path, processes="1", **path)
        assert done.returncode == 1, done.stdout + done.stderr
        assert "greycat_test_parallel: error: worker 1 ended with exit code 1" in done.stderr, done.stderr
        assert mark.exists(), "the script left before the process left in the group of the module"
    finally:
        if leftover.exists() and alive(int(leftover.read_text())):
            os.kill(int(leftover.read_text()), signal.SIGKILL)


def test_a_stale_entry_in_running_is_not_stopped(tmp_path):
    """The entry of a worker killed stays in running/ after its module has ended, and its process ID may go to another
    process: a failure stops only the entries that are still a module (`module_form`): its `timeout`, the copy of the
    script that becomes it, or that copy read while it becomes `timeout`. The failing module writes such an entry, for
    a process of its own that is none of these, in a group of its own (`set -m`): the run waits for the group of a
    module, and would kill a process left in it."""
    decoy = tmp_path / "decoy"
    stale = f'set -m; sleep 30 & echo $! > ../../running/9; echo $! > {decoy}'
    root, _ = server(tmp_path, modules(), before={FIRST: stale},
                     outputs={FIRST: ("tests success: 1, failed: 1, skipped: 0", 1)})
    try:
        done, _ = run(root, tmp_path, processes="1")
        assert done.returncode == 1, done.stdout + done.stderr
        assert f"greycat_test_parallel: FAILED {FIRST} (worker" in done.stdout
        assert alive(int(decoy.read_text()))
    finally:
        if decoy.exists() and decoy.read_text().strip() and alive(int(decoy.read_text())):
            os.kill(int(decoy.read_text()), signal.SIGKILL)


def test_a_module_not_yet_become_timeout_is_stopped(tmp_path):
    """A module whose subshell has not yet become `timeout` is still a copy of the script, with its command line: a
    failure stops it too, instead of letting it run to its timeout. The failing module writes such an entry: a
    process with the command line of the script (20 workers: `sleep 20` stands in for the argument). Its command line
    is checked: where `sleep` reads its own name to choose what to run (a multi-call build of the system tools), the
    stand-in cannot be made, and the test says so instead of passing without it.
    The server folder sits under a folder with a long name, so that this command line passes 132 columns, the width of
    `ps -w`, and COLUMNS is 40. The script compares its own command line, read once, with the stand-in's: if either
    read is cut (`ps -w`, or no `-w` at all) while the other is whole, they differ and the stand-in is left running.
    Both cut at 132 columns (`ps -w` in both) would still agree, and no test pins that case; no `-w` at all in
    `module_form` fails the case of a failure at 40 columns."""
    base = tmp_path / ("a_folder_deep_enough_" * 6)
    base.mkdir()
    stand_in, seen = base / "stand_in", base / "seen"
    line = f"bash {base / 'server' / 'scripts' / SCRIPT.name}"
    assert len(line) > 140, line
    copy = (f'(exec -a "{line}" sleep 20) & p=$!; '
            f'for _ in $(seq 50); do a="$(ps -ww -o args= -p $p)"; [ "$a" = "{line} 20" ] && break; sleep 0.1; done; '
            f'echo "$a" > {seen}; echo $p > ../../running/99; echo $p > {stand_in}')
    root, _ = server(base, modules(), before={FIRST: copy},
                     outputs={FIRST: ("tests success: 1, failed: 1, skipped: 0", 1)})
    try:
        done, _ = run(root, base, processes="20", COLUMNS="40")
        assert done.returncode == 1, done.stdout + done.stderr
        assert f"greycat_test_parallel: FAILED {FIRST} (worker" in done.stdout
        assert seen.read_text().strip() == f"{line} 20"
        pid = int(stand_in.read_text())
        deadline = time.monotonic() + 5
        while alive(pid) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert not alive(pid)
    finally:
        if stand_in.exists() and stand_in.read_text().strip() and alive(int(stand_in.read_text())):
            os.kill(int(stand_in.read_text()), signal.SIGKILL)


def test_a_module_that_survives_its_first_stop_is_stopped_again(tmp_path):
    """A signal sent to a bash child just started may be lost: the child still holds its parent's traps for a moment.
    A stop therefore sends TERM again every 0.1 s while the module is still the subshell that becomes `timeout`. The
    failing module writes such an entry: a bash with the command line of the script (20 workers: it runs a file named
    `20`), which survives its first TERM, as a child that lost it would, and ends on the second. It runs in a group of
    its own (`set -m`), as a module does: not in the group of the failing module, which the run waits for."""
    line = f"bash {tmp_path / 'server' / 'scripts' / SCRIPT.name}"
    child, ready, first, second = (tmp_path / name for name in ("child", "ready", "first", "second"))
    (tmp_path / "20").write_text(f"trap 'if [ -e {first} ]; then : > {second}; exit 0; fi; : > {first}' TERM\n"
                                 f": > {ready}\n"
                                 "while :; do sleep 1 & wait $!; done\n")
    start = (f'set -m; (cd {tmp_path} && exec -a "{line}" bash 20) & p=$!; '
             f'for _ in $(seq 50); do [ -e {ready} ] && break; sleep 0.1; done; '
             f'echo $p > ../../running/99; echo $p > {child}')
    root, _ = server(tmp_path, modules(), before={FIRST: start},
                     outputs={FIRST: ("tests success: 1, failed: 1, skipped: 0", 1)})
    try:
        done, _ = run(root, tmp_path, processes="20")
        assert done.returncode == 1, done.stdout + done.stderr
        assert ready.exists(), "the stand-in never set its trap"
        pid = int(child.read_text())
        deadline = time.monotonic() + 5
        while alive(pid) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert first.exists() and second.exists(), "the stand-in was not sent TERM a second time"
        assert not alive(pid)
    finally:
        if child.exists() and child.read_text().strip() and alive(int(child.read_text())):
            os.kill(int(child.read_text()), signal.SIGKILL)


def test_an_entry_that_cannot_be_read_is_skipped(tmp_path):
    """An entry of running/ may disappear while a stop reads it (its worker removes it once its module is dead): it is
    skipped, never an error of the script. The failing module leaves an entry that cannot be read: a folder."""
    root, _ = server(tmp_path, modules(), before={FIRST: "mkdir ../../running/9"},
                     outputs={FIRST: ("tests success: 1, failed: 1, skipped: 0", 1)})
    done, _ = run(root, tmp_path, processes="1")
    assert done.returncode == 1, done.stdout + done.stderr
    assert f"greycat_test_parallel: FAILED {FIRST} (worker" in done.stdout
    # the script went on to its results: the failure of the module, and nothing about a worker or itself
    assert f"greycat_test_parallel: error: {FIRST}: exit code 1" in done.stderr, done.stderr
    assert "ended with exit code" not in done.stderr, done.stderr


@pytest.mark.parametrize("twice", [False, True], ids=["once", "twice"])
def test_a_signal_when_the_stop_file_cannot_be_written_still_waits_for_the_module(tmp_path, twice):
    """TERM to the whole group (a terminal, verify.sh) when the stop file cannot be written (a full disk; here a folder
    stands in its place): the worker fails in its signal trap and dies (set -e); its EXIT trap stops its module and
    waits for it, a second signal during that wait included, and the script, which cannot write the stop file either,
    still waits for its workers. The module ignores TERM: it is killed 2 s after being stopped, before the script
    leaves."""
    ready = tmp_path / "ready"
    root, runs = server(tmp_path, modules(),
                        before={FIRST: f"mkdir ../../stop; trap '' TERM INT HUP; : > {ready}; exec sleep 30"})
    script = subprocess.Popen(["bash", str(root / "scripts" / SCRIPT.name), "1"], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True, env=environment(tmp_path), start_new_session=True,
                              cwd=root)
    try:
        deadline = time.monotonic() + 10
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        os.killpg(script.pid, signal.SIGTERM)
        if twice:
            try:
                script.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                os.killpg(script.pid, signal.SIGTERM)
        _, errors = script.communicate(timeout=20)
        # checked at once: the module died before the script left
        left = [pid for pid in fake_pids(runs, FIRST) if alive(pid)]
    finally:
        if script.poll() is None:
            os.killpg(script.pid, signal.SIGKILL)
        for pid in fake_pids(runs, FIRST) if runs.exists() else []:
            if alive(pid):
                os.kill(pid, signal.SIGKILL)
    assert script.returncode == 143, errors
    assert "stopped by a signal" in errors
    assert left == []


def test_a_module_unknown_to_greycat_fails(tmp_path):
    """The file exists, but GreyCat does not know the module (the real message of GreyCat 8.4.666, exit code 5)."""
    root, _ = server(tmp_path, modules(), outputs={"writer_test": ("No test function or module named: writer_test", 5)})
    done, _ = run(root, tmp_path)
    assert done.returncode == 1
    assert "writer_test: exit code 5" in done.stderr


@pytest.mark.parametrize("case, said", [
    ("twin", "two test files make the same module parser_test"),
    ("processes", "usage: greycat_test_parallel.sh PROCESSES"),
    ("no greycat", "GreyCat is not installed"),
    # a @test outside a *_test.gcl file runs under `greycat test`, never by module, in every form that GreyCat runs
    ("hidden test", "src/api/hidden.gcl holds @test (line 1), but only the *_test.gcl files are run"),
    ("hidden inline", "src/api/hidden.gcl holds @test (line 1)"),
    ("hidden line comment", "src/api/hidden.gcl holds @test (line 1)"),
    ("hidden block comment", "src/api/hidden.gcl holds @test (line 1)"),
    ("hidden with another annotation", "src/api/hidden.gcl holds @test (line 1)"),
    ("no test", "src/api/empty_test.gcl has no @test function"),
    ("timeout", "MODULE_TIMEOUT_SECONDS must be a whole number of seconds"),
    ("no ps", "ps not found"),
    # a test in another included folder would never run
    ("other include", 'project.gcl must include src alone (@include("src");), it has: @include("src");\n@include("extra");'),
    ("unreadable", "src/api/model.gcl cannot be read (grep returned 2)"),
])
def test_a_wrong_setting_stops_before_any_module(tmp_path, case, said):
    order = modules(empty_test=0) if case == "no test" else modules()
    root, runs = server(tmp_path, order, twin="parser_test" if case == "twin" else None)
    if case == "no greycat":
        (root / "bin" / "greycat").unlink()
    if case == "other include":
        (root / "project.gcl").write_text('@include("src");\n@include("extra");\n')
    if case == "unreadable":
        if os.geteuid() == 0:
            pytest.skip("root reads every file")
        (root / "src" / "api" / "model.gcl").write_text("fn f() {}\n")
        (root / "src" / "api" / "model.gcl").chmod(0)
    hidden = {"hidden test": "@test\nfn hidden() {}\n", "hidden inline": "@test fn hidden() {}\n",
              "hidden line comment": "@test // note\nfn hidden() {}\n",
              "hidden block comment": "@test /* note */\nfn hidden() {}\n",
              "hidden with another annotation": "@test @expose\nfn hidden() {}\n"}
    if case in hidden:
        (root / "src" / "api" / "hidden.gcl").write_text(hidden[case])
    extra = {"MODULE_TIMEOUT_SECONDS": "5s"} if case == "timeout" else {}
    if case == "no ps":
        # every command of the system but ps
        tools = tmp_path / "tools_without_ps"
        tools.mkdir()
        for folder in ("/bin", "/usr/bin", str(Path(shutil.which("bash")).parent)):
            for command in Path(folder).iterdir():
                # lexists: on Linux /bin is /usr/bin, and a broken link would otherwise be made twice
                if command.name != "ps" and not os.path.lexists(tools / command.name):
                    (tools / command.name).symlink_to(command)
        extra["PATH"] = str(tools)
    done, _ = run(root, tmp_path, processes="0" if case == "processes" else "4", **extra)
    assert done.returncode == 1, done.stdout + done.stderr
    assert said in done.stderr, done.stderr
    assert not runs.exists()


@pytest.mark.parametrize("form", ["@test fn test_1() {}", "@test // note\nfn test_1() {}",
                                  "@test /* note */\nfn test_1() {}", "@test @expose\nfn test_1() {}"],
                         ids=["inline", "line comment", "block comment", "another annotation"])
def test_an_inline_test_counts_in_its_file(tmp_path, form):
    """A test file holds `@test` alone and one inline form: both count. GreyCat runs two; if it ran one, the run
    would fail with "1 tests run, … declares 2"."""
    root, _ = server(tmp_path, modules(), outputs={"writer_test": ("tests success: 2, failed: 0, skipped: 0", 0)})
    (root / "src" / "api" / "writer_test.gcl").write_text(f"@test\nfn test_0() {{}}\n{form}\n// @test in a comment\n")
    done, _ = run(root, tmp_path)
    assert done.returncode == 0, done.stdout + done.stderr
    (root / "src" / "api" / "writer_test.gcl").write_text(f"@test\nfn test_0() {{}}\n{form}\n@test\nfn test_2() {{}}\n")
    done, _ = run(root, tmp_path)
    assert done.returncode == 1
    assert "writer_test: 2 tests run, src/api/writer_test.gcl declares 3 @test functions" in done.stderr, done.stderr
