"""Every text that a late test looks for in an answer or a log is written by the code.

The integration tests of the tools and the deployment smoke test only run at the full tier, against a real GreyCat
and a real bridge. When a message changes (a translation can change them all), a test still looking
for the old text fails late on the CI, or never, when the text is in a branch the run does not take. This test
reads the tests and the sources instead, in a second:
- each text these tests compare (`in`, `not in`, `startswith`, `endswith`, `match=`, `re.search`...), cut at the
  placeholders of an f-string, is found in the code: the bridge, the GCL server (its tests left out), the tools,
  the launcher and the scripts. A text the code builds from pieces is listed in COMPOSED, with the piece that
  builds it;
- no compared text is French prose: the code writes its messages in English.
"""
import re
from pathlib import Path

import common

TOOLS = Path(__file__).resolve().parent
TRIPLESTORE = TOOLS.parent
ROOT = TRIPLESTORE.parent.parent

# The late tests: they need a real GreyCat or a real bridge, and run at the full tier only.
LATE = sorted(TOOLS.glob("test_integration_*.py")) + [ROOT / "scripts" / "test_smoke_test.py"]

# Texts the code builds from pieces, so that no source line holds them whole. Each one names where it is built.
COMPOSED = {
    "FAILED: read through /sparql": "scripts/smoke_test.sh, fail \"read through $path\"",
    "bound to this sorted set after comparing 10 addresses, 5 values and 8 links": "bulk_load.py, log(f\"graph bound to this sorted set after comparing {...}\")",
    "load_api::stats returned None instead of its fields: check that the graph exists": "common.py, f\"{call} returned {answer!r:.200} instead of its fields\"",
    "GreyCat refused bulk_api::bulk_reset_words": "bulk_load.py, f\"GreyCat refused {fn}\"",
    "terms_proof: proof started again, GreyCat holds no proof under way": "bulk_load.py, f\"{name}: proof started again, ...\"",
    "values_proof: resumed at slice 1": "bulk_load.py, f\"{name}: resumed at slice {n}\"",
    "no heartbeat for more than 6 s": "lock.sh, lost \"no heartbeat for more than $life s ...\"",
    "died without a test stopping it": "conftest.py, f\"... ({name}) died without a test stopping it\"",
    "word index not probed": "verify.py, f\"{label} not probed\"",
    "restore failed: greycat restore failed": "run.sh, failed=\"greycat restore failed\", then \"restore failed: $failed. ...\"",
}

LITERAL = r'''(f?)r?("(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*')'''
COMPARED = [re.compile(LITERAL + r"\s+(?:not\s+)?in\b"),
            re.compile(r"\.(?:startswith|endswith)\(\s*" + LITERAL),
            re.compile(r"\bmatch=" + LITERAL),
            re.compile(r"\bre\.(?:search|match|fullmatch)\(\s*" + LITERAL)]
# French prose: the small words of French grammar, that English messages never hold. Identifiers (settings, fields,
# file names) are left out first.
FRENCH = set("""le la les des du une est sont pas ne sans avec pour par sur dans aux qui que dont aucun aucune rien
trop plus moins doit peut cette ces""".split())


def code():
    """The text of every source that writes a message: the bridge, the GCL server without its tests, the tools, the
    launcher and the scripts, without any test file."""
    files = list((TRIPLESTORE / "bridge" / "src").rglob("*.rs"))
    files += [p for p in (TRIPLESTORE / "server" / "src").rglob("*.gcl") if not p.name.endswith("_test.gcl")]
    files += [p for folder in (TOOLS, TRIPLESTORE / "w3c-conformance", TRIPLESTORE / "server" / "hooks", ROOT / "deploy" / "launcher",
                                 ROOT / "scripts")
              for p in folder.glob("*") if p.suffix in (".py", ".sh") and not p.name.startswith("test_")]
    return "\n".join(without_comments(p.read_text(encoding="utf-8")) for p in sorted(files))


def without_comments(text):
    """The text without its comment lines (`#` or `//` at the start of a line): a comment that still names an old
    message must not pass for the code that writes it."""
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith(("#", "//")))


def compared(paths, base=ROOT):
    """(file:line, text) for each text the tests compare, an f-string cut at its placeholders. Only texts of two
    words or more count: a single word (a name, a field, a number) is not a message. Neither is a regular expression
    the test runs over a source (`\\w`, `\\s`...) nor RDF data (`<http://example.org/a> ...`)."""
    found = []
    for path in paths:
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if line.lstrip().startswith("#"):
                continue
            for pattern in COMPARED:
                for match in pattern.finditer(line):
                    literal = match.group(2)[1:-1].replace('\\"', '"').replace("\\'", "'")
                    for part in (re.split(r"\{[^}]*\}", literal) if match.group(1) else [literal]):
                        part = part.strip()
                        if re.search(r"\\[wsbd(]", part) or part.startswith("<"):
                            continue
                        if " " in part and len(re.findall(r"[A-Za-zÀ-ÿ]{2,}", part)) >= 2:
                            found.append((f"{path.relative_to(base)}:{n}", part))
    return found


def french(text):
    """True for French prose: two French words, or an accented letter, once identifiers are left out."""
    prose = re.sub(r"\b[\w.]*[_A-Z0-9][\w.]*\b|\\[nrt]", " ", text)
    words = set(re.findall(r"(?<![\w-])[a-zàâçéèêëîïôûùüÿœ']+(?![\w-])", prose))
    return len(words & FRENCH) >= 2 or bool(re.search(r"[àâçéèêëîïôûùüÿœ]", prose))


