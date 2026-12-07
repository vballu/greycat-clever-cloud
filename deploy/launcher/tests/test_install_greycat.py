"""Tests of the GreyCat installation script (scripts/install_greycat.sh), with a fake curl and a fake GreyCat.

By default, the script installs the versions pinned in project.gcl and leaves project.gcl as it is: a deployment
never runs on a version that was not tried.
"""
import hashlib
import shutil
import subprocess
import zipfile
from pathlib import Path

import re

import pytest

from conftest import install_project

HERE = Path(__file__).resolve().parents[1]  # the launcher folder, deploy/launcher
SCRIPT = HERE / "install_greycat.sh"
PROJECT = '@library("std", "8.4.665-stable");\n@library("explorer", "8.4.133-stable");\n@include("src");\n'
# fake curl: records the requested address; "latest" answers a version, a zip is copied from the zips folder
FAKE_CURL = """#!/usr/bin/env bash
out=""
while [ $# -gt 0 ]; do
  case "$1" in
    -o) out="$2"; shift 2 ;;
    -*) shift ;;
    *) url="$1"; shift ;;
  esac
done
echo "$url" >> "$FAKE_LOG"
case "$url" in
  */core/stable/latest) echo "8.5/8.5.700-stable" ;;
  */explorer/stable/latest) echo "8.5/8.5.140-stable" ;;
  */noarch/*.zip) cp "$FAKE_ZIPS_DIR/explorer.zip" "$out" ;;
  *.zip) cp "$FAKE_ZIPS_DIR/core.zip" "$out" ;;
  *) exit 22 ;;
esac
"""
# fake GreyCat, shipped in the zip: it answers --version and build
FAKE_GREYCAT = "#!/usr/bin/env bash\necho \"fake greycat $1\"\n"


@pytest.fixture
def app(tmp_path):
    """A server folder with its project.gcl, and a PATH in which curl is the fake one."""
    (tmp_path / "app" / "lib").mkdir(parents=True)
    (tmp_path / "app" / "project.gcl").write_text(PROJECT)
    zips = tmp_path / "zips"
    zips.mkdir()
    with zipfile.ZipFile(zips / "core.zip", "w") as core:
        info = zipfile.ZipInfo("bin/greycat")
        info.external_attr = 0o755 << 16
        core.writestr(info, FAKE_GREYCAT)
        core.writestr("lib/std/core.gcl", "")
    with zipfile.ZipFile(zips / "explorer.zip", "w") as explorer:
        explorer.writestr("lib/explorer/index.html", "")
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "curl").write_text(FAKE_CURL)
    (tools / "curl").chmod(0o755)
    # the script and its checksums, in the test server's scripts folder: those of the fake zips for the versions in
    # PROJECT on x64-linux
    (tmp_path / "app" / "scripts").mkdir()
    shutil.copy(SCRIPT, tmp_path / "app" / "scripts" / "install_greycat.sh")
    shutil.copy(HERE / "switch.sh", tmp_path / "app" / "scripts" / "switch.sh")
    install_project(tmp_path / "app" / "scripts" / "project.sh")
    (tmp_path / "app" / "scripts" / "greycat_checksums.txt").write_text(
        f"# test checksums\n{digest(zips / 'core.zip')} core/stable/8.4/x64-linux/8.4.665-stable.zip\n"
        f"{digest(zips / 'explorer.zip')} explorer/stable/8.4/noarch/8.4.133-stable.zip\n")
    (tmp_path / "temporary").mkdir()
    return tmp_path


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def install(app, cwd=None, **settings):
    """The script started from a folder other than its own: it works in its own folder, never in the current one."""
    requested = app / "addresses.txt"
    elsewhere = app / "elsewhere"
    elsewhere.mkdir(exist_ok=True)
    env = {"PATH": f"{app / 'tools'}:/usr/bin:/bin", "FAKE_LOG": str(requested), "FAKE_ZIPS_DIR": str(app / "zips"),
           "TMPDIR": str(app / "temporary"), **settings}
    done = subprocess.run(["bash", str(app / "app" / "scripts" / "install_greycat.sh")], cwd=cwd or elsewhere, env=env,
                          capture_output=True, text=True, timeout=60)
    asked = requested.read_text().split() if requested.exists() else []
    return done, asked


