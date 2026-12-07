"""Checks the Markdown documentation of the repository.

Seven rules, on every `.md` file tracked by git, and an eighth on `extensions/sparql/docs/versions.md`:
- a relative link points to a file present in the repository;
- a link to a section (`file.md#section`, `#section`) names a heading of that file, with the anchor that both Forgejo
  and GitLab give it;
- every heading has the same anchor on both forges (no apostrophe, dot or slash inside a word), and a heading that
  another shares gives no anchor: no link may name it;
- a folded block renders its Markdown (an empty line after `</summary>` and before `</details>`);
- no em dash and no en dash;
- every test named in inline code exists in the code: a Python or GCL `test_…` function, a Rust test named
  `<src file>::tests::<name>` or `<tests file>::<name>`;
- no Mermaid block uses a word reserved by Mermaid (`graph`, `end`, `class` and the like) as a node identifier, nor
  a node or link label that starts with a number, a full stop and a space: Mermaid refuses the first, and reads the
  second as a Markdown list. Either way the diagram is replaced by an error;
- in `versions.md`, every version title is `Version <major>`, with the release date for a later version of the same
  major, then "second release" (up to "ninth release") for a later version whose dated title is already taken, and
  the first line of the section gives the tag.

One more check runs the shell function of the SPARQL guide against a local listener: the guide's way of passing a
password to `curl` must send any password intact.

Not seen by these checks: reference links (`[text][label]`), HTML links (`<a href>`), headings underlined with `===`
or `---`, and the parts of the Mermaid grammar the Mermaid check does not know.

Run from anywhere: uv run --with pytest pytest -q docs/test_links.py
"""

import base64
import http.server
import os
import re
import shutil
import subprocess
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

LINK = re.compile(r"!?\[[^\]]*\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
CODE_BLOCK = re.compile(r"^(```|~~~).*?^\1", re.S | re.M)
INLINE_CODE = re.compile(r"`[^`\n]*`")
# the em dash (U+2014) and the en dash (U+2013), built from their code points so that this file holds neither
EM_DASH, EN_DASH = chr(0x2014), chr(0x2013)
DASHES = re.compile(f"[{EM_DASH}{EN_DASH}]")


def markdown_files() -> list[Path]:
    output = subprocess.run(
        ["git", "ls-files", "-z", "*.md"], cwd=ROOT, capture_output=True, check=True
    ).stdout.decode()
    return sorted(ROOT / name for name in output.split("\0") if name)


def relative_links(text: str) -> list[str]:
    text = INLINE_CODE.sub("", CODE_BLOCK.sub("", text))
    targets = []
    for target in LINK.findall(text):
        if re.match(r"^[a-z][a-z0-9+.-]*:", target, re.I) or target.startswith("#"):
            continue
        targets.append(target.split("#", 1)[0])
    return [t for t in targets if t]


def broken_links(file: Path) -> list[str]:
    broken = []
    for target in relative_links(file.read_text(encoding="utf-8")):
        path = (file.parent / target).resolve()
        if not path.exists():
            broken.append(target)
    return broken


FENCE = re.compile(r"^\s*(```|~~~)")
HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")


def heading_text(raw: str) -> str:
    """The text of a heading as the forges read it: code spans keep their content, links their label, tags go."""
    text = re.sub(r"`([^`]*)`", r"\1", raw)
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"<[^>]+>", "", text)
    return text.replace("**", "").strip()


def forgejo_slug(text: str) -> str:
    """Forgejo: letters, digits, `_` and `-` kept in lower case, each run of anything else turned into one `-`."""
    out, dash = [], False
    for char in text:
        if char.isalnum() or char in "_-":
            if dash and out:
                out.append("-")
            dash = False
            out.append(char.lower())
        else:
            dash = True
    return "".join(out)


def gitlab_slug(text: str) -> str:
    """GitLab: lower case, anything but letters, digits, `_`, spaces and `-` removed, spaces turned into `-`, runs of
    `-` made one."""
    text = re.sub(r"[^\w\- ]", "", text.lower())
    return re.sub(r"-{2,}", "-", text.replace(" ", "-"))


