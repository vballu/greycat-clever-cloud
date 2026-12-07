"""Tests of the script of the automation application (clevercloud/automate.sh), offline.

Each test builds an application folder of its own, laid out as the repository: the script at its place, mise.toml at
the root, and fake tools in extensions/sparql/tools that only print what they receive. A fake uv comes first in PATH.
Every password here is a fake test value, not a secret.
"""

import base64
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import time
import urllib.request
from pathlib import Path

import pytest

MODULE = Path(__file__).resolve().parent.parent
ROOT = MODULE.parent.parent.parent
SCRIPT = "extensions/sparql/deploy/clevercloud/automate.sh"
SECONDS = 20  # longest run of one script

FAKE_TOOLS = {
    "load_triples.py": "import os, sys\nprint('load_triples ran against', os.environ.get('TARGET_URL'))\n"
                       "sys.exit(int(os.environ.get('FAKE_LOAD_CODE', '0')))\n",
    "verify.py": "print('verify ran')\n",
    "benchmark.py": "import os\npath = os.environ['BENCHMARK_QUERIES_FILE']\n"
                    "print('benchmark read', path, open(path).read())\n"
                    "print('raw queries', os.environ.get('AUTOMATE_BENCHMARK_QUERIES', 'unset'))\n",
    "slow.py": "import signal, sys, time\n"
               "signal.signal(signal.SIGTERM, lambda *_: (print('slow stopped', flush=True), sys.exit(0)))\n"
               "print('slow started', flush=True)\ntime.sleep(60)\n",
}

# uv: every call is recorded; "run ... python TASK.py" runs the task with the python3 of the machine.
FAKE_UV = """#!/usr/bin/env bash
echo "uv $*" >> "$FAKE_LOG"
if [ "$1" = run ]; then
  while [ "$1" != python ]; do shift; done
  shift
  exec python3 "$@"
fi
"""

PYTHON_RELEASE = re.search(r'^python = "([0-9.]+)"$', (ROOT / "mise.toml").read_text(), re.MULTILINE).group(1)


def write(path, text, executable=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    if executable:
        path.chmod(path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def group_gone(group):
    """True once no process of the group remains, within 5 s: the processes left by a killed script are reaped by
    the system, not by the test."""
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.killpg(group, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            pass  # macOS, while only killed processes not yet reaped are left in the group
        time.sleep(0.05)
    return False


def end_group(process):
    """Kills every process that the script started, then checks that none is left: a health server left behind would
    stay up for hours, reachable from the network."""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):  # PermissionError: macOS, only ended processes are left
        pass
    process.wait(timeout=SECONDS)
    for stream in (process.stdout, process.stderr):
        if stream:
            stream.close()
    assert group_gone(process.pid), f"processes of the script {process.args} are still running"


class App:
    """An application folder, laid out as the repository. Each script runs in a process group of its own, killed whole
    when the test ends, whatever its result."""

    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.home = tmp_path / "app"
        write(self.home / SCRIPT, (ROOT / SCRIPT).read_text(), True)
        shutil.copy(ROOT / "mise.toml", self.home / "mise.toml")
        for name, text in FAKE_TOOLS.items():
            write(self.home / "extensions" / "sparql" / "tools" / name, text)
        self.bin = tmp_path / "fakebin"
        write(self.bin / "uv", FAKE_UV, True)
        self.log = tmp_path / "calls.log"
        self.log.touch()
        self.processes = []
        self.env = {
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}", "HOME": str(tmp_path), "FAKE_LOG": str(self.log),
            "TMPDIR": str(tmp_path),
            # The health server of the tests listens on the loopback only, never on the network of the machine.
            "AUTOMATE_TEST_HEALTH_BIND": "127.0.0.1",
        }

    def start(self, *args, merged=True, **env):
        process = subprocess.Popen([str(self.home / SCRIPT), *args], stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT if merged else subprocess.PIPE, text=True,
                                   env={**self.env, **env}, cwd=self.tmp, start_new_session=True)
        self.processes.append(process)
        return process

    def run(self, *args, **env):
        process = self.start(*args, merged=False, **env)
        stdout, stderr = process.communicate(timeout=SECONDS)  # past it, the test fails and its end kills the group
        return subprocess.CompletedProcess(process.args, process.returncode, stdout, stderr)

    def end(self):
        for process in self.processes:
            end_group(process)

    def calls(self):
        return self.log.read_text().splitlines()


@pytest.fixture
def app(tmp_path):
    application = App(tmp_path)
    yield application
    application.end()


@pytest.fixture
def running(app):
    port = free_port()
    return {"AUTOMATE_TEST_HEALTH_PORT": str(port), "TARGET_URL": "http://greycat.test:8080"}, port


def read_until(process, text):
    """The lines of process up to the one that holds text. Fails at once if the process ends first."""
    deadline = time.monotonic() + SECONDS
    lines = []
    while time.monotonic() < deadline:
        line = process.stdout.readline()
        if not line:
            pytest.fail(f"the script ended before \"{text}\": {lines}")
        lines.append(line.rstrip("\n"))
        if text in line:
            return lines
    pytest.fail(f"no \"{text}\" in {SECONDS} s: {lines}")


def healthy(port):
    deadline = time.monotonic() + SECONDS
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2) as answer:
                return answer.status
        except OSError:
            time.sleep(0.2)
    pytest.fail(f"the health server does not answer on port {port}")