BASE = "https://get.greycat.io/files"


def test_by_default_the_versions_of_project_gcl_are_installed_and_project_gcl_is_left_as_it_is(app):
    done, asked = install(app)
    assert done.returncode == 0, done.stderr
    assert asked == [f"{BASE}/core/stable/8.4/x64-linux/8.4.665-stable.zip", f"{BASE}/explorer/stable/8.4/noarch/8.4.133-stable.zip"]
    assert (app / "app" / "project.gcl").read_text() == PROJECT
    assert not (app / "app" / "project.gcl.bak").exists()
    assert (app / "app" / "lib" / "installed").read_text() == "std=8.4.665-stable\nexplorer=8.4.133-stable\n"
    assert "GreyCat 8.4.665-stable, Explorer 8.4.133-stable" in done.stdout
    assert "fake greycat build" in done.stdout


def test_latest_asks_the_last_stable_versions_and_writes_them_in_project_gcl(app):
    done, asked = install(app, GREYCAT_VERSION="latest", GREYCAT_EXPLORER_VERSION="latest", GREYCAT_ARCH="arm64-apple", GREYCAT_TEST_ALLOW_UNLISTED_CHECKSUM="1")
    assert done.returncode == 0, done.stderr
    assert asked == [f"{BASE}/core/stable/latest", f"{BASE}/explorer/stable/latest",
                     f"{BASE}/core/stable/8.5/arm64-apple/8.5.700-stable.zip", f"{BASE}/explorer/stable/8.5/noarch/8.5.140-stable.zip"]
    assert (app / "app" / "project.gcl").read_text() == PROJECT.replace("8.4.665-stable", "8.5.700-stable").replace("8.4.133-stable", "8.5.140-stable")


def test_a_given_version_is_installed_and_only_its_line_of_project_gcl_changes(app):
    done, asked = install(app, GREYCAT_VERSION="8.4.700-stable", GREYCAT_TEST_ALLOW_UNLISTED_CHECKSUM="1")
    assert done.returncode == 0, done.stderr
    assert asked == [f"{BASE}/core/stable/8.4/x64-linux/8.4.700-stable.zip", f"{BASE}/explorer/stable/8.4/noarch/8.4.133-stable.zip"]
    assert (app / "app" / "project.gcl").read_text() == PROJECT.replace("8.4.665-stable", "8.4.700-stable")
    done, asked = install(app, GREYCAT_EXPLORER_VERSION="8.3.12-stable", GREYCAT_TEST_ALLOW_UNLISTED_CHECKSUM="1")
    assert done.returncode == 0, done.stderr
    assert asked[-1] == f"{BASE}/explorer/stable/8.3/noarch/8.3.12-stable.zip"
    assert '@library("explorer", "8.3.12-stable")' in (app / "app" / "project.gcl").read_text()


@pytest.mark.parametrize("name", ["GREYCAT_VERSION", "GREYCAT_EXPLORER_VERSION"])
@pytest.mark.parametrize("wrong", ["8.4.665", "8.4-stable", "v8.4.665-stable", "8.4.665-dev", "LATEST", "8.4.665-stable/../x", " 8.4.665-stable"])
def test_a_version_of_another_form_stops_before_any_download(app, name, wrong):
    done, asked = install(app, **{name: wrong})
    assert done.returncode != 0
    assert done.stderr.startswith(f"{name}: "), done.stderr
    assert asked == []
    assert (app / "app" / "project.gcl").read_text() == PROJECT
    assert not (app / "app" / "bin").exists()


def test_a_project_gcl_without_a_readable_version_stops_the_installation(app):
    (app / "app" / "project.gcl").write_text('@library("std", "8.4.665-stable");\n@include("src");\n')
    done, asked = install(app)
    assert done.returncode != 0
    assert "explorer" in done.stderr and "GREYCAT_EXPLORER_VERSION" in done.stderr
    assert asked == []


