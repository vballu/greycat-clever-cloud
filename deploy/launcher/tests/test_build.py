"""Tests of the GreyCat build script (scripts/build.sh), with a fake installation and a fake GreyCat.

Nothing counts as a success unless it is one. A build whose GreyCat tests did not run
(zero tests, missing summary) must fail, just like a build with a failing test: otherwise a half-checked service is
delivered.
"""
import shutil
import subprocess
from pathlib import Path

import pytest

from conftest import install_project

HERE = Path(__file__).resolve().parents[1]  # the launcher folder, deploy/launcher


def build(tmp_path, output, code=0, generate=None, project=None):
    """`generate`: the body of a fake scripts/generate_tests.sh, the build hook of the test program, or None for a
    program with no hook. `project`: a project.sh written as it is, in place of the test program's."""
    app = tmp_path / "app"
    (app / "scripts").mkdir(parents=True, exist_ok=True)
    (app / "bin").mkdir()
    shutil.copy(HERE / "build.sh", app / "scripts" / "build.sh")
    if project is not None:
        (app / "scripts" / "project.sh").write_text(project)
    else:
        install_project(app / "scripts" / "project.sh")
        if generate is None:
            with open(app / "scripts" / "project.sh", "a") as text:
                text.write('\nPROJECT_BUILD_HOOK=""\n')
    (app / "scripts" / "install_greycat.sh").write_text("#!/usr/bin/env bash\necho installation\n")
    # like the real one: the tests leave the local storage and one folder per test account in files/
    (app / "bin" / "greycat").write_text(
        f"#!/usr/bin/env bash\nmkdir -p gcdata files/automate files/root\nprintf '%s\\n' '{output}'\nexit {code}\n")
    paths = [app / "scripts" / "install_greycat.sh", app / "bin" / "greycat"]
    if generate is not None:
        (app / "scripts" / "generate_tests.sh").write_text(f"#!/usr/bin/env bash\n{generate}\n")
        paths.append(app / "scripts" / "generate_tests.sh")
    for path in paths:
        path.chmod(0o755)
    done = subprocess.run(["bash", "scripts/build.sh"], cwd=app, capture_output=True, text=True, timeout=60)
    return done, app


def test_a_build_whose_tests_all_pass_succeeds_and_removes_its_storage(tmp_path):
    done, app = build(tmp_path, "tests success: 574, failed: 0, skipped: 0")
    assert done.returncode == 0, done.stderr
    assert not (app / "gcdata").exists()


def test_a_build_leaves_no_file_of_its_test_accounts(tmp_path):
    """Test account folders left in files/ would make GreyCat refuse to create the automate account on first start;
    the launcher would stop and the platform redeploy in a loop."""
    done, app = build(tmp_path, "tests success: 574, failed: 0, skipped: 0")
    assert done.returncode == 0, done.stderr
    assert not (app / "files").exists()


@pytest.mark.parametrize("left", ["gcdata", "files"])
def test_a_build_that_finds_a_storage_or_files_already_there_stops(tmp_path, left):
    """A folder already there would come from somewhere other than the tests: the build stops without starting or
    deleting anything."""
    app = tmp_path / "app"
    (app / left / "automate").mkdir(parents=True)
    done, app = build(tmp_path, "tests success: 574, failed: 0, skipped: 0")
    assert done.returncode == 1
    assert f"{left} exists before the tests, stopping" in done.stderr
    assert "tests success" not in done.stdout and (app / left / "automate").exists()


@pytest.mark.parametrize("output, code", [
    ("tests success: 570, failed: 4, skipped: 0", 1),
    ("tests success: 570, failed: 4, skipped: 0", 0),
    ("tests success: 0, failed: 0, skipped: 0", 0),
    ("no summary", 0),
    ("tests success: 570, failed: 0, skipped: 4", 0),
    ("tests success: 570, failed: 0", 0),
], ids=["failure returned by GreyCat", "failure written but code 0", "zero tests", "missing summary", "skipped tests",
        "summary without skipped"])
def test_a_build_whose_tests_did_not_all_run_and_pass_fails(tmp_path, output, code):
    done, _ = build(tmp_path, output, code)
    assert done.returncode != 0
    if code == 0:
        assert "build stopped" in done.stderr