def refused(port):
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2).close()
    except OSError:
        return True
    return False


def stop(process):
    process.send_signal(signal.SIGTERM)
    try:
        return process.wait(timeout=SECONDS)
    finally:
        process.kill()


# --- build ------------------------------------------------------------------------------------------------------------

def test_the_build_installs_the_locked_packages_with_the_python_of_mise_toml(app):
    run = app.run("build")
    assert run.returncode == 0, run.stderr
    assert app.calls() == [f"uv sync --locked --python {PYTHON_RELEASE}"]


def test_the_build_stops_without_a_python_release_in_mise_toml(app):
    write(app.home / "mise.toml", "[tools]\nuv = \"0.13.10\"\n")
    run = app.run("build")
    assert run.returncode == 1 and "mise.toml names no Python release" in run.stderr
    assert app.calls() == []


def test_every_uv_call_of_the_build_is_bounded_in_time():
    # uv downloads Python and the packages with a limit on each read only: a server that sends slowly would hold the
    # build without end.
    calls = [line.strip() for line in (ROOT / SCRIPT).read_text().splitlines()
             if re.search(r"(^|\s)uv (sync|venv|pip|python)\b", line) and not line.lstrip().startswith("#")]
    assert calls and all(re.search(r"\btimeout 1800 uv ", call) for call in calls), calls


@pytest.mark.parametrize("args", [[], ["other"]])
def test_an_unknown_command_is_refused(app, args):
    run = app.run(*args)
    assert run.returncode == 1 and "usage: automate.sh build|run" in run.stderr


def test_a_second_instance_is_refused(app):
    run = app.run("run", INSTANCE_NUMBER="1")
    assert run.returncode == 1 and "one instance only" in run.stderr


# --- run --------------------------------------------------------------------------------------------------------------

def test_the_tasks_run_in_order_then_the_application_stays_up(app, running):
    env, port = running
    process = app.start("run", **env, AUTOMATE_TASKS="load_triples, verify")
    lines = read_until(process, "task verify done")
    assert "load_triples ran against http://greycat.test:8080" in lines and "verify ran" in lines
    assert lines.index("task load_triples done") < lines.index("verify ran")
    assert f"run --python {PYTHON_RELEASE} --locked python load_triples.py" in " ".join(app.calls())
    assert healthy(port) == 200
    assert stop(process) == 0


def test_the_sequence_stops_at_the_first_failed_task_and_the_application_stays_up(app, running):
    env, port = running
    process = app.start("run", **env, AUTOMATE_TASKS="load_triples,verify", FAKE_LOAD_CODE="3")
    lines = read_until(process, "task load_triples failed (code 3)")
    assert healthy(port) == 200
    assert stop(process) == 0
    assert "verify ran" not in lines + process.stdout.read().splitlines()


