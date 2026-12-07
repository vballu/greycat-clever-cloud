"""The security checks workflow (.forgejo/workflows/security.yml), read as YAML; its steps that look at the repository
run on fake repositories built in tmp_path, and its shellcheck and bandit steps run for real on this repository."""
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent.parent
WORKFLOWS = ROOT / ".forgejo" / "workflows"
TEXT = (WORKFLOWS / "security.yml").read_text()
WORKFLOW = yaml.safe_load(TEXT)
CI = yaml.safe_load((WORKFLOWS / "ci.yml").read_text())
PLATFORM = (ROOT / "scripts" / "platform" / "verify_on_platform.sh").read_text()
JOB = WORKFLOW["jobs"]["checks"]


def step(name):
    return next(s for s in JOB["steps"] if s["name"] == name)


def run_step(name, repository, extra_env=None, timeout=20):
    """Runs the shell of a step from a job folder whose repository is `repository`."""
    work = repository.parent
    env = {**os.environ, "CI_WORK": str(work), **(extra_env or {})}
    return subprocess.run(["bash", "-c", step(name)["run"]], env=env, capture_output=True, text=True, timeout=timeout)


def git(repository, *args):
    subprocess.run(["git", "-C", str(repository), *args], check=True, capture_output=True, timeout=10,
                   env={**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})


@pytest.fixture
def repository(tmp_path):
    repo = tmp_path / "repository"
    repo.mkdir()
    git(repo, "init", "--quiet", "-b", "develop")
    return repo


def commit(repo, name, content="x\n"):
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    git(repo, "add", name)
    git(repo, "commit", "--quiet", "--no-gpg-sign", "-m", f"add {name}")


def test_the_triggers_are_the_pull_requests_and_pushes_of_develop_and_main():
    assert WORKFLOW[True] == {"pull_request": {"branches": ["develop", "main"]}, "push": {"branches": ["develop", "main"]}}


def test_the_job_runs_on_the_checks_runner_and_fails_fast_without_its_tags_like_ci():
    assert JOB["runs-on"] == "${{ vars.CHECKS_RUNNER_TAG }}"
    assert JOB["strategy"] == CI["jobs"]["secrets"]["strategy"]
    assert set(re.findall(r"\bvars\.(\w+)", TEXT)) == {"SECRETS_RUNNER_TAG", "CHECKS_RUNNER_TAG"}
    assert not re.search(r"(?<![\w./-])secrets\.", TEXT)
    assert not {"container", "services", "env", "defaults"} & set(JOB) and "env" not in WORKFLOW
    assert all("uses" not in s for s in JOB["steps"])
    assert isinstance(JOB["timeout-minutes"], int) and JOB["timeout-minutes"] <= 30


def test_the_checkout_is_the_one_of_ci_with_the_token_in_the_environment_only():
    checkout = step("Check out the whole history")
    ci_checkout = CI["jobs"]["secrets"]["steps"][0]
    assert checkout["env"] == ci_checkout["env"]
    assert "token" not in checkout["run"].lower()
    assert "'+refs/heads/*:refs/remotes/origin/*'" in checkout["run"], "every branch, for the forbidden files"
    assert step("Remove the folder of the job")["if"] == "always()"


def test_one_gitleaks_only_the_one_of_ci():
    assert "gitleaks" not in "".join(s["run"] for s in JOB["steps"])


def test_the_tools_are_pinned_and_uv_is_the_release_of_the_platform_script():
    install = step("Install the tools")
    assert re.fullmatch(r"[0-9a-f]{64}", install["env"]["TRIVY_SHA256"])
    assert "sha256sum -c" in install["run"]
    assert re.fullmatch(r"\d+\.\d+\.\d+(\.\d+)?", step("Shell scripts")["env"]["SHELLCHECK_PY_VERSION"])
    assert re.fullmatch(r"\d+\.\d+\.\d+", step("Python code")["env"]["BANDIT_VERSION"])
    version = re.search(r"sed -n '(s/\^UV_VERSION=[^']*)'", install["run"]).group(1)
    checksum = re.search(r"sed -n '(s/\^UV_SHA256=[^']*)'", install["run"]).group(1)
    for script, name in ((version, "UV_VERSION"), (checksum, "UV_SHA256")):
        found = subprocess.run(["sed", "-n", script], input=PLATFORM, capture_output=True, text=True, timeout=5).stdout
        assert found.strip() == re.search(rf"^{name}=(\S+)$", PLATFORM, re.M).group(1)


