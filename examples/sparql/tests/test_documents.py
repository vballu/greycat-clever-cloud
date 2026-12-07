"""Checks of the documents of this folder and of the READMEs of the other examples: links, folded blocks, dashes, no
password or token on a curl command line, no question left to a command, no address of an installation, Mermaid labels,
and the files and sections of this repository that they name."""

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPOSITORY = ROOT.parent.parent


def documents():
    return [ROOT / "README.md", *sorted(ROOT.glob("docs/*.md")), ROOT / "eurovoc" / "README.md",
            ROOT / "dbpedia" / "README.md", ROOT.parent / "hello" / "README.md", ROOT.parent / "metrics" / "README.md",
            ROOT.parent / "metrics" / "loader" / "README.md"]


def slug(heading):
    """The anchor that the forge gives a heading: lower case, punctuation dropped, spaces as hyphens."""
    return re.sub(r"[^\w\- ]", "", heading.strip().lower()).replace(" ", "-")


def test_every_link_of_the_documents_leads_somewhere():
    for path in documents():
        for target in re.findall(r"\]\(([^)\s]+)\)", path.read_text()):
            if target.startswith("https://"):
                continue
            file, _, anchor = target.partition("#")
            linked = (path.parent / file).resolve() if file else path
            assert linked.exists(), (path.name, target)
            if anchor:
                headings = re.findall(r"^#+ (.+)$", linked.read_text(), re.MULTILINE)
                assert anchor in {slug(h) for h in headings}, (path.name, target)


def test_every_folded_block_renders_and_no_document_holds_a_dash():
    # The forge renders the tables and code inside <details> only after a blank line.
    for path in documents():
        text = path.read_text()
        assert text.count("<details>") == text.count("</details>"), path.name
        for after in re.findall(r"</summary>\n(.*)\n", text):
            assert after.strip() == "", path.name
        for before in re.findall(r"\n(.*)\n *</details>", text):
            assert before.strip() == "", path.name
        assert chr(0x2014) not in text and chr(0x2013) not in text, path.name


def pipeline_parts(line):
    """The commands of a shell line, split at each | that no quote holds and no backslash escapes."""
    parts, current, quote, escaped = [], "", None, False
    for char in line:
        if escaped:
            escaped = False
        elif char == "\\" and quote != "'":
            escaped = True
        elif quote:
            quote = None if char == quote else quote
        elif char in "'\"":
            quote = char
        elif char == "|":
            parts.append(current)
            current = ""
            continue
        current += char
    return [*parts, current]


# A secret named on the command line of curl, where any user of the machine reads it (ps, /proc): a password, a token,
# an Authorization header or -u/--user. The documents pass them on the standard input of curl instead (-K -, @-).
SECRET_ON_CURL = re.compile(r"password|token|secret|authorization|(^|\s)(-u|--user)(\s|=)", re.IGNORECASE)


def curl_secrets(text):
    """The curl commands of the shell blocks of a document that carry a secret on their command line."""
    found = []
    for block in re.findall(r"^```(?:bash|sh)\n(.*?)^```", text, re.MULTILINE | re.DOTALL):
        for line in block.replace("\\\n", " ").splitlines():
            found += [part.strip() for part in pipeline_parts(line)
                      if re.search(r"(^|[\s($;{])curl\s", part) and SECRET_ON_CURL.search(part)]
    return found


def test_no_document_puts_a_secret_on_a_curl_command_line():
    for path in documents():
        assert curl_secrets(path.read_text()) == [], path


