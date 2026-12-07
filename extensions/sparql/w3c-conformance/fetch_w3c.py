"""Downloads the W3C RDF 1.1 N-Triples test suite (manifest and files).

Writes the .nt files to <dest>/files/ and the list of tests to <dest>/tests.json.
"""

import json
import sys
import urllib.request
from pathlib import Path

from rdflib import Graph, Namespace, URIRef
from rdflib.namespace import RDF

BASE = "https://raw.githubusercontent.com/w3c/rdf-tests/main/rdf/rdf11/rdf-n-triples/"
MF = Namespace("http://www.w3.org/2001/sw/DataAccess/tests/test-manifest#")
RDFT = Namespace("http://www.w3.org/ns/rdftest#")


def load_tests(manifest_ttl: str) -> list:
    """A sorted list of {name, kind, file}, where kind is positive or negative."""
    g = Graph().parse(data=manifest_ttl, format="turtle", publicID=BASE + "manifest.ttl")
    kinds = {RDFT.TestNTriplesPositiveSyntax: "positive", RDFT.TestNTriplesNegativeSyntax: "negative"}
    tests = []
    for test, _, t in g.triples((None, RDF.type, None)):
        if t not in kinds:
            continue
        action = g.value(test, MF.action)
        tests.append({
            "name": str(g.value(test, MF.name)),
            "kind": kinds[t],
            "file": str(action).rsplit("/", 1)[-1],
        })
    return sorted(tests, key=lambda x: x["name"])


def main(dest: Path) -> None:
    files = dest / "files"
    files.mkdir(parents=True, exist_ok=True)
    manifest = urllib.request.urlopen(BASE + "manifest.ttl", timeout=60).read().decode()  # nosec B310  # https BASE
    tests = load_tests(manifest)
    for t in tests:
        target = files / t["file"]
        if not target.exists():
            target.write_bytes(urllib.request.urlopen(BASE + t["file"], timeout=60).read())  # nosec B310  # https BASE
    (dest / "tests.json").write_text(json.dumps(tests, indent=1))
    print(f"{len(tests)} tests: "
          f"{sum(t['kind'] == 'positive' for t in tests)} positive, "
          f"{sum(t['kind'] == 'negative' for t in tests)} negative")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