def anchors(text: str, slug) -> set[str]:
    """The anchors a link may reach: the anchor of each heading that no other heading shares. A repeated heading (the
    same subsection under each version of a change log) gives none: its plain anchor leads to whichever comes first,
    which a section added above it changes, and its numbered one (`-1`) to its rank, which another heading may also
    give itself ("Limits 1"): that one is refused too. No link may name such a heading: link to the section above it.
    An explicit anchor (`<a id>`) is no way round: GitLab removes the `id` of an `<a>`."""
    counts, fenced = {}, False
    for line in text.splitlines():
        if FENCE.match(line):
            fenced = not fenced
            continue
        heading = None if fenced else HEADING.match(line)
        if heading:
            base = slug(heading_text(heading.group(2)))
            counts[base] = counts.get(base, 0) + 1
    repeated = {base for base, count in counts.items() if count > 1}
    return {base for base, count in counts.items()
            if count == 1 and not any(re.fullmatch(rf"{re.escape(r)}-\d+", base) for r in repeated)}


def heading_faults(text: str) -> list[str]:
    """Headings that a link cannot reach the same way on both forges: a heading whose anchor differs between Forgejo
    and GitLab (an apostrophe, a dot or a slash inside a word). A repeated heading is no fault: no link may reach it by
    its anchor (`anchors`)."""
    faults, fenced = [], False
    for line in text.splitlines():
        if FENCE.match(line):
            fenced = not fenced
            continue
        heading = None if fenced else HEADING.match(line)
        if not heading:
            continue
        title = heading_text(heading.group(2))
        forgejo, gitlab = forgejo_slug(title), gitlab_slug(title)
        if forgejo != gitlab:
            faults.append(f"{title}: {forgejo} on Forgejo, {gitlab} on GitLab")
    return faults


def section_links(text: str) -> list[tuple[str, str]]:
    text = INLINE_CODE.sub("", CODE_BLOCK.sub("", text))
    pairs = []
    for target in LINK.findall(text):
        if re.match(r"^[a-z][a-z0-9+.-]*:", target, re.I) or "#" not in target:
            continue
        path, anchor = target.split("#", 1)
        pairs.append((path, anchor))
    return pairs


def broken_anchors(file: Path) -> list[str]:
    broken = []
    for path, anchor in section_links(file.read_text(encoding="utf-8")):
        target = (file.parent / path).resolve() if path else file
        if target.suffix != ".md" or not target.is_file():
            continue
        text = target.read_text(encoding="utf-8")
        if anchor not in anchors(text, forgejo_slug) or anchor not in anchors(text, gitlab_slug):
            broken.append(f"{path}#{anchor}")
    return broken


def tracked(*patterns: str) -> list[Path]:
    output = subprocess.run(
        ["git", "ls-files", "-z", *patterns], cwd=ROOT, capture_output=True, check=True
    ).stdout.decode()
    return [ROOT / name for name in output.split("\0") if name]


# a test function cited on its own: `test_name`, or `test_name[parameter]`; a file name (`test_x.py`) or a pattern
# (`test_*.py`) is not a test function
CITED_TEST = re.compile(r"`(test_[A-Za-z0-9_]+)(?:\[[^`\]]*\])?`")
# a Rust test: `<src module>::tests::<name>` or `<tests file>::<name>`
CITED_RUST_TEST = re.compile(r"`([a-z0-9_]+)::(?:(tests)::)?([a-z0-9_]+)`")
DEFINED_TEST = re.compile(r"^\s*(?:async\s+)?(?:def|fn)\s+(test_[A-Za-z0-9_]+)\s*\(", re.M)
RUST_FUNCTION = re.compile(r"^\s*(?:pub\s+)?(?:async\s+)?fn\s+([a-z0-9_]+)\s*[(<]", re.M)
BRIDGE = "extensions/sparql/bridge"


def defined_tests() -> set[str]:
    names = set()
    for file in tracked("*.py", "*.gcl", "*.rs"):
        names.update(DEFINED_TEST.findall(file.read_text(encoding="utf-8")))
    return names


def rust_functions(file: Path) -> set[str]:
    return set(RUST_FUNCTION.findall(file.read_text(encoding="utf-8"))) if file.exists() else set()


def missing_tests(text: str, defined: set[str], bridge: Path) -> list[str]:
    missing = [name for name in CITED_TEST.findall(text) if name not in defined]
    for module, tests, name in CITED_RUST_TEST.findall(text):
        if name == "tests":
            continue
        if tests:
            file = bridge / "src" / f"{module}.rs"
            if file.exists() and name not in rust_functions(file):
                missing.append(f"{module}::tests::{name}")
        else:
            file = bridge / "tests" / f"{module}.rs"
            if file.exists() and name not in rust_functions(file):
                missing.append(f"{module}::{name}")
    return missing