def test_an_odd_answer_to_latest_stops_the_installation(app):
    curl = app / "tools" / "curl"
    curl.write_text(curl.read_text().replace('echo "8.5/8.5.700-stable"', 'echo "<html>maintenance</html>"'))
    done, asked = install(app, GREYCAT_VERSION="latest")
    assert done.returncode != 0
    assert done.stderr.startswith("GREYCAT_VERSION=latest: unexpected answer"), done.stderr
    assert asked == [f"{BASE}/core/stable/latest"]


def test_unzip_is_there_for_the_script():
    assert shutil.which("unzip"), "unzip is missing: the script needs it"


# --- started outside its own folder -----------------------------------------------------------------------------------

def test_launched_from_another_folder_it_installs_in_its_own(app):
    """Started outside its own folder with both versions given, the script reads project.gcl, and never deletes `bin`
    in the current folder."""
    elsewhere = app / "elsewhere"
    (elsewhere / "bin").mkdir(parents=True)
    (elsewhere / "bin" / "my-tool").write_text("to keep")
    done, _ = install(app, GREYCAT_VERSION="8.4.665-stable", GREYCAT_EXPLORER_VERSION="8.4.133-stable")
    assert done.returncode == 0, done.stderr
    assert (elsewhere / "bin" / "my-tool").read_text() == "to keep"
    assert (app / "app" / "bin" / "greycat").exists() and (app / "app" / "lib" / "explorer" / "index.html").exists()
    assert "checksum verified" in done.stdout
    assert list((app / "temporary").iterdir()) == []


def test_an_archive_whose_checksum_differs_is_refused_and_nothing_is_replaced(app):
    (app / "app" / "bin").mkdir()
    (app / "app" / "bin" / "greycat").write_text("old")
    with zipfile.ZipFile(app / "zips" / "core.zip", "a") as core:
        core.writestr("lib/std/extra.gcl", "fn pirate() {}")
    done, _ = install(app)
    assert done.returncode == 1
    assert "core/stable/8.4/x64-linux/8.4.665-stable.zip: checksum" in done.stderr and "Archive refused" in done.stderr
    assert (app / "app" / "bin" / "greycat").read_text() == "old"
    assert not (app / "app" / "lib" / "installed").exists()
    assert list((app / "temporary").iterdir()) == []


def test_a_version_without_a_known_checksum_needs_an_explicit_acceptance(app):
    done, asked = install(app, GREYCAT_VERSION="8.4.700-stable")
    assert done.returncode == 1 and "no known checksum" in done.stderr and "GREYCAT_TEST_ALLOW_UNLISTED_CHECKSUM=1" in done.stderr
    assert not (app / "app" / "bin").exists()
    assert (app / "app" / "project.gcl").read_text() == PROJECT
    done, _ = install(app, GREYCAT_VERSION="8.4.700-stable", GREYCAT_TEST_ALLOW_UNLISTED_CHECKSUM="1")
    assert done.returncode == 0, done.stderr
    assert "accepted without a check (GREYCAT_TEST_ALLOW_UNLISTED_CHECKSUM=1)" in done.stderr
    # a misspelt switch stops everything
    before = len(install(app, GREYCAT_TEST_ALLOW_UNLISTED_CHECKSUM="1")[1])
    done, asked = install(app, GREYCAT_TEST_ALLOW_UNLISTED_CHECKSUM="yes")
    assert done.returncode == 2 and len(asked) == before


@pytest.mark.parametrize("platform", [{"INSTANCE_ID": "test-instance"}, {"KUBERNETES_SERVICE_HOST": "10.0.0.1"}])
def test_the_unlisted_checksum_test_setting_is_refused_on_the_platform(app, platform):
    """GREYCAT_TEST_ALLOW_UNLISTED_CHECKSUM=1 is a test setting: on the platform, it would let an archive without a
    known checksum into production. It stops the build there, named, before any download; 0 passes."""
    done, asked = install(app, GREYCAT_VERSION="8.4.700-stable", GREYCAT_TEST_ALLOW_UNLISTED_CHECKSUM="1", **platform)
    assert done.returncode == 1
    assert done.stderr.startswith("GREYCAT_TEST_ALLOW_UNLISTED_CHECKSUM: test setting, refused on the platform "
                                  "(INSTANCE_ID or KUBERNETES_SERVICE_HOST is set)"), done.stderr
    assert asked == [] and not (app / "app" / "bin").exists()
    done, _ = install(app, GREYCAT_TEST_ALLOW_UNLISTED_CHECKSUM="0", **platform)
    assert done.returncode == 0, done.stderr


