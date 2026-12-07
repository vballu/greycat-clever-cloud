"""Tests of the start script of the loader application (start.sh), with fake uv and python3 programs.

An unknown task stops everything before anything runs, with code 1: the application never stays in place doing
nothing.
"""
import re
import shutil
import subprocess
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent.parent


@pytest.fixture
def app(tmp_path):
    folder, tools = tmp_path / "loader", tmp_path / "bin"
    folder.mkdir()
    tools.mkdir()
    shutil.copy(HERE / "start.sh", folder / "start.sh")
    # uv records its arguments, and fails when the file "fails" is beside it; python3 starts no server
    (tools / "uv").write_text('#!/bin/bash\necho "$@" >> "$(dirname "$0")/../launched.txt"\n'
                              '[ ! -e "$(dirname "$0")/fails" ]\n')
    (tools / "python3").write_text("#!/bin/bash\nexit 0\n")
    for name in ("uv", "python3"):
        (tools / name).chmod(0o755)
    for name in ("bash", "dirname", "mkdir"):
        (tools / name).symlink_to(shutil.which(name))
    return folder, tools


def run(app, task):
    folder, tools = app
    done = subprocess.run(["bash", str(folder / "start.sh")], env={"PATH": str(tools), "TASK": task},
                          capture_output=True, text=True, timeout=30)
    log = tools.parent / "launched.txt"
    return done, log.read_text().split() if log.exists() else []


def test_an_unknown_task_stops_everything_with_an_error_code(app):
    done, launched = run(app, "lod")
    assert done.returncode == 1 and "unknown task: lod" in done.stderr
    assert launched == []


def test_a_known_task_runs_and_its_end_is_said(app):
    done, launched = run(app, "load")
    assert "loader.py" in launched and "task load done" in done.stdout


def test_a_failed_task_is_said_on_the_error_output(app):
    (app[1] / "fails").touch()
    done, launched = run(app, "load")
    assert "loader.py" in launched and "task load failed" in done.stderr


def test_the_health_check_serves_an_empty_folder_of_its_own_not_tmp(app):
    """The health server does not publish /tmp on the public port 8080: it serves an empty folder of its own."""
    folder, tools = app
    (tools / "python3").write_text('#!/bin/bash\necho "$@" >> "$(dirname "$0")/../health.txt"\nexit 0\n')
    done, _ = run(app, "")
    assert done.returncode == 0, done.stderr
    served = (tools.parent / "health.txt").read_text()
    assert "--directory work/health" in served and "/tmp" not in served
    assert list((folder / "work" / "health").iterdir()) == []


def test_the_packages_of_the_tasks_are_pinned_and_checked_by_their_hashes():
    """boto3 is not downloaded without version nor hash at each task, with the secrets of the installation in the
    environment. The tasks run with `uv run --locked`: versions of pyproject.toml, SHA-256 hashes of uv.lock, checked
    by uv at the installation."""
    runs = [line for line in (HERE / "start.sh").read_text().splitlines()
            if re.search(r"\buv run ", line) and not line.lstrip().startswith("#")]
    assert runs and all("--locked" in line and "--with" not in line for line in runs), runs
    assert re.findall(r'"([a-z0-9-]+)==[0-9.]+"', (HERE / "pyproject.toml").read_text()) == ["boto3"]
    lock = (HERE / "uv.lock").read_text()
    for block in lock.split("[[package]]")[1:]:
        if 'source = { virtual = "." }' in block:
            continue
        assert re.search(r'hash = "sha256:[0-9a-f]{64}"', block), block.splitlines()[1]
    done = subprocess.run(["uv", "lock", "--check"], cwd=HERE, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr


def test_the_preparation_is_a_task_of_its_own(app):
    done, launched = run(app, "prepare")
    assert "prepare.py" in launched and "loader.py" not in launched and "task prepare done" in done.stdout
