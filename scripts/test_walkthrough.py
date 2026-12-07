"""Tests of the walkthrough runner (scripts/walkthrough.py), on small documents run in a small git repository.

Run from the root of the repository: uv run --with pytest --with pytest-timeout pytest scripts/test_walkthrough.py
"""
import os
import re
import subprocess
from pathlib import Path

import pytest

import walkthrough
from walkthrough import WalkthroughError

MACHINE = walkthrough.this_machine()


def document(tmp_path, *parts):
    path = tmp_path / "walkthrough.md"
    path.write_text("# A walkthrough\n\n" + "\n\n".join(parts) + "\n")
    return path


def block(text, marker="<!-- walkthrough -->"):
    return f"{marker}\n```bash\n{text}\n```"


@pytest.fixture
def root(tmp_path):
    """A small repository: one tracked file, one untracked file, one ignored file and one tracked link."""
    folder = tmp_path / "root"
    folder.mkdir()
    subprocess.run(["git", "init", "-q", str(folder)], check=True, timeout=30)
    (folder / "tracked.txt").write_text("tracked\n")
    (folder / "untracked.txt").write_text("untracked\n")
    (folder / "ignored.txt").write_text("ignored\n")
    (folder / ".gitignore").write_text("ignored.txt\n")
    os.symlink("tracked.txt", folder / "link.txt")
    subprocess.run(["git", "-C", str(folder), "add", "tracked.txt", ".gitignore", "link.txt"], check=True, timeout=30)
    return folder


def play(tmp_path, root, *parts):
    return walkthrough.play(document(tmp_path, *parts), root, tmp_path / "work")


def test_the_blocks_share_one_shell_and_run_in_a_fresh_copy(tmp_path, root):
    played = play(tmp_path, root,
                  block('mkdir sub\ncd sub\nanswer=42\nhello() { echo "hello $1"; }'),
                  block('hello there\necho "$answer"\nls ..\ncat ../link.txt\nbasename "$HOME"\nls -A "$HOME" | wc -l\n'
                        "# hello there\n# 42\n# link.txt\n# sub\n# tracked.txt\n# untracked.txt\n# tracked\n# home\n# ...0"))
    assert (played.blocks, played.skipped) == (2, 0)
    assert not (tmp_path / "work").exists()


def test_the_environment_holds_no_greycat_bridge_or_platform_setting(tmp_path, root, monkeypatch):
    for name in ("GC_PORT", "GREYCAT_URL", "BRIDGE_LISTEN_ADDRESS", "SPARQL_USER", "TRIPLESTORE_GRAPHS_MAX", "PORT", "CC_APP_ID"):
        monkeypatch.setenv(name, "1")
    play(tmp_path, root, block("env | cut -d = -f 1 | grep -E '^(GC|GREYCAT|BRIDGE|SPARQL|TRIPLESTORE|CC)_|^PORT$' || echo none\n# none"))


def test_a_failing_command_stops_the_walkthrough_and_is_named_with_its_line(tmp_path, root):
    with pytest.raises(WalkthroughError) as failed:
        play(tmp_path, root, block("echo before\nls no-such-file\necho after"), block("echo never"))
    message = str(failed.value)
    first = message.splitlines()[0]
    assert "walkthrough.md, line 6: `ls no-such-file` failed" in first, message
    output = message.split("\noutput:\n", 1)[1]
    assert "before" in output and "no-such-file" in output and "after" not in output and "never" not in message


def test_a_command_failing_inside_a_function_or_a_substitution_stops_the_walkthrough(tmp_path, root):
    with pytest.raises(WalkthroughError) as failed:
        play(tmp_path, root, block("pick() { echo nothing >&2; return 1; }\nvalue=\"$(pick)\"\necho \"got $value\""))
    assert "`value=\"$(pick)\"`" in str(failed.value).splitlines()[0]
    assert "got" not in str(failed.value).split("\noutput:\n", 1)[1]


def test_a_command_failing_inside_a_substitution_that_goes_on_still_fails(tmp_path, root):
    """bash does not apply errexit inside $(...): the shell goes on, but the ERR trap has seen the failure."""
    with pytest.raises(WalkthroughError) as failed:
        play(tmp_path, root, block('value="$(false; echo hi)"\necho "got $value"'))
    assert "`false` failed inside a substitution" in str(failed.value).splitlines()[0]


def test_a_root_that_is_not_a_git_repository_is_reported(tmp_path):
    (tmp_path / "plain").mkdir()
    with pytest.raises(WalkthroughError, match="git cannot list the files"):
        play(tmp_path, tmp_path / "plain", block("true"))


def test_a_failure_inside_a_pipeline_stops_the_walkthrough(tmp_path, root):
    with pytest.raises(WalkthroughError, match="failed"):
        play(tmp_path, root, block("false | cat\necho after"))


