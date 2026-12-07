"""Tests of k8s/fetch.sh, the init container of the GreyCat pod, against local git repositories, with a stand-in for
deploy/launcher/assemble.sh.

Every token here is a fake test value, not a secret.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FETCH = ROOT / "k8s" / "fetch.sh"
GIT = shutil.which("git")
TOKEN = "test-account:test-token-89ab"  # fake test value


def git(cwd, *args):
    return subprocess.run([GIT, "-C", str(cwd), *args], check=True, capture_output=True, text=True,
                          env={**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}).stdout.strip()


def repository(path, files):
    """A git repository at path with files ({relative path: (text, mode)}), its commit."""
    path.mkdir(parents=True)
    git(path, "init", "-q")
    git(path, "config", "uploadpack.allowAnySHA1InWant", "true")
    for name, (text, mode) in files.items():
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text(text)
        (path / name).chmod(mode)
    git(path, "add", "-A")
    git(path, "-c", "user.name=test", "-c", "user.email=test@example.test", "commit", "-q", "-m", "test")
    return git(path, "rev-parse", "HEAD")


ASSEMBLE = '#!/usr/bin/env bash\necho "$1 $2" >> "$ASSEMBLED"\nmkdir -p "$2"\n'


@pytest.fixture
def pod(tmp_path):
    """This repository with a program, a bin folder whose git logs its command lines, and the folders of the pod."""
    commit = repository(tmp_path / "code", {
        "deploy/launcher/assemble.sh": (ASSEMBLE, 0o755),
        "examples/hello/project.gcl": ("fn main() {}\n", 0o644),
    })
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "git").write_text(f'#!/usr/bin/env bash\necho "$* header=${{GIT_CONFIG_VALUE_0:+set}}" >> "{tmp_path}/git.log"\n'
                                 f'exec "{GIT}" "$@"\n')
    # timeout is not on every machine (macOS): a stand-in that runs the command.
    (bin_dir / "timeout").write_text('#!/usr/bin/env bash\nshift\nexec "$@"\n')
    for tool in ("git", "timeout"):
        (bin_dir / tool).chmod(0o755)
    (tmp_path / "secrets").mkdir()
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path), "WORK": str(tmp_path / "work"),
           "SECRETS": str(tmp_path / "secrets"), "ASSEMBLED": str(tmp_path / "assembled"),
           "CODE_REPOSITORY": f"file://{tmp_path / 'code'}", "CODE_COMMIT": commit, "PROGRAM_FOLDER": "examples/hello"}
    return tmp_path, env


def fetch(env, **changes):
    env = {k: v for k, v in {**env, **changes}.items() if v is not None}
    return subprocess.run(["bash", str(FETCH)], env=env, capture_output=True, text=True, timeout=30)


def test_the_server_folder_is_assembled_from_the_program_at_the_commit(pod):
    tmp, env = pod
    run = fetch(env)
    assert run.returncode == 0, run.stderr
    assert (tmp / "assembled").read_text() == f"{tmp}/work/code/examples/hello {tmp}/work/assembled\n"
    assert (tmp / "work" / "assembled").is_dir() and not (tmp / "work" / "code").exists()


def test_a_commit_that_the_repository_does_not_hold_stops_the_pod(pod):
    tmp, env = pod
    run = fetch(env, CODE_COMMIT="0" * 40)
    assert run.returncode != 0 and "cannot be fetched" in run.stderr
    assert not (tmp / "assembled").exists()


@pytest.mark.parametrize("changes, message", [
    ({"PROGRAM_FOLDER": "examples/../.."}, "goes out of its repository"),
    ({"PROGRAM_FOLDER": "/etc"}, "not a relative path"),
    ({"CODE_COMMIT": "main"}, "CODE_COMMIT"),
    ({"CODE_REPOSITORY": "ssh://example.test/x"}, "CODE_REPOSITORY"),
])
def test_wrong_settings_stop_before_git(pod, changes, message):
    tmp, env = pod
    run = fetch(env, **changes)
    assert run.returncode == 1 and message in run.stderr
    assert not (tmp / "git.log").exists()


def test_the_read_token_goes_to_git_through_its_environment_only(pod):
    tmp, env = pod
    (tmp / "secrets" / "code").write_text(TOKEN)
    run = fetch(env)
    assert run.returncode == 0, run.stderr
    log = (tmp / "git.log").read_text()
    assert "test-token-89ab" not in log
    assert any(line.startswith("-C") and " fetch " in line and line.endswith("header=set") for line in log.splitlines())


def test_a_program_of_another_repository_is_fetched_at_its_commit(pod):
    tmp, env = pod
    commit = repository(tmp / "program", {"project.gcl": ("fn main() {}\n", 0o644)})
    run = fetch(env, PROGRAM_REPOSITORY=f"file://{tmp / 'program'}", PROGRAM_COMMIT=commit, PROGRAM_FOLDER=".")
    assert run.returncode == 0, run.stderr
    assert (tmp / "assembled").read_text() == f"{tmp}/work/program/. {tmp}/work/assembled\n"
    assert not (tmp / "work" / "program").exists()


def test_a_program_commit_without_its_repository_is_refused(pod):
    tmp, env = pod
    run = fetch(env, PROGRAM_COMMIT="1" * 40)
    assert run.returncode == 1 and "PROGRAM_COMMIT is set without PROGRAM_REPOSITORY" in run.stderr
    assert not (tmp / "assembled").exists()