def test_trivy_reads_only_its_embedded_checks_under_a_timeout():
    calls = [line.strip() for line in TEXT.splitlines() if re.search(r"/trivy\"? config\b", line)]
    assert calls == ['timeout 600 "$CI_WORK/bin/trivy" config --skip-check-update --quiet --exit-code 1 '
                     '--severity MEDIUM,HIGH,CRITICAL --skip-dirs .terraform .']


@pytest.mark.parametrize("name", [".env", "deploy/linux/terraform.tfstate", "terraform.tfstate.backup", "a/plan.tfplan",
                                  "examples/hello/terraform.tfvars", "main_override.tf", "keys/server.pem",
                                  "wg.key", "id_ed25519", "id_rsa.pub", ".netrc", "clever-tools.json",
                                  "allowed_signers", "cert.p12", ".env.local"])
def test_a_forbidden_file_in_any_commit_of_any_branch_fails(repository, name):
    commit(repository, "README.md")
    git(repository, "checkout", "--quiet", "-b", "feature")
    commit(repository, name)
    git(repository, "rm", "--quiet", name)
    git(repository, "commit", "--quiet", "--no-gpg-sign", "-m", "remove")
    git(repository, "checkout", "--quiet", "develop")
    result = run_step("Forbidden files in any commit", repository)
    assert result.returncode == 1 and name in result.stdout


def test_examples_of_variables_and_ordinary_files_pass(repository):
    for name in ("examples/hello/terraform.tfvars.example", "deploy/cke/main.tf", "keys.md", "scripts/verify.sh"):
        commit(repository, name)
    result = run_step("Forbidden files in any commit", repository)
    assert result.returncode == 0 and "No forbidden file in the history." in result.stdout


def fake_uvx(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "uvx").write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$CI_WORK/uvx-args"\n')
    (bin_dir / "uvx").chmod(0o755)


def test_bandit_reads_the_python_code_but_not_the_tests(repository, tmp_path):
    for name in ("scripts/walkthrough.py", "scripts/test_verify.py", "tests/test_guard.py", "a/tests/helper.py",
                 "extensions/sparql/tools/conftest.py", "scripts/ci/open_pull_request.py"):
        commit(repository, name)
    fake_uvx(tmp_path)
    result = run_step("Python code", repository, {"BANDIT_VERSION": "1.9.4"})
    assert result.returncode == 0, result.stderr
    args = (tmp_path / "uvx-args").read_text().split()
    assert args[:6] == ["--quiet", "--python", "3.13", "bandit==1.9.4", "--quiet", "--severity-level"]
    assert args[7:] == ["scripts/ci/open_pull_request.py", "scripts/walkthrough.py"]


def test_shellcheck_reads_every_tracked_shell_script_and_the_git_hooks(repository, tmp_path):
    for name in ("scripts/verify.sh", "deploy/linux/hooks/pre_run.sh", "scripts/hooks/pre-commit",
                 "scripts/hooks/pre-push", "README.md"):
        commit(repository, name)
    fake_uvx(tmp_path)
    result = run_step("Shell scripts", repository, {"SHELLCHECK_PY_VERSION": "0.11.0.1"})
    assert result.returncode == 0, result.stderr
    args = (tmp_path / "uvx-args").read_text().split()
    assert args == ["--quiet", "--from", "shellcheck-py==0.11.0.1", "shellcheck", "--severity=warning",
                    "deploy/linux/hooks/pre_run.sh", "scripts/hooks/pre-commit", "scripts/hooks/pre-push",
                    "scripts/verify.sh"]


# The first run downloads the pinned shellcheck-py and bandit through uv, then reads every tracked file.
@pytest.mark.timeout(300)
@pytest.mark.parametrize("name", ["Shell scripts", "Python code"])
def test_the_repository_passes_shellcheck_and_bandit_at_the_pinned_versions(tmp_path, name):
    """The steps of the workflow, with its own versions and settings, on this repository: a finding fails the job, so
    each one is fixed or annotated on its line (`# shellcheck disable=SCxxxx  # reason`, `# nosec Bxxx  # reason`)."""
    assert shutil.which("uvx"), "uv is needed: it installs the pinned tools of the workflow"
    (tmp_path / "repository").symlink_to(ROOT)
    result = run_step(name, tmp_path / "repository", step(name)["env"], timeout=280)
    assert result.returncode == 0, result.stdout[-4000:] + result.stderr[-4000:]