def test_an_output_other_than_the_one_shown_fails(tmp_path, root):
    with pytest.raises(WalkthroughError) as failed:
        play(tmp_path, root, block("echo 'status 503'\n# status 201"))
    message = str(failed.value)
    assert "the output differs from the one the document shows" in message.splitlines()[0]
    assert "status 201" in message and "status 503" in message


@pytest.mark.parametrize("expected, actual, same", [
    (["n", "9"], ["n", "9"], True),
    (["n", "9"], ["n", "9", "10"], False),
    (['{..."value":"Nantes"...}'], ['{"type":"literal","value":"Nantes","xml:lang":"en"}'], True),
    (['{..."value":"Nantes"...}'], ['{"type":"literal","value":"Orleans"}'], False),
    (["...finished"], ["2026-11-26 shutdown: finished"], True),
    (["a.b"], ["axb"], False),
    (["Nantes...Orléans"], ["Nantes", "Paris", "Orléans"], False),
])
def test_the_expected_output_is_read_line_by_line_with_dots_for_any_text(expected, actual, same):
    assert walkthrough.matches(expected, actual) is same


def test_a_block_over_its_timeout_fails_and_its_processes_are_stopped(tmp_path, root):
    pid_file = tmp_path / "pid"
    with pytest.raises(WalkthroughError, match="did not finish within 1 s"):
        play(tmp_path, root, block(f"sleep 600 &\necho $! > {pid_file}\nwait", marker="<!-- walkthrough timeout=1 -->"))
    pid = int(pid_file.read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_a_process_left_running_after_the_last_block_fails_and_is_stopped(tmp_path, root, monkeypatch):
    monkeypatch.setattr(walkthrough, "SETTLE_SECONDS", 1)
    pid_file = tmp_path / "pid"
    with pytest.raises(WalkthroughError, match="processes still running after the last block") as failed:
        play(tmp_path, root, block(f"sleep 600 > /dev/null 2>&1 &\necho $! > {pid_file}"))
    assert "sleep 600" in str(failed.value)
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)
    assert not (tmp_path / "work").exists()


def test_a_copy_that_cannot_be_removed_is_a_failure(tmp_path, root):
    locked = tmp_path / "work" / "repository" / "locked"
    try:
        with pytest.raises(WalkthroughError, match="could not be removed"):
            play(tmp_path, root, block("mkdir locked\ntouch locked/file\nchmod 500 locked"))
    finally:
        if locked.exists():
            locked.chmod(0o700)


def test_a_failed_clean_up_is_added_to_the_failure_of_a_block(tmp_path, root):
    locked = tmp_path / "work" / "repository" / "locked"
    try:
        with pytest.raises(WalkthroughError) as failed:
            play(tmp_path, root, block("mkdir locked\ntouch locked/file\nchmod 500 locked\nfalse"))
        assert "`false` failed" in str(failed.value)
        assert any("could not be removed" in note for note in failed.value.__notes__)
    finally:
        if locked.exists():
            locked.chmod(0o700)


def test_the_blocks_of_another_machine_are_skipped(tmp_path, root):
    other = "Plan9 mips" if MACHINE != "Plan9 mips" else "Linux x86_64"
    played = play(tmp_path, root,
                  block("echo here\n# here", marker=f'<!-- walkthrough machine="{MACHINE}" -->'),
                  block("false", marker=f'<!-- walkthrough machine="{other}" -->'))
    assert (played.blocks, played.skipped) == (1, 1)


def test_a_machine_that_no_block_names_is_refused_before_anything_runs(tmp_path, root):
    with pytest.raises(WalkthroughError, match="written for Plan9 mips; this machine is"):
        play(tmp_path, root, block(f"touch {tmp_path / 'ran'}", marker='<!-- walkthrough machine="Plan9 mips" -->'))
    assert not (tmp_path / "ran").exists()


@pytest.mark.parametrize("text, said", [
    ("No block at all.", "no walkthrough block"),
    ("<!-- walkthrough -->\n\n```bash\ntrue\n```", "followed, on the next line, by a ```bash block"),
    ("<!-- walkthrough -->\n```sh\ntrue\n```", "followed, on the next line, by a ```bash block"),
    ("<!-- walkthrough timeout=0 -->\n```bash\ntrue\n```", "timeout must be a whole number of seconds"),
    ("<!-- walkthrough timeout=3601 -->\n```bash\ntrue\n```", "timeout must be a whole number of seconds"),
    ("<!-- walkthrough machine=Linux -->\n```bash\ntrue\n```", "machine must be"),
    ("<!-- walkthrough colour=red -->\n```bash\ntrue\n```", "unknown attribute 'colour'"),
    ("<!-- walkthrough: run -->\n```bash\ntrue\n```", "malformed walkthrough marker"),
    ("<!-- walkthrough -->\n```bash\n# only a comment\n```", "has no command"),
    ("<!-- walkthrough -->\n```bash\ntrue\n", "never closed"),
    ("<!-- walkthrough -->\n```bash\ntrue\n```\n\n```bash\nforgotten\n```\n\n<!-- walkthrough -->\n```bash\ntrue\n```",
     "a bash code block of the walkthrough has no walkthrough marker"),
    ("<!-- walkthrough -->\n```bash\necho 9\n#9\n```", "is neither a command nor an expected output line"),
])
def test_a_document_that_cannot_be_read_is_refused(text, said):
    with pytest.raises(WalkthroughError, match=re.escape(said)):
        walkthrough.read_blocks(text)