def test_the_check_finds_a_secret_on_a_curl_command_line():
    text = "\n".join([
        "```bash",
        "T=$(curl -sf -X POST \"$URL/runtime::Identity::login\" -d \"[\\\"a\\\",\\\"$A_PASSWORD\\\"]\" | jq -r .)",
        "curl -sf -H \"Authorization: $T\" \"$URL/f\"",
        "curl -u \"reader:$P\" \\",
        "  \"$URL/sparql\"",
        "printf 'user = \"%s\"\\n' \"$P\" | curl -K - --data-urlencode 'query=SELECT ?s { ?s <a>|<b> ?o }' \"$URL\"",
        "```",
    ])
    assert [part.split()[0:2] for part in curl_secrets(text)] == [
        ["T=$(curl", "-sf"], ["curl", "-sf"], ["curl", "-u"]]


def test_every_addon_delete_runs_without_a_question():
    # `clever addon delete` asks for a confirmation: without --yes, a script that runs it waits.
    commands = [line for path in documents() for line in path.read_text().splitlines() if "clever addon delete" in line]
    assert commands, "the documents say how to remove the Cellar add-on of the datasets"
    for line in commands:
        assert re.search(r"clever addon delete [^`]*--yes`", line), line


def test_no_address_and_no_state_of_publication_in_the_documents():
    # The addresses of a forge belong to an installation, never to this repository.
    files = [*documents(), *ROOT.glob("*.tf"), ROOT / "terraform.tfvars.example",
             *(ROOT.parent / "hello").glob("*.tf"), ROOT.parent / "hello" / "terraform.tfvars.example",
             *(ROOT.parent / "metrics").glob("*.tf"), ROOT.parent / "metrics" / "terraform.tfvars.example"]
    for path in files:
        text = path.read_text()
        assert "not published" not in text, path.name
        assert "TO FILL IN" not in text, path.name
        assert "<forge>" not in text, path.name


def test_no_mermaid_label_reads_as_a_list():
    # Mermaid 11 reads a label that starts with a number, a dot and a space as a Markdown list, and shows
    # "Unsupported markdown: list" in place of the label.
    for path in [*documents(), REPOSITORY / "README.md"]:
        for block in re.findall(r"^ *```mermaid\n(.*?)^ *```", path.read_text(), re.MULTILINE | re.DOTALL):
            labels = re.findall(r'"([^"]*)"', block) + re.findall(r'[\[(|]\s*([^"\[\]()|]+)', block)
            assert [label for label in labels if re.match(r"\s*\d+\. ", label)] == [], path.name


# --- Files and sections of this repository named in the files of this folder -----------------------------------------

# A file or a folder of the extension or of the deployments, named by its path from the root of the repository, with
# or without the anchor of a section, such as extensions/sparql/docs/measurements.md#<section>. A docs/ path alone belongs
# to the folder that names it, and is not checked here; a link is checked by the link test above. A section is named
# by its anchor, never in prose, which no check could follow.
REPOSITORY_PATH = re.compile(r"(?<![\w./-])((?:extensions|deploy|examples)/[\w./-]*[\w-])(?:#([\w-]+))?")


def references_in(name, text):
    """The files and folders of this repository that a text names, as (file, path, anchor)."""
    return [(name, path, anchor) for path, anchor in REPOSITORY_PATH.findall(text)]


def repository_references(folder):
    """The files and folders of this repository named in every text file that git tracks in the folder. The folder
    compare-oxigraph is left out: a root configuration of its own, whose examples/ is its own subfolder."""
    names = subprocess.run(["git", "-C", str(folder), "ls-files", "-z", "--full-name", ".", ":!compare-oxigraph"],
                           capture_output=True, check=True, timeout=30).stdout.decode().split("\0")
    found = []
    for name in filter(None, names):
        try:
            text = (REPOSITORY / name).read_text(encoding="utf-8")
        except (UnicodeDecodeError, IsADirectoryError, FileNotFoundError):
            continue
        found += references_in(name, text)
    return found


def heading_text(raw):
    """The text of a heading as the forges read it: code spans keep their content, links their label, tags go."""
    text = re.sub(r"`([^`]*)`", r"\1", raw)
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", text)
    return re.sub(r"<[^>]+>", "", text).replace("**", "").strip()