# The Mermaid check catches a list of known mistakes and a few close to them, not the whole grammar
# of Mermaid: it is a list of patterns, not a parser. A rendering of the diagram remains the final check.
# a Mermaid block, fenced by backticks or tildes, indented or not (inside a list, for example)
MERMAID_BLOCK = re.compile(r"^[ \t]*(```|~~~)mermaid[ \t]*\n(.*?)^[ \t]*\1[ \t]*$", re.S | re.M)
# The words Mermaid 11 refuses as a node identifier. `default`, `direction`, `node`, `TD` and `LR` are accepted.
# At the start of a line, `class`, `style`, `click`, `classDef` and `linkStyle` open their own statements: only their
# use as a node (with a shape, or at either end of a link) is refused.
RESERVED = r"(?:graph|end|subgraph|class|style|click|flowchart|classDef|linkStyle|call|href|interpolate)"
# the links, the longest forms first
EDGE = r"(?:-\.->|-\.-|-->|---|==>|===|~~~|--x|--o)"
RESERVED_NODE = [
    # a reserved word followed at once by a node shape: `graph[(…)]`, `end[…]`
    re.compile(rf"(?<![\w-]){RESERVED}[\[\(\{{>]"),
    # a reserved word at the end of a link, after its optional label: `--> graph`, `-->|load| end`
    re.compile(rf"{EDGE}(?:\|[^|\n]*\|)?\s*{RESERVED}(?![\w-])"),
    # a reserved word at the start of a line, then a link: `graph --> report`. Anchored at the start of the line, so
    # that the text of a link that ends with a reserved word (`a -- call --> b`) is not taken for a node.
    re.compile(rf"^\s*{RESERVED}\s*{EDGE}", re.M),
    # a reserved word on either side of `&`: `a & graph --> b`, `a --> b & end`, `graph & u --> v`
    re.compile(rf"&\s*{RESERVED}(?![\w-])"),
    re.compile(rf"(?<![\w-]){RESERVED}\s*&"),
]
# A quoted label is text, not identifiers: it is removed before the reserved words are looked for. A label without
# quotes is not removed: `&` next to a reserved word inside it (`a[Start & end]`) is refused, which errs on the side
# of caution; quote such a label.
QUOTED = re.compile(r'"[^"\n]*"')
# A label that starts with "1. ", which Mermaid renders as a Markdown list: a node label (`["1. Prepare"]`,
# `(2. Sort)`) or a link label (`-->|"1. first"|`). The check errs on the side of caution: after a `<br>`, whose `>`
# it takes for an opening, a numbered line is refused too (`["Total<br>2. Sort"]`). Link labels are refused too, as a
# precaution.
NUMBERED_LABEL = re.compile(r"[\[\(\{>|]+\s*\"?\s*\d+\.\s")


def mermaid_faults(text: str) -> list[str]:
    """The lines of the Mermaid blocks of a Markdown text that Mermaid would refuse, or render as a list."""
    faults = []
    for found in MERMAID_BLOCK.finditer(text):
        for line in found.group(2).splitlines():
            if line.strip().startswith("%%"):
                continue
            bare = QUOTED.sub('""', line)
            if any(pattern.search(bare) for pattern in RESERVED_NODE) or NUMBERED_LABEL.search(line):
                faults.append(line.strip())
    return faults


def test_the_list_of_files_is_not_empty():
    assert markdown_files(), "no tracked .md file found"


@pytest.mark.parametrize("file", markdown_files(), ids=lambda f: str(f.relative_to(ROOT)))
def test_relative_links_point_to_present_files(file):
    assert broken_links(file) == []


@pytest.mark.parametrize("file", markdown_files(), ids=lambda f: str(f.relative_to(ROOT)))
def test_links_to_a_section_name_a_heading_of_the_target(file):
    assert broken_anchors(file) == []


# Every heading of every document, with no exception: a heading with two anchors fails at once.
@pytest.mark.parametrize("file", markdown_files(), ids=lambda f: str(f.relative_to(ROOT)))
def test_every_heading_has_one_anchor_on_both_forges(file):
    assert heading_faults(file.read_text(encoding="utf-8")) == []


# The title of a version in versions.md, as its "Change log" rule writes it: `Version <major>`, then the release date
# for a later version of the same major, then "second release" (up to "ninth release") for a later version whose dated
# title is already taken. The full number, whose dots would give two anchors, is in the first line.
MONTHS = "January|February|March|April|May|June|July|August|September|October|November|December"
ORDINALS = "second|third|fourth|fifth|sixth|seventh|eighth|ninth"
VERSION_TITLE = re.compile(rf"^Version (\d+)(?:, \d{{1,2}} (?:{MONTHS}) \d{{4}}(?:, (?:{ORDINALS}) release)?)?$")