def test_every_text_a_late_test_compares_is_written_by_the_code():
    written = code()
    missing = [f"{at}: {text!r}" for at, text in compared(LATE) if text not in written and text not in COMPOSED]
    assert missing == [], "texts no source writes (a message changed?):\n" + "\n".join(missing)


def test_every_composed_text_is_compared():
    # a composed text no test compares any more leaves the list
    texts = {text for _, text in compared(LATE)}
    assert [text for text in COMPOSED if text not in texts] == []


def test_no_late_test_compares_french_prose():
    found = [f"{at}: {text!r}" for at, text in compared(LATE) if french(text)]
    assert found == [], "French texts compared, the code writes English:\n" + "\n".join(found)


def test_the_checks_see_a_french_fragment_without_accents_and_every_form_of_comparison(tmp_path):
    # the hard cases: a short fragment without an accent, a cut f-string, startswith, match=
    sample = tmp_path / "test_integration_sample.py"
    sample.write_text('assert "ne part pas" in said\n'
                      'assert text.startswith(f"{port} the bridge is fine")\n'
                      'with pytest.raises(OSError, match="la demande est arrêtée"):\n'
                      '    assert re.search("sans une langue", said)\n')
    assert [text for _, text in compared([sample], tmp_path)] == ["ne part pas", "the bridge is fine", "la demande est arrêtée",
                                                                  "sans une langue"]
    assert french("ne part pas") and french("sans une langue") and french("la demande est arrêtée")
    assert not french("each line ends with \\n") and not french("GREYCAT_TEST_ALLOW_UNLISTED_CHECKSUM=1 is set")


# The markers one component writes and another recognises: a marker changed on one side only breaks the reader in
# silence (a refusal then gets the wrong status, a hold is no longer recognised). Each marker must be in the source of
# its writer and of each of its readers.
GCL = "server/src (without its tests)"
BRIDGE = "bridge/src"
MARKERS = {
    "hold-lost": (GCL, ["tools/common.py"]),
    "hold-taken": (GCL, ["tools/bulk_load.py"]),
    "is held by a bulk load": (GCL, ["bridge/src/protocol.rs", "tools/test_integration_tokens.py"]),
    "held by a bulk load": (GCL, ["tools/test_integration_recovery.py", "tools/test_integration_held_graph.py"]),
    "graph held by a bulk load": (BRIDGE, ["tools/test_integration_tokens.py"]),
    "literal with too many words: more than ": (GCL, ["bridge/src/protocol.rs"]),
    "too many graphs: ": (GCL, ["bridge/src/protocol.rs"]),
    "too many graph creations: ": (GCL, ["bridge/src/protocol.rs"]),
    "hash collision: ": (GCL, ["bridge/src/protocol.rs"]),
    "LOAD is not supported by this engine": (GCL, ["bridge/src/protocol.rs"]),
    "write quota exceeded": (GCL, ["bridge/src/main.rs"]),
    "this update needs ": (GCL, ["bridge/src/main.rs"]),
    " (other operations follow)": (GCL, ["bridge/src/main.rs"]),
    "deadline exceeded": (GCL, ["bridge/src/source.rs"]),
    "permission denied": (GCL, ["bridge/src/source.rs"]),
    "write deadline passed: ": (GCL, ["bridge/src/protocol.rs"]),
    "IRI too long: ": (GCL, ["bridge/src/source.rs"]),
    "blank node label too long: ": (GCL, ["bridge/src/source.rs"]),
    "language tag too long: ": (GCL, ["bridge/src/source.rs"]),
    "SPARQL bridge listening on ": (BRIDGE, ["tools/test_integration_loading.py", "../../scripts/test_smoke_test.py"]),
    "conflicting write with another write to the same graph": (BRIDGE, ["tools/common.py"]),
    "the proof starts again": (GCL, ["tools/bulk_load.py"]),
    "this slice comes after": (GCL, ["tools/bulk_load.py"]),
    "slice starts at": (GCL, ["tools/bulk_load.py"]),
    "registrations: complete": (GCL, ["../../deploy/launcher/run.sh"]),
    "malformed": (BRIDGE, ["w3c-conformance/sparql_suite.py"]),
    "federated query refused": (BRIDGE, ["w3c-conformance/sparql_suite.py"]),
    "SERVICE refused": (BRIDGE, ["w3c-conformance/sparql_suite.py", "tools/test_integration_federation.py"]),
}


def writer_source(where):
    if where == GCL:
        return "\n".join(without_comments(p.read_text(encoding="utf-8")) for p in sorted((TRIPLESTORE / "server" / "src").rglob("*.gcl"))
                         if not p.name.endswith("_test.gcl"))
    return "\n".join(without_comments(p.read_text(encoding="utf-8")) for p in sorted((TRIPLESTORE / where).rglob("*.rs")))


def test_every_marker_is_written_and_read_with_the_same_text():
    faults = []
    for marker, (writer, readers) in MARKERS.items():
        if marker not in writer_source(writer):
            faults.append(f"{marker!r}: not written by {writer}")
        faults += [f"{marker!r}: not read by {reader}" for reader in readers if marker not in without_comments((TRIPLESTORE / reader).read_text(encoding="utf-8"))]
    assert faults == [], "markers changed on one side only:\n" + "\n".join(faults)


def test_the_tools_explain_a_conflicting_write_with_the_words_of_the_bridge():
    # the tools and the bridge say the same thing of the same refusal, and the tests compare the whole text
    assert common.CONFLICTING_TEXT.startswith("conflicting write with another write to the same graph")