def forgejo_anchor(title):
    """Forgejo: letters, digits, _ and - kept in lower case, each run of anything else turned into one -."""
    return re.sub(r"[^\w-]+", "-", title.lower()).strip("-")


def gitlab_anchor(title):
    """GitLab: anything but letters, digits, _, spaces and - removed, spaces turned into -, runs of - made one."""
    return re.sub(r"-{2,}", "-", re.sub(r"[^\w\- ]", "", title.lower()).replace(" ", "-"))


def anchors(text, anchor):
    """The anchors of a document: its headings, numbered when repeated, and its <a id> tags."""
    found, seen, fenced = set(re.findall(r"<a\s+(?:id|name)=\"([^\"]+)\"", text)), {}, False
    for line in text.splitlines():
        if re.match(r"^\s*(```|~~~)", line):
            fenced = not fenced
            continue
        heading = None if fenced else re.match(r"^#{1,6}\s+(.*?)\s*#*\s*$", line)
        if heading:
            base = anchor(heading_text(heading.group(1)))
            count = seen.get(base, 0)
            seen[base] = count + 1
            found.add(base if count == 0 else f"{base}-{count}")
    return found


def missing_in(references, root):
    """The references whose file is not under root, or whose anchor is not that of a heading on both forges."""
    missing = []
    for name, path, anchor in references:
        target = root / path
        if not target.exists():
            missing.append(f"{name}: {path}")
        elif anchor:
            text = target.read_text(encoding="utf-8") if target.is_file() else ""
            if anchor not in anchors(text, forgejo_anchor) & anchors(text, gitlab_anchor):
                missing.append(f"{name}: {path}#{anchor}")
    return missing


def test_every_file_of_the_repository_named_here_exists_with_its_section():
    # The engine, its tools and its documents live in extensions/sparql: a document renamed or a heading reworded
    # there leaves a dead reference here.
    references = repository_references(ROOT)
    assert references, "no reference to the repository found: the scan is broken"
    assert missing_in(references, REPOSITORY) == []


def test_the_reference_check_finds_a_missing_file_or_section(tmp_path):
    # The paths are built here, so that the scan of this file does not take them for references.
    top = "extensions"
    (tmp_path / top / "docs").mkdir(parents=True)
    (tmp_path / top / "docs" / "kept.md").write_text(
        "# Title\n\n## Exit codes of `verify`\n\n## Limits\n\n## Limits\n\n## The program's settings\n\n"
        "```\n## Not a heading\n```\n")
    (tmp_path / top / "tools").mkdir()
    (tmp_path / top / "tools" / "benchmark.py").write_text("")
    text = (f"`{top}/docs/kept.md#exit-codes-of-verify` `{top}/docs/kept.md#limits-1` `{top}/docs/kept.md`\n"
            f"`{top}/docs/gone.md` `{top}/docs/kept.md#gone` `{top}/docs/kept.md#not-a-heading`\n"
            f"`{top}/docs/kept.md#the-program-s-settings` `{top}/docs/kept.md#the-programs-settings`\n"
            f"`{top}/tools/benchmark.py`, `{top}/tools/gone.py`, `{top}/tools#section`, `docs/elsewhere.md`,\n"
            f"[a link](../../{top}/docs/gone.md)\n")
    references = references_in("note.md", text)
    assert len(references) == 11
    # A heading with an apostrophe inside a word has a different anchor on each forge: neither form is accepted.
    assert missing_in(references, tmp_path) == [
        f"note.md: {top}/docs/gone.md",
        f"note.md: {top}/docs/kept.md#gone",
        f"note.md: {top}/docs/kept.md#not-a-heading",
        f"note.md: {top}/docs/kept.md#the-program-s-settings",
        f"note.md: {top}/docs/kept.md#the-programs-settings",
        f"note.md: {top}/tools/gone.py",
        f"note.md: {top}/tools#section",
    ]