def test_latest_that_answers_the_pinned_version_is_checked(app):
    curl = app / "tools" / "curl"
    curl.write_text(curl.read_text().replace('echo "8.5/8.5.700-stable"', 'echo "8.4/8.4.665-stable"'))
    done, _ = install(app, GREYCAT_VERSION="latest")
    assert done.returncode == 0, done.stderr
    assert done.stdout.count("checksum verified") == 2


def test_an_incomplete_archive_replaces_nothing(app):
    (app / "app" / "bin").mkdir()
    (app / "app" / "bin" / "greycat").write_text("old")
    with zipfile.ZipFile(app / "zips" / "explorer.zip", "w") as explorer:
        explorer.writestr("other/thing.txt", "")
    checksums = app / "app" / "scripts" / "greycat_checksums.txt"
    checksums.write_text(checksums.read_text().splitlines()[0] + "\n" + checksums.read_text().splitlines()[1] + "\n"
                         + f"{digest(app / 'zips' / 'explorer.zip')} explorer/stable/8.4/noarch/8.4.133-stable.zip\n")
    done, _ = install(app)
    assert done.returncode == 1 and "nothing is installed" in done.stderr
    assert (app / "app" / "bin" / "greycat").read_text() == "old"


def test_the_versions_of_every_program_of_the_repository_have_their_checksums_for_each_platform():
    """The versions pinned in the project.gcl of each program of this repository (examples/, extensions/) have their
    checksum for Linux (x64-linux), for macOS (arm64-apple), and for the Explorer when it is pinned: a default
    installation is always checked."""
    root = HERE.parents[1]
    programs = sorted(root.glob("examples/*/project.gcl")) + sorted(root.glob("extensions/*/*/project.gcl"))
    assert programs
    checksums = {line.split()[1]: line.split()[0] for line in (HERE / "greycat_checksums.txt").read_text().splitlines()
                 if line and not line.startswith("#")}
    for program in programs:
        text = program.read_text()
        std = re.search(r'@library\("std", "([^"]+)"\)', text).group(1)
        branch = std.rsplit(".", 1)[0]
        for arch in ("x64-linux", "arm64-apple"):
            assert re.fullmatch(r"[0-9a-f]{64}", checksums.get(f"core/stable/{branch}/{arch}/{std}.zip", "")), program
        explorer = re.search(r'@library\("explorer", "([^"]+)"\)', text)
        if explorer:
            version = explorer.group(1)
            assert re.fullmatch(r"[0-9a-f]{64}", checksums.get(f"explorer/stable/{version.rsplit('.', 1)[0]}/noarch/{version}.zip", "")), program


# --- the checksums file named by the project (PROJECT_CHECKSUMS_FILE) ----------------------------------------------------------

def declare(app, line):
    with open(app / "app" / "scripts" / "project.sh", "a") as text:
        text.write(f"\n{line}\n")


def test_the_project_can_name_its_own_checksums(app):
    """A program that pins other GreyCat versions brings its checksums, in a file it names: the launcher's file is
    then not read."""
    launcher = app / "app" / "scripts" / "greycat_checksums.txt"
    (app / "app" / "checksums").mkdir()
    launcher.rename(app / "app" / "checksums" / "program.txt")
    launcher.write_text("# no archive of this program\n" + "0" * 64 + " core/stable/8.4/x64-linux/8.4.665-stable.zip\n")
    declare(app, 'PROJECT_CHECKSUMS_FILE="checksums/program.txt"')
    done, _ = install(app)
    assert done.returncode == 0, done.stderr
    assert done.stdout.count("checksum verified") == 2


