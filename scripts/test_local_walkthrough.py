"""Plays the local walkthrough of extensions/sparql/docs/deployment.md (section 2) as written, in a fresh copy of the
repository: install GreyCat, build the bridge, start both, load the example, query it, stop everything.

A command that fails, or an output other than the one the document shows, fails the test, with the command and its
output in the message. How the blocks are marked: scripts/walkthrough.py. The `walkthrough` step of the full tier of
scripts/verify.sh runs this file; the continuous integration runs it on Linux x86_64.

WALKTHROUGH_DOCUMENT names another document to run, for the tests of verify.sh (scripts/test_verify.py).

Run from the root of the repository: uv run --with pytest --with pytest-timeout pytest scripts/test_local_walkthrough.py
"""
import os
import re
import shutil
from pathlib import Path

import pytest

import walkthrough

ROOT = Path(__file__).resolve().parent.parent
DEPLOYMENT = ROOT / "extensions" / "sparql" / "docs" / "deployment.md"
DOCUMENT = Path(os.environ.get("WALKTHROUGH_DOCUMENT") or DEPLOYMENT)
# the walkthrough section of deployment.md, down to the next section
SECTION = "## 2. "
VERSION_COMMAND = "extensions/sparql/server/bin/greycat --version\n"


def greycat_version():
    """The GreyCat version that project.gcl asks for, as the binary reports it: `8.4.666-stable`."""
    text = (ROOT / "extensions" / "sparql" / "server" / "project.gcl").read_text()
    found = re.search(r'^@library\("std", "([^"]+)"\);', text, re.M)
    assert found, "project.gcl names no std library"
    return found.group(1)


def test_the_walkthrough_shows_the_greycat_version_of_project_gcl():
    """deployment.md asks the installed binary for its version, and expects the one in project.gcl: the next test runs
    that block, so the binary itself proves the version. The text names it too."""
    text = DEPLOYMENT.read_text()
    shown = [block for block in walkthrough.read_blocks(text, "deployment.md", SECTION) if block.text == VERSION_COMMAND]
    assert len(shown) == 1, "deployment.md has no block that runs only " + VERSION_COMMAND
    assert shown[0].expected == [greycat_version()]
    section = re.search(r"^## 2\. .*?(?=^## 3\. )", text, re.M | re.S)
    assert section and f"GreyCat {greycat_version().split('-')[0]}" in section.group(0)


# A cold build of the bridge and a GreyCat installation: each block has its own timeout, written in the document; this
# bound only stops a walkthrough whose blocks together exceed them.
@pytest.mark.timeout(3600)
def test_the_local_walkthrough_runs_as_written(tmp_path):
    for tool in ("curl", "openssl", "unzip", "cargo", "cc"):
        assert shutil.which(tool), f"{tool} not found (PATH: {os.environ.get('PATH', '')}): the walkthrough needs it"
    assert shutil.which("sha256sum") or shutil.which("shasum"), "neither sha256sum nor shasum: the walkthrough needs one"
    played = walkthrough.play(DOCUMENT, ROOT, tmp_path / "walkthrough", section=SECTION)
    assert f"std={greycat_version()}" in played.installed.splitlines(), played.installed