def test_a_stop_signal_is_passed_on_to_the_running_task(app, running):
    env, _ = running
    process = app.start("run", **env, AUTOMATE_TASKS="slow,verify")
    read_until(process, "slow started")
    assert stop(process) == 0
    rest = process.stdout.read()
    assert "slow stopped" in rest and "verify ran" not in rest


@pytest.mark.parametrize("tasks, message", [("load_triples,unknown", "does not exist"),
                                            ("load_triples,../x", "a task is")])
def test_an_unknown_task_stops_everything_before_any_runs(app, running, tasks, message):
    env, _ = running
    run = app.run("run", **env, AUTOMATE_TASKS=tasks)
    assert run.returncode == 1 and message in run.stderr
    assert not any(" run " in f" {call} " for call in app.calls())


def test_the_benchmark_query_file_is_written_on_the_disk_of_the_application(app, running):
    env, port = running
    queries = '[{"id": "q1", "family": "join", "text": "SELECT * { ?s ?p ?o }"}]'
    encoded = base64.b64encode(queries.encode()).decode()
    process = app.start("run", **env, AUTOMATE_TASKS="benchmark", AUTOMATE_BENCHMARK_QUERIES=encoded)
    lines = read_until(process, "task benchmark done")
    (read,) = [line for line in lines if line.startswith("benchmark read ")]
    path = read.split()[2]
    assert read == f"benchmark read {path} {queries}"
    assert path == str((app.home / "work" / "benchmark_queries.json").resolve())
    # The raw value served its purpose: the tool sees the file only.
    assert "raw queries unset" in lines
    assert healthy(port) == 200
    assert stop(process) == 0


def test_the_benchmark_without_a_query_file_is_refused(app, running):
    env, _ = running
    run = app.run("run", **env, AUTOMATE_TASKS="verify,benchmark")
    assert run.returncode == 1 and "task benchmark: no benchmark query file" in run.stderr
    assert not any(call.startswith("uv run") for call in app.calls())


def test_a_query_file_that_is_not_base64_is_refused(app, running):
    env, _ = running
    run = app.run("run", **env, AUTOMATE_TASKS="benchmark", AUTOMATE_BENCHMARK_QUERIES="not base64 !")
    assert run.returncode == 1 and "AUTOMATE_BENCHMARK_QUERIES is not base64" in run.stderr
    assert not any(call.startswith("uv run") for call in app.calls())


def test_without_tasks_the_application_waits(app, running):
    env, port = running
    process = app.start("run", **env)
    read_until(process, "no task requested")
    assert healthy(port) == 200
    assert stop(process) == 0


def test_no_process_of_the_script_outlives_its_test(app, running):
    # A test that fails or times out kills the script alone, as below: its health server must not stay up, orphaned.
    env, port = running
    process = app.start("run", **env)
    read_until(process, "no task requested")
    assert healthy(port) == 200
    process.kill()
    process.wait(timeout=SECONDS)
    assert healthy(port) == 200  # the orphan still answers: only the end of the process group stops it
    end_group(process)
    assert refused(port)


def test_the_health_server_listens_on_the_loopback_only_in_the_tests(app, running):
    assert '--bind "${AUTOMATE_TEST_HEALTH_BIND:-0.0.0.0}"' in (ROOT / SCRIPT).read_text()
    env, port = running
    process = app.start("run", **env)
    read_until(process, "no task requested")
    assert healthy(port) == 200
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("192.0.2.1", 9))  # no packet is sent: this only picks the address of the machine
            address = probe.getsockname()[0]
        except OSError:
            address = None
    if address is None or address.startswith("127."):
        pytest.skip("the machine has no address other than the loopback")
    with pytest.raises(OSError):
        socket.create_connection((address, port), timeout=2).close()
    assert stop(process) == 0
