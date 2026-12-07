"""Compares what GreyCat stored with the reference reading (Oxigraph) of the W3C files.

rdflib is not used: it rejects valid files of the W3C suite.

Inputs: tests.json (fetch_w3c.py), reports.ndjson and triples.ndjson (the GreyCat run).
Output: one CSV line per test, and a count per category.
"""

import csv
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

from pyoxigraph import BlankNode, RdfFormat, parse

BNODE = "_:b"


def norm(token: str) -> str:
    """Blank node labels cannot be compared: they are all mapped to the same one."""
    return BNODE if token.startswith("_:") else token


def reference_triples(path: Path) -> set:
    with open(path, "rb") as f:
        triples = list(parse(f, format=RdfFormat.N_TRIPLES))
    return {
        tuple(BNODE if isinstance(t, BlankNode) else str(t) for t in (tr.subject, tr.predicate, tr.object))
        for tr in triples
    }


def classify(kind: str, report: dict, stored: set, expected: set | None) -> str:
    if kind == "negative":
        accepted = report["errors"] == 0 and report["triples"] > 0
        return "invalid and accepted" if accepted else "invalid and rejected"
    if stored == expected:
        return "valid and identical"
    if report["errors"] > 0 or len(stored) < len(expected):
        return "valid with loss"
    return "valid and distorted"


def main(suite: Path, results: Path, out: Path) -> None:
    tests = json.loads((suite / "tests.json").read_text())
    reports = {r["file"]: r for r in map(json.loads, open(results / "reports.ndjson"))}
    stored = defaultdict(set)
    for t in map(json.loads, open(results / "triples.ndjson")):
        stored[t["file"]].add((norm(t["s"]), norm(t["p"]), norm(t["o"])))

    rows = []
    for t in tests:
        rep = reports[t["file"]]
        expected = reference_triples(suite / "files" / t["file"]) if t["kind"] == "positive" else None
        got = stored[t["file"]]
        category = classify(t["kind"], rep, got, expected)
        example = ""
        if category in ("valid and distorted", "valid with loss"):
            missing = sorted(expected - got)[:1]
            extra = sorted(got - expected)[:1]
            example = f"expected {missing}; stored {extra}"
        rows.append([t["name"], t["kind"], category, rep["lines"], rep["errors"], rep["triples"],
                     len(expected) if expected is not None else "", example])

    with open(out, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["test", "type", "category", "lines", "errors", "triples stored",
                    "triples expected", "example"])
        w.writerows(rows)
    for category, n in Counter(r[2] for r in rows).most_common():
        print(f"{n:3d}  {category}")


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]))
