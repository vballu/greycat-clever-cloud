"""The launcher contract (deploy/launcher/README.md) against the scripts themselves.

A program that takes the launcher copies the files the contract names, then adds its own scripts/project.sh. If a
script of the launcher reads a file the contract does not name, every start of such a program stops on a missing
file, while the build passes. So:
- every file the contract names exists;
- every file of scripts/ that a script of the launcher reads with `source`, or runs, is in the contract or is the
  program's own scripts/project.sh;
- a folder assembled from the contract alone, with a project.sh, takes run.sh past reading its files.
"""
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from conftest import install_project

HERE = Path(__file__).resolve().parents[1]  # the launcher folder, deploy/launcher
CONTRACT = HERE / "README.md"
# the program's own file, which the contract leaves to each program
OWN_FILES = {"project.sh"}


def contract():
    """The file names of the paragraph that starts with "The launcher is the set of scripts"."""
    lines = [line for line in CONTRACT.read_text().splitlines() if line.startswith("The launcher is the set of scripts")]
    assert len(lines) == 1, lines
    names = re.findall(r"`([\w.]+\.(?:sh|txt))`", lines[0])
    assert names, lines[0]
    return names


def test_every_file_of_the_contract_exists():
    for name in contract():
        assert (HERE / name).is_file(), name


def test_the_launcher_reads_only_the_files_of_the_contract():
    named = set(contract())
    read = set()
    for name in named:
        if not name.endswith(".sh"):
            continue
        for line in (HERE / name).read_text().splitlines():
            if line.lstrip().startswith("#"):
                continue
            # `source ./scripts/x.sh`, `./scripts/x.sh`, `source "$(dirname "$0")/x.sh"`, `source "$here/x.sh"`
            read.update(re.findall(r'(?:\./scripts/|\$\(dirname "\$0"\)/|\$here/)([\w]+\.sh)\b', line))
    assert read, "no file read: the pattern no longer follows the scripts"
    assert read - named - OWN_FILES == set()


def test_a_folder_assembled_from_the_contract_gets_past_the_reading_of_its_files(tmp_path):
    """run.sh reads every file it needs, then stops at the launch of GreyCat, which the folder does not hold."""
    server = tmp_path / "server"
    (server / "scripts").mkdir(parents=True)
    for name in contract():
        shutil.copy2(HERE / name, server / "scripts" / name)
    install_project(server / "scripts" / "project.sh")
    done = subprocess.run(["bash", str(server / "scripts" / "run.sh")], env={"PATH": "/usr/bin:/bin"},
                          capture_output=True, text=True, timeout=30)
    assert done.returncode != 0
    assert not re.search(r"scripts/\S*: No such file", done.stderr), done.stderr
    assert "bin/greycat: No such file or directory" in done.stderr, done.stderr


@pytest.mark.parametrize("name", ["install_greycat.sh", "run.sh"])
def test_every_download_of_the_launcher_is_bounded(name):
    """A stalled download stops the build or the start instead of holding it indefinitely. The restore archive can weigh
    tens of GB: it is bounded by a minimal speed instead of a total time."""
    calls = [line for line in (HERE / name).read_text().splitlines()
             if re.search(r"(?<![\w./-])curl -q -f", line) and "127.0.0.1" not in line and not line.lstrip().startswith("#")]
    assert calls, name
    for line in calls:
        assert "--connect-timeout " in line, line
        assert "--max-time " in line or ("--speed-limit " in line and "--speed-time " in line), line
