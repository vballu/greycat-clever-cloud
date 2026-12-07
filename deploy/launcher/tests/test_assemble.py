"""assemble.sh: the server folder made from a program folder and the launcher, as deploy/linux and deploy/cke make
it."""
import shutil
import subprocess

import pytest

from conftest import LAUNCHER
from test_launcher_contract import contract


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


@pytest.fixture
def program(tmp_path):
    folder = tmp_path / "examples" / "hello"
    write(folder / "project.gcl", "// hello\n")
    write(folder / "src" / "hello.gcl", "fn main() {}\n")
    return folder


def assemble(program, server, launcher=LAUNCHER):
    return subprocess.run(["bash", str(launcher / "assemble.sh"), str(program), str(server)], capture_output=True,
                          text=True, timeout=20)


def test_the_server_folder_holds_the_program_and_the_files_of_the_contract(program, tmp_path):
    write(program / ".git" / "HEAD", "ref: refs/heads/main\n")
    server = tmp_path / "work" / "server"
    run = assemble(program, server)
    assert run.returncode == 0, run.stderr
    assert (server / "project.gcl").read_text() == "// hello\n" and (server / "src" / "hello.gcl").is_file()
    assert not (server / ".git").exists()
    assert sorted(p.name for p in (server / "scripts").iterdir()) == sorted([*contract(), "project.sh"])
    for name in [*contract(), "project.sh"]:
        assert (server / "scripts" / name).read_bytes() == (LAUNCHER / name).read_bytes(), name
    assert (program / "project.gcl").is_file() and not (program / "scripts").exists()


def test_a_relative_path_is_read_from_the_folder_of_the_caller(program, tmp_path):
    run = subprocess.run(["bash", str(LAUNCHER / "assemble.sh"), "examples/hello", "server"], cwd=tmp_path,
                         capture_output=True, text=True, timeout=20)
    assert run.returncode == 0, run.stderr
    assert (tmp_path / "server" / "scripts" / "run.sh").is_file()


def test_a_previous_server_folder_is_replaced(program, tmp_path):
    write(tmp_path / "server" / "stale", "old")
    assert assemble(program, tmp_path / "server").returncode == 0
    assert not (tmp_path / "server" / "stale").exists()


def test_a_folder_without_project_gcl_is_refused(tmp_path):
    (tmp_path / "examples").mkdir()
    run = assemble(tmp_path / "examples", tmp_path / "server")
    assert run.returncode == 1 and "project.gcl is missing" in run.stderr
    assert not (tmp_path / "server").exists()


@pytest.mark.parametrize("server", ["", "build/server"], ids=["the program itself", "inside the program"])
def test_a_server_folder_in_the_program_is_refused(program, server):
    run = assemble(program, program / server if server else program)
    assert run.returncode == 1 and "lies in the program folder" in run.stderr, run.stderr
    assert (program / "project.gcl").is_file()


def test_a_program_inside_the_server_folder_is_refused(tmp_path):
    write(tmp_path / "server" / "hello" / "project.gcl", "// hello\n")
    run = assemble(tmp_path / "server" / "hello", tmp_path / "server")
    assert run.returncode == 1 and "lies in the server folder" in run.stderr, run.stderr
    assert (tmp_path / "server" / "hello" / "project.gcl").is_file()


@pytest.mark.parametrize("reserved, named", [
    ("scripts/x.sh", "scripts"), ("bin/greycat", "bin"), ("files/a", "files"), ("gcdata/x", "gcdata"),
    ("store/x", "store"), ("gcdata.launcher.12.34", "gcdata.launcher.12.34"),
    ("gcdata.protected.ab", "gcdata.protected.ab"), (".env", ".env"), ("lib/std/x.gcl", "lib/std"),
    ("lib/explorer/x", "lib/explorer"), ("lib/installed", "lib/installed"), ("webroot/ready", "webroot/ready"),
])
def test_a_program_that_holds_a_name_of_the_launcher_is_refused(program, tmp_path, reserved, named):
    write(program / reserved, "x")
    run = assemble(program, tmp_path / "server")
    assert run.returncode == 1 and f"the program holds {named}," in run.stderr, run.stderr
    assert not (tmp_path / "server").exists()


@pytest.mark.parametrize("case, named", [
    ("webroot is a link", "webroot, which"),
    ("webroot is a file", "webroot, which"),
    ("link in webroot", "the symbolic link webroot/token:"),
    ("link deeper in webroot", "the symbolic link webroot/deep/up:"),
])
def test_a_webroot_that_is_or_holds_a_link_is_refused(program, tmp_path, case, named):
    # GreyCat follows links under webroot/ and serves their target to anyone: the launcher refuses every start on them,
    # so the assembly stops first, instead of a deployment that never starts.
    if case == "webroot is a link":
        (program / "public").mkdir()
        (program / "webroot").symlink_to("public")
    elif case == "webroot is a file":
        write(program / "webroot", "x")
    elif case == "link in webroot":
        write(program / "webroot" / "about.txt", "public")
        (program / "webroot" / "token").symlink_to("../project.gcl")
    else:
        (program / "webroot" / "deep").mkdir(parents=True)
        (program / "webroot" / "deep" / "up").symlink_to("../..")
    run = assemble(program, tmp_path / "server")
    assert run.returncode == 1 and f"the program holds {named}" in run.stderr, run.stderr


def test_a_plain_webroot_and_a_library_of_the_program_are_kept(program, tmp_path):
    write(program / "webroot" / "about.txt", "public")
    write(program / "lib" / "mine" / "x.gcl", "x")
    run = assemble(program, tmp_path / "server")
    assert run.returncode == 0, run.stderr
    assert (tmp_path / "server" / "webroot" / "about.txt").is_file()
    assert (tmp_path / "server" / "lib" / "mine" / "x.gcl").is_file()


def launcher_copy(tmp_path):
    copy = tmp_path / "launcher"
    shutil.copytree(LAUNCHER, copy, ignore=shutil.ignore_patterns("tests", "__pycache__"))
    return copy


@pytest.mark.parametrize("script, line", [
    ("run.sh", "source ./scripts/added.sh\n"),
    ("run.sh", "added_setting scripts/added.tsv\n"),
    ("lock.sh", "source \"$(dirname \"$0\")/added.sh\"\n"),
    ("warmup.sh", "here=\"$(dirname \"$0\")\"\nsource \"$here/added.sh\"\n"),
])
def test_a_launcher_file_that_assemble_does_not_copy_stops_it(program, tmp_path, script, line):
    # A file added to the launcher and missing from LAUNCHER_FILES: the assembly stops with its name, instead of
    # every start.
    added = line.split("/")[-1].split('"')[0].strip()
    launcher = launcher_copy(tmp_path)
    write(launcher / added, "# added\n")
    with open(launcher / script, "a") as text:
        text.write(line)
    run = assemble(program, tmp_path / "server", launcher)
    assert run.returncode == 1 and f"the launcher loads scripts/{added}, which assemble.sh does not copy" in run.stderr, run.stderr


def test_a_file_named_in_a_comment_of_the_launcher_is_ignored(program, tmp_path):
    launcher = launcher_copy(tmp_path)
    with open(launcher / "run.sh", "a") as text:
        text.write("# scripts/generate_tests.sh belongs to a program\n")
    run = assemble(program, tmp_path / "server", launcher)
    assert run.returncode == 0, run.stderr