def version_title_faults(text: str) -> list[str]:
    """The level 2 headings after "Change log" that are neither "Next version" nor a version title, and the version
    titles whose first line does not give the tag of the same major."""
    lines, faults, versions = text.splitlines(), [], False
    for index, line in enumerate(lines):
        if not line.startswith("## "):
            continue
        title = heading_text(line[3:])
        if title == "Change log":
            versions = True
            continue
        if not versions or title == "Next version":
            continue
        found = VERSION_TITLE.match(title)
        if not found:
            faults.append(f"{title}: not a version title")
            continue
        first = next((later for later in lines[index + 1:] if later.strip()), "")
        if not first.startswith(f"Tag `v{found.group(1)}."):
            faults.append(f"{title}: the first line does not give the tag")
    return faults


def test_every_version_title_follows_the_rule_of_versions_md():
    assert version_title_faults((ROOT / "extensions" / "sparql" / "docs" / "versions.md").read_text(encoding="utf-8")) == []


def test_the_checker_finds_a_version_title_out_of_the_rule():
    text = (
        "# Versions\n\n## Rules\n\n## Change log\n\n## Next version\n\n- Added: a line.\n\n"
        "## Version 2\n\nTag `v2.0.0`, created on 1 May 2027.\n\n"
        "## Version 4, 12 March 2027, third release\n\nTag `v4.2.1`, created on 12 March 2027.\n\n"
        "## Version 4, 12 March 2027, second release\n\nTag `v4.2.0`, created on 12 March 2027.\n\n"
        "## Version 4, 12 March 2027\n\nTag `v4.1.0`, created on 12 March 2027.\n\n"
        "## Version 4, 12 March 2027, 2nd release\n\nTag `v4.1.1`.\n\n"
        "## Version 4, 12 March 2027, first release\n\nTag `v4.1.1`.\n\n"
        "## Version 4, 12 March 2027, forth release\n\nTag `v4.1.1`.\n\n"
        "## Version 4, 12 March 2027, month release\n\nTag `v4.1.1`.\n\n"
        "## Version 4, second release\n\nTag `v4.0.2`.\n\n"
        "## Version 4.0.1\n\nTag `v4.0.1`.\n\n## Version 4, March 2027\n\nTag `v4.2.0`.\n\n"
        "## Version 4\n\nTag `v2.0.0`.\n\n## Version 3\n\nThe third version.\n"
    )
    assert version_title_faults(text) == [
        "Version 4, 12 March 2027, 2nd release: not a version title",
        "Version 4, 12 March 2027, first release: not a version title",
        "Version 4, 12 March 2027, forth release: not a version title",
        "Version 4, 12 March 2027, month release: not a version title",
        "Version 4, second release: not a version title",
        "Version 4.0.1: not a version title",
        "Version 4, March 2027: not a version title",
        "Version 4: the first line does not give the tag",
        "Version 3: the first line does not give the tag",
    ]


def test_the_checker_finds_a_heading_with_two_anchors():
    text = (
        "# Title\n\n## The program's settings\n\n## Forms accepted on `/greycat/sparql`\n\n## Exit codes of `verify.py`\n\n"
        "## Accounts\n\n## Accounts\n\n## The rule: zero trust\n\n```\n## Accounts\n```\n"
    )
    assert heading_faults(text) == [
        "The program's settings: the-program-s-settings on Forgejo, the-programs-settings on GitLab",
        "Forms accepted on /greycat/sparql: forms-accepted-on-greycat-sparql on Forgejo, "
        "forms-accepted-on-greycatsparql on GitLab",
        "Exit codes of verify.py: exit-codes-of-verify-py on Forgejo, exit-codes-of-verifypy on GitLab",
    ]