def test_the_generated_tests_are_generated_before_greycat_runs_them(tmp_path):
    """The build hook of the program (here scripts/generate_tests.sh) runs before `bin/greycat test`."""
    done, app = build(tmp_path, "tests success: 574, failed: 0, skipped: 0", generate="echo tests generated")
    assert done.returncode == 0, done.stderr
    assert done.stdout.index("installation") < done.stdout.index("tests generated") < done.stdout.index("tests success")


def test_a_build_stops_when_its_tests_cannot_be_generated(tmp_path):
    done, app = build(tmp_path, "tests success: 574, failed: 0, skipped: 0", generate="exit 3")
    assert done.returncode == 3
    assert "tests success" not in done.stdout and not (app / "gcdata").exists()


# --- the build hook (PROJECT_BUILD_HOOK) -------------------------------------------------------------------------------

def test_without_a_hook_a_script_of_the_same_name_is_not_run(tmp_path):
    """By default there is no hook: the build never runs a scripts/generate_tests.sh it happens to find; only the
    project names its own."""
    app = tmp_path / "app"
    (app / "scripts").mkdir(parents=True)
    (app / "scripts" / "generate_tests.sh").write_text("#!/usr/bin/env bash\necho tests generated\n")
    (app / "scripts" / "generate_tests.sh").chmod(0o755)
    done, _ = build(tmp_path, "tests success: 3, failed: 0, skipped: 0", project="PROJECT_BACKUPS=0\n")
    assert done.returncode == 0, done.stderr
    assert "tests generated" not in done.stdout and "tests success: 3" in done.stdout


def test_the_hook_named_by_the_project_runs_before_the_tests(tmp_path):
    app = tmp_path / "app"
    (app / "tools").mkdir(parents=True)
    (app / "tools" / "prepare.sh").write_text("#!/usr/bin/env bash\necho prepared\n")
    (app / "tools" / "prepare.sh").chmod(0o755)
    done, _ = build(tmp_path, "tests success: 3, failed: 0, skipped: 0", project='PROJECT_BUILD_HOOK="tools/prepare.sh"\n')
    assert done.returncode == 0, done.stderr
    assert done.stdout.index("installation") < done.stdout.index("prepared") < done.stdout.index("tests success")


@pytest.mark.parametrize("hook, said", [
    ("../outside.sh", "is not a path inside the server folder"),
    ("/bin/echo", "is not a path inside the server folder"),
    ("tools/../../outside.sh", "is not a path inside the server folder"),
    ("--version", "is not a path inside the server folder"),
    ("scripts/missing.sh", "is not an executable script"),
    ("tools/readable.sh", "is not an executable script"),
], ids=["parent folder", "absolute path", "climbing out", "option", "missing", "not executable"])
def test_a_wrong_hook_stops_the_build_before_the_installation(tmp_path, hook, said):
    app = tmp_path / "app"
    (app / "tools").mkdir(parents=True)
    (app / "tools" / "readable.sh").write_text("#!/usr/bin/env bash\necho read\n")
    done, app = build(tmp_path, "tests success: 3, failed: 0, skipped: 0", project=f'PROJECT_BUILD_HOOK="{hook}"\n')
    assert done.returncode == 1
    assert "PROJECT_BUILD_HOOK" in done.stderr and said in done.stderr, done.stderr
    assert "installation" not in done.stdout and "tests success" not in done.stdout


def test_a_project_declaration_in_the_environment_stops_the_build(tmp_path, monkeypatch):
    """A PROJECT_ variable in the environment is not a declaration (test_project_environment.py): a declaration
    comes only from scripts/project.sh. Set in the environment, it stops the build before the installation, naming the
    variable."""
    monkeypatch.setenv("PROJECT_BUILD_HOOK", "tools/other.sh")
    done, _ = build(tmp_path, "tests success: 3, failed: 0, skipped: 0")
    assert done.returncode == 1, done.stderr
    assert "PROJECT_BUILD_HOOK is in the environment: a PROJECT_ declaration comes only from scripts/project.sh" in done.stderr, done.stderr
    assert "installation" not in done.stdout, "the installation was started"