SECTIONED = ("# Title\n\n## 1. Before\n\n```bash\nnot run, outside the walkthrough\n```\n\n"
             "## 2. Walkthrough\n\n### Build\n\n{start}<!-- walkthrough -->\n```bash\necho one\n```\n\n"
             "```mermaid\nflowchart LR\n```\n\n{middle}<!-- walkthrough -->\n```bash\necho two\n```\n\n{end}"
             "## 3. After\n\n```bash\nnot run either\n```\n")


def sectioned(start="", middle="", end=""):
    return SECTIONED.format(start=start, middle=middle, end=end)


def test_only_the_walkthrough_section_is_read():
    blocks = walkthrough.read_blocks(sectioned(), "doc.md", "## 2. ")
    assert [block.text for block in blocks] == ["echo one\n", "echo two\n"]


@pytest.mark.parametrize("variant, said", [
    (dict(start="```bash\nforgotten\n```\n\n"), "a bash code block of the walkthrough has no walkthrough marker"),
    (dict(end="```bash\nforgotten\n```\n\n"), "a bash code block of the walkthrough has no walkthrough marker"),
    (dict(middle="```sh\nforgotten\n```\n\n"), "a sh code block of the walkthrough"),
    (dict(middle="```console\n$ forgotten\n```\n\n"), "a console code block of the walkthrough"),
    (dict(middle="```\nforgotten\n```\n\n"), "a plain code block of the walkthrough"),
], ids=["before the first marker", "after the last marker", "sh", "console", "without a language"])
def test_an_unmarked_block_anywhere_in_the_walkthrough_section_is_refused(variant, said):
    with pytest.raises(WalkthroughError, match=re.escape(said)):
        walkthrough.read_blocks(sectioned(**variant), "doc.md", "## 2. ")


def test_a_removed_marker_is_refused():
    text = sectioned().replace("<!-- walkthrough -->\n```bash\necho two", "```bash\necho two")
    with pytest.raises(WalkthroughError, match="has no walkthrough marker"):
        walkthrough.read_blocks(text, "doc.md", "## 2. ")


def test_a_marker_outside_the_walkthrough_section_is_refused():
    text = sectioned().replace("## 3. After\n\n```bash", "## 3. After\n\n<!-- walkthrough -->\n```bash")
    with pytest.raises(WalkthroughError, match=re.escape("a walkthrough marker outside the walkthrough section (## 2. )")):
        walkthrough.read_blocks(text, "doc.md", "## 2. ")


def test_a_missing_walkthrough_section_is_refused():
    with pytest.raises(WalkthroughError, match="no walkthrough section"):
        walkthrough.read_blocks(sectioned(), "doc.md", "## 7. ")


def test_the_blocks_their_lines_timeouts_and_expected_output_are_read():
    text = ("Intro\n\n```mermaid\nflowchart LR\n```\n\n"
            "<!-- walkthrough -->\n```bash\necho a\n```\n\n"
            "```text\nnot a shell block\n```\n\n"
            '<!-- walkthrough machine="Linux x86_64" timeout=600 -->\n```bash\n# a comment\necho b   # inline\n# b\n#\n```\n')
    first, second = walkthrough.read_blocks(text)
    assert (first.line, first.text, first.timeout, first.machine, first.expected) == (8, "echo a\n", 120, "", [])
    assert (second.line, second.timeout, second.machine) == (17, 600, "Linux x86_64")
    assert second.text == "# a comment\necho b   # inline\n" and second.expected == ["b"]


def test_the_local_walkthrough_of_deployment_md_is_read():
    """The real document: every block of section 2 is run, the two installations each on its machine."""
    text = (Path(__file__).resolve().parent.parent / "extensions" / "sparql" / "docs" / "deployment.md").read_text()
    blocks = walkthrough.read_blocks(text, "deployment.md", "## 2. ")
    assert sorted(block.machine for block in blocks if block.machine) == ["Darwin arm64", "Linux x86_64"]
    assert any(block.expected == ["201"] for block in blocks)