def test_the_checker_finds_a_broken_anchor(tmp_path):
    (tmp_path / "target.md").write_text(
        "# Title\n\n## Exit codes of `verify.py`\n\n## The rule: zero trust\n\n## Limits\n\n## Limits\n\n## Limits 1\n\n"
        "## The program's settings\n\n## Forms on `/greycat/sparql`\n\n"
        "```\n# not a heading\n```\n\n<a id=\"limits-1\"></a>\n",
        encoding="utf-8",
    )
    note = tmp_path / "note.md"
    note.write_text(
        "[a](target.md#the-rule-zero-trust) [b](target.md#limits-1) [d](#here)\n\n"
        "[e](target.md#exit-codes-of-verify-py) [f](target.md#exit-codes-of-verifypy) "
        "[g](target.md#not-a-heading) [h](target.md#limits-2)\n\n"
        "[i](target.md#the-program-s-settings) [j](target.md#the-programs-settings) "
        "[k](target.md#forms-on-greycat-sparql) [l](target.md#forms-on-greycatsparql) [m](target.md#limits)\n\n"
        "## Here\n",
        encoding="utf-8",
    )
    # a heading with a dot, an apostrophe or a slash inside a word has a different anchor on each forge: neither form
    # is accepted; a repeated heading (`Limits`) is reached by no form of its anchor, even one that another heading
    # (`Limits 1`) or an explicit anchor (`<a id>`, which GitLab removes) also carries
    assert broken_anchors(note) == [
        "target.md#limits-1",
        "target.md#exit-codes-of-verify-py",
        "target.md#exit-codes-of-verifypy",
        "target.md#not-a-heading",
        "target.md#limits-2",
        "target.md#the-program-s-settings",
        "target.md#the-programs-settings",
        "target.md#forms-on-greycat-sparql",
        "target.md#forms-on-greycatsparql",
        "target.md#limits",
    ]


def folding_faults(text: str) -> list[int]:
    """Lines where a `<details>` block would not render its Markdown: the line after `</summary>` and the line before
    `</details>` must be empty."""
    lines = text.splitlines()
    faults = []
    for n, line in enumerate(lines):
        if line.rstrip().endswith("</summary>") and (n + 1 >= len(lines) or lines[n + 1].strip()):
            faults.append(n + 1)
        if line.strip() == "</details>" and (n == 0 or lines[n - 1].strip()):
            faults.append(n + 1)
    return faults


@pytest.mark.parametrize("file", markdown_files(), ids=lambda f: str(f.relative_to(ROOT)))
def test_folded_blocks_and_diagrams_render(file):
    text = file.read_text(encoding="utf-8")
    assert folding_faults(text) == []
    assert mermaid_faults(text) == []


def test_the_checker_finds_a_folded_block_that_would_not_render():
    text = "<details>\n<summary>All cases</summary>\n| a |\n\n</details>\n\n<details>\n<summary>B</summary>\n\nx\n</details>\n"
    assert folding_faults(text) == [2, 11]
    diagram = "```mermaid\nflowchart LR\n    A[1. First] --> B[Second]\n    C[2 cases] --> D\n```\n"
    assert mermaid_faults(diagram) == ["A[1. First] --> B[Second]"]


@pytest.mark.parametrize("file", markdown_files(), ids=lambda f: str(f.relative_to(ROOT)))
def test_no_em_dash_and_no_en_dash(file):
    lines = [
        n for n, line in enumerate(file.read_text(encoding="utf-8").splitlines(), 1)
        if DASHES.search(line)
    ]
    assert lines == []


@pytest.mark.parametrize("file", markdown_files(), ids=lambda f: str(f.relative_to(ROOT)))
def test_no_mermaid_block_uses_a_reserved_word_or_a_numbered_label(file):
    assert mermaid_faults(file.read_text(encoding="utf-8")) == []


def test_the_mermaid_check_finds_reserved_words_and_numbered_labels():
    text = (
        "```mermaid\nflowchart LR\n"
        "    subgraph product[The product]\n        a[A]\n    end\n"
        '    sorted -->|"load"| graph[("Graph")]\n'
        "    nt --> graph\n"
        "    graph --> report\n"
        "    b --> end\n"
        "    c[\"1. Prepare\"] --> d\n"
        '    e["Step 1. sort"] --> f["Graph in GreyCat, then the end"]\n'
        '    g["see graph(x) and end[y]"] --> h["a & graph"]\n'
        "    class e,f highlighted\n"
        "    style g fill:#fff\n"
        "    classDef highlighted stroke-width:2px\n"
        "    %% graph[comment]\n"
        "    i -.- style\n"
        "    j === click\n"
        "    k ~~~ flowchart\n"
        "    l & graph --> m\n"
        "    graph & u --> v\n"
        "    n --> o & end\n"
        "    w -- call --> x\n"
        '    p -->|"1. first"| q\n'
        '    r["Total<br>2. Sort"] --> s\n'
        "```\n"
        "```text\ngraph[not a diagram]\n```\n"
        "- a list item:\n\n  ~~~mermaid\n  flowchart LR\n    t --> call\n  ~~~\n"
    )
    assert mermaid_faults(text) == [
        'sorted -->|"load"| graph[("Graph")]',
        "nt --> graph",
        "graph --> report",
        "b --> end",
        'c["1. Prepare"] --> d',
        "i -.- style",
        "j === click",
        "k ~~~ flowchart",
        "l & graph --> m",
        "graph & u --> v",
        "n --> o & end",
        'p -->|"1. first"| q',
        'r["Total<br>2. Sort"] --> s',
        "t --> call",
    ]


