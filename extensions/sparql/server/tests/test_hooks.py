"""Tests of the files that the triple store gives the launcher: its build hook (hooks/generate_tests.sh), its warm-up
list (hooks/warmup.txt) and its declaration (hooks/project.sh)."""
import re
import shutil
import subprocess
from pathlib import Path

import pytest

SERVER = Path(__file__).resolve().parent.parent
HOOK = SERVER / "hooks" / "generate_tests.sh"


def test_the_triplestore_declares_its_table_as_its_build_hook():
    """Without the hook, the table tests would not run, and the build would pass without them."""
    text = (SERVER / "hooks" / "project.sh").read_text()
    assert '\nPROJECT_BUILD_HOOK="hooks/generate_tests.sh"\n' in text
    assert '\nPROJECT_WARM_UP_FILE="hooks/warmup.txt"\n' in text


def test_the_warm_up_list_holds_queries_only():
    lines = [line for line in (SERVER / "hooks" / "warmup.txt").read_text().splitlines()
             if line and not line.startswith("#")]
    assert len(lines) >= 5 and all(line.startswith(("SELECT", "ASK")) for line in lines)


def generate(tmp_path, tools, server="extensions/sparql/server"):
    """Runs a copy of the hook in a fake repository, its server folder at `server`, with a PATH reduced to `tools`
    (names of fake programs that record their arguments), a fake number_table.py and a fake word_table.tsv."""
    root = tmp_path / "repository"
    (root / "extensions" / "sparql" / "tools").mkdir(parents=True)
    (root / "extensions" / "sparql" / "tools" / "number_table.py").write_text("table")
    (root / "extensions" / "sparql" / "tools" / "word_table.tsv").write_text("A\ta\n")
    folder = root / server
    (folder / "hooks").mkdir(parents=True)
    (folder / "src" / "sparql").mkdir(parents=True)
    shutil.copy(HOOK, folder / "hooks" / HOOK.name)
    bin_dir = tmp_path / "workstation-tools"
    bin_dir.mkdir()
    for name in ("dirname", "bash", "mv", "mkdir", "cp"):
        (bin_dir / name).symlink_to(shutil.which(name))
    for name in tools:
        (bin_dir / name).write_text(f"#!/bin/bash\necho \"{name} $*\"\n")
        (bin_dir / name).chmod(0o755)
    done = subprocess.run(["bash", f"{server}/hooks/{HOOK.name}"], cwd=root, env={"PATH": str(bin_dir)},
                          capture_output=True, text=True, timeout=20)
    return done, root, folder


@pytest.mark.parametrize("tools, expected", [
    (["uv", "python3"], "uv run --no-project python {script} --print"),
    (["python3"], "python3 {script} --print"),
], ids=["uv first", "python3 without uv"])
def test_the_table_is_written_by_uv_or_else_python3(tmp_path, tools, expected):
    done, root, folder = generate(tmp_path, tools)
    assert done.returncode == 0, done.stderr
    script = root / "extensions" / "sparql" / "tools" / "number_table.py"
    table = folder / "src" / "sparql" / "number_table_test.gcl"
    assert table.read_text() == expected.format(script=script) + "\n"
    assert not table.with_name(table.name + ".part").exists()


def test_the_table_is_written_into_an_assembled_server_folder(tmp_path):
    """deploy/linux assembles a copy of the server folder elsewhere in the checkout: the hook finds the tools above it,
    and writes the table into the copy, the folder that the build compiles."""
    done, root, folder = generate(tmp_path, ["python3"], server="deploy/linux/server")
    assert done.returncode == 0, done.stderr
    assert (folder / "src" / "sparql" / "number_table_test.gcl").is_file()
    assert (folder / "generated" / "word_table.tsv").read_text() == "A\ta\n"
    assert not (root / "extensions" / "sparql" / "server").exists()


def test_the_word_table_is_copied_from_the_tools_and_stops_without_them(tmp_path):
    """words_test.gcl reads the table in the server folder: the tools hold the one table, the hook copies it."""
    done, root, folder = generate(tmp_path, ["python3"])
    assert done.returncode == 0, done.stderr
    assert (folder / "generated" / "word_table.tsv").read_text() == "A\ta\n"
    assert not (folder / "generated" / "word_table.tsv.part").exists()
    (root / "extensions" / "sparql" / "tools" / "word_table.tsv").unlink()
    done = subprocess.run(["bash", f"extensions/sparql/server/hooks/{HOOK.name}"], cwd=root, capture_output=True,
                          text=True, timeout=20)
    assert done.returncode == 1 and "word_table.tsv is missing" in done.stderr


# A path that a GCL test reads or writes (`path: "…"`): one that climbs out of the folder (`..`) or starts at the root
# is absent from the server folder that a deployment assembles, where no tools/ sits beside it.
READ_PATH = re.compile(r'\bpath:\s*"([^"]*)"')


def outside_paths(text):
    return [p for p in READ_PATH.findall(text) if p.startswith("/") or ".." in p.split("/")]


def test_no_gcl_test_reads_a_path_outside_the_server_folder():
    assert outside_paths('var r = TextReader { path: "../tools/word_table.tsv" };\nTextReader { path: "/etc/x" }') == [
        "../tools/word_table.tsv", "/etc/x"]
    assert outside_paths('TextReader { path: "generated/word_table.tsv" }; TextWriter { path: "files/${name}" }') == []
    found = [f"{gcl.relative_to(SERVER)}: {p}" for gcl in sorted((SERVER / "src").rglob("*.gcl"))
             for p in outside_paths(gcl.read_text(encoding="utf-8"))]
    assert found == [], found


def test_without_uv_nor_python3_the_table_is_not_written_and_it_stops(tmp_path):
    done, _, folder = generate(tmp_path, [])
    assert done.returncode == 1 and "neither uv nor python3" in done.stderr
    assert not (folder / "src" / "sparql" / "number_table_test.gcl").exists()


def test_without_the_tools_it_stops(tmp_path):
    done, root, _ = generate(tmp_path, ["uv"])
    (root / "extensions" / "sparql" / "tools" / "number_table.py").unlink()
    done = subprocess.run(["bash", f"extensions/sparql/server/hooks/{HOOK.name}"], cwd=root, capture_output=True,
                          text=True, timeout=20)
    assert done.returncode == 1 and "number_table.py is missing" in done.stderr