@pytest.mark.parametrize("path", ["../checksums.txt", "/etc/hosts", "scripts/../../x.txt", "--x"],
                         ids=["parent folder", "absolute path", "climbing out", "option"])
def test_checksums_outside_the_server_folder_stop_before_any_download(app, path):
    declare(app, f'PROJECT_CHECKSUMS_FILE="{path}"')
    done, asked = install(app, GREYCAT_TEST_ALLOW_UNLISTED_CHECKSUM="1")
    assert done.returncode == 1 and "PROJECT_CHECKSUMS_FILE" in done.stderr and "Nothing is installed" in done.stderr, done.stderr
    assert asked == [] and not (app / "app" / "bin").exists()


@pytest.mark.parametrize("content", [None, "", "# comments only\n", "not a checksum core/x.zip\n"],
                         ids=["missing", "empty", "comments", "unreadable"])
def test_checksums_without_any_checksum_never_let_an_archive_in_even_without_check(app, content):
    """The configurable path can never be used to install without a checksum: a missing or empty file, or one with no
    checksum at all, stops the installation before any download, GREYCAT_TEST_ALLOW_UNLISTED_CHECKSUM=1 included."""
    if content is not None:
        (app / "app" / "others.txt").write_text(content)
    declare(app, 'PROJECT_CHECKSUMS_FILE="others.txt"')
    done, asked = install(app, GREYCAT_TEST_ALLOW_UNLISTED_CHECKSUM="1")
    assert done.returncode == 1 and "others.txt" in done.stderr, done.stderr
    assert asked == [] and not (app / "app" / "bin").exists()


def test_a_project_declaration_in_the_environment_stops_the_installation(app):
    """The project.sh of the test program does not set PROJECT_CHECKSUMS_FILE: without this rule, install_greycat.sh
    would read the one from the environment. A PROJECT_ declaration comes only from scripts/project.sh: set in the
    environment, it stops the installation before any download, naming the variable."""
    (app / "app" / "others.txt").write_text((app / "app" / "scripts" / "greycat_checksums.txt").read_text())
    done, asked = install(app, PROJECT_CHECKSUMS_FILE="others.txt")
    assert done.returncode == 1, done.stderr
    assert "PROJECT_CHECKSUMS_FILE is in the environment: a PROJECT_ declaration comes only from scripts/project.sh" in done.stderr, done.stderr
    assert asked == [] and not (app / "app" / "bin").exists()


def accepted(text, name):
    found = re.search(rf'^{name}="([^"]*)"', text, re.M | re.S)
    assert found, name
    return found.group(1).split()


@pytest.mark.parametrize("name", ["GREYCAT_VERSON", "GREYCAT_ALLOW_UNLISTED_CHECKSUM", "GREYCAT_USER"])
def test_an_unknown_greycat_setting_stops_the_installation(app, name):
    """A misspelt GREYCAT_VERSON would be ignored and the pinned version installed in its place. Any GREYCAT_ name that
    run.sh does not accept either stops the installation before any download, with its name, never its value."""
    done, asked = install(app, **{name: "8.5.700-stable"})
    assert done.returncode == 1 and f"{name}: GreyCat setting unknown to the launcher" in done.stderr, done.stderr
    assert "8.5.700" not in done.stderr
    assert asked == [] and not (app / "app" / "bin").exists()


def test_the_installation_accepts_the_greycat_settings_of_the_start_up():
    """The build runs in the environment of the start-up: both scripts accept the same GREYCAT_ settings."""
    run = accepted((HERE / "run.sh").read_text(), "GREYCAT_SETTINGS")
    assert accepted(SCRIPT.read_text(), "ACCEPTED") == run
    for name in ("GREYCAT_VERSION", "GREYCAT_EXPLORER_VERSION", "GREYCAT_ARCH", "GREYCAT_TEST_ALLOW_UNLISTED_CHECKSUM"):
        assert name in run, name


def test_an_accepted_greycat_setting_of_the_start_up_does_not_stop_the_installation(app):
    done, _ = install(app, GREYCAT_REQUEST_TTL="7200s", GREYCAT_WORKERS="4")
    assert done.returncode == 0, done.stderr