def guide_function(name: str) -> str:
    """The text of a shell function of the SPARQL guide, from `name() {` to its closing brace."""
    text = (ROOT / "extensions" / "sparql" / "docs" / "sparql-guide.md").read_text(encoding="utf-8")
    found = re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", text, re.S | re.M)
    assert found, f"no function {name} in extensions/sparql/docs/sparql-guide.md"
    return found.group(0)


# the guide names both shells; zsh is tried where it is installed
SHELLS = ["bash"] + (["zsh"] if shutil.which("zsh") else [])


@pytest.mark.parametrize("shell", SHELLS)
def test_the_guide_s_sparql_function_sends_any_password_intact(shell, tmp_path):
    """A curl config reads `\\` as an escape and ends a quoted value at `"`: unescaped, `a\\b"c d` would leave as `ab`.
    The function of the guide is run as written, against a listener on the machine itself, which records the header."""
    received = []

    class Listener(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            received.append(self.headers.get("Authorization"))
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            self.send_response(200)
            self.send_header("Content-Length", "4")
            self.end_headers()
            self.wfile.write(b"true")

        def log_message(self, *arguments):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Listener)
    # one request at most, and never more than ten seconds of waiting for it
    server.timeout = 10
    thread = threading.Thread(target=server.handle_request, daemon=True)
    thread.start()
    password = 'a\\b"c d'
    script = guide_function("sparql") + "sparql --noproxy '*' --data-urlencode 'query=ASK {}' \"$endpoint/sparql\"\n"
    environment = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "endpoint": f"http://127.0.0.1:{server.server_address[1]}",
        "sparql_account": "client",
        "sparql_password": password,
    }
    try:
        done = subprocess.run([shell, "-c", script], env=environment, capture_output=True, text=True, timeout=10)
        # a shell that failed sent nothing: the test fails at once, without waiting for the listener
        assert done.returncode == 0, done.stderr
        # a shell that answered without reaching the listener fails here too, without waiting
        assert done.stdout == "true"
        # curl has had its answer: the listener has finished its request
        thread.join(timeout=5)
    finally:
        server.server_close()
    assert received == ["Basic " + base64.b64encode(f"client:{password}".encode()).decode()]


def test_every_cited_test_exists_in_the_code():
    defined = defined_tests()
    assert len(defined) > 100, f"only {len(defined)} test functions found: the scan of the code is broken"
    missing = {
        str(file.relative_to(ROOT)): found
        for file in markdown_files()
        if (found := missing_tests(file.read_text(encoding="utf-8"), defined, ROOT / BRIDGE))
    }
    assert missing == {}


def test_the_checker_finds_a_test_that_does_not_exist(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "ops.rs").write_text("mod tests {\n    fn kept() {}\n}\n", encoding="utf-8")
    (tmp_path / "tests" / "writes.rs").write_text("fn said() {}\n", encoding="utf-8")
    text = (
        "`test_present` `test_present[one]` `test_absent` `test_file.py` `test_*.py` "
        "`ops::tests::kept` `ops::tests::gone` `writes::said` `writes::gone` `ops::tests` `sparql_api::query`\n"
    )
    assert missing_tests(text, {"test_present"}, tmp_path) == [
        "test_absent",
        "ops::tests::gone",
        "writes::gone",
    ]


def test_the_checker_finds_a_broken_link(tmp_path):
    note = tmp_path / "note.md"
    (tmp_path / "present.md").write_text("here\n", encoding="utf-8")
    note.write_text(
        "[good](present.md) [missing](missing.md) [section](present.md#section) "
        "[external](https://example.org/x.md) [anchor](#title)\n"
        "`[code](missing2.md)`\n```\n[block](missing3.md)\n```\n",
        encoding="utf-8",
    )
    assert broken_links(note) == ["missing.md"]


def test_the_checker_finds_a_dash():
    assert DASHES.search(f"one {EM_DASH} two") and DASHES.search(f"one {EN_DASH} two")
    assert not DASHES.search("one - two")
