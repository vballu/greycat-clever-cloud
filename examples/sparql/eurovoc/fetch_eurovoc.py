"""Downloads EuroVoc (graph <http://eurovoc.europa.eu/100141>) as N-Triples.

The public SPARQL endpoint of the Publications Office: one CONSTRUCT query per slice of 200,000 triples of a single
predicate, with a pause between two queries.
FOLDER holds predicates.csv before the first run: one row per predicate of the graph, columns `p` (the predicate IRI)
and `n` (its number of triples). The slices follow these counts.
The result, FOLDER/eurovoc.nt, is read back with Oxigraph to check that nothing is missing: a count that differs from
the one in predicates.csv makes the script end in failure (exit code 1).

Usage: fetch_eurovoc.py FOLDER [PREDICATE...]
"""

import csv
from collections import Counter
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

ENDPOINT = "https://publications.europa.eu/webapi/rdf/sparql"
GRAPH = "http://eurovoc.europa.eu/100141"
PAGE = 200_000
PAUSE_SECONDS = 3
READ_SECONDS = 180  # one read of the answer
ANSWER_SECONDS = 600  # the whole answer of one query


def pages(counts: dict, size: int = PAGE) -> list:
    """(predicate, offset) pairs that cover each predicate in slices of `size`."""
    return [(p, off) for p, n in counts.items() for off in range(0, n, size)]


def construct_query(predicate: str, offset: int, size: int = PAGE, ordered: bool = False) -> str:
    """Without ORDER BY, the endpoint returns slices that overlap."""
    order = " ORDER BY ?s ?o" if ordered else ""
    return (f"CONSTRUCT {{ ?s <{predicate}> ?o }} WHERE {{ GRAPH <{GRAPH}> "
            f"{{ ?s <{predicate}> ?o }} }}{order} LIMIT {size} OFFSET {offset}")


SUBJECT_BASE = "http://eurovoc.europa.eu/"
SUBJECT_CHARS = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"


def partition_queries(predicate: str) -> list:
    """One query without OFFSET per first character of the subject, plus one for the rest.

    ORDER BY over large slices fails on the server side: the predicate is split so that each query fits in a single
    page.
    """
    head = f"CONSTRUCT {{ ?s <{predicate}> ?o }} WHERE {{ GRAPH <{GRAPH}> {{ ?s <{predicate}> ?o }} "
    queries = [head + f'FILTER(STRSTARTS(STR(?s), "{SUBJECT_BASE}{c}")) }}' for c in SUBJECT_CHARS]
    queries.append(head + f'FILTER(!REGEX(STR(?s), "^{SUBJECT_BASE}[0-9a-zA-Z]")) }}')
    return queries


def read_within(response, seconds: float, clock=time.monotonic) -> bytes:
    """The whole body of `response`, read in chunks. The timeout of urlopen bounds each read only: past `seconds` in
    all, an endpoint that trickles its answer stops the download with TimeoutError. read1 returns what one read of the
    socket brings: read would wait for a full chunk, and the deadline would only be checked between two of them."""
    deadline = clock() + seconds
    chunks = []
    while chunk := response.read1(1 << 16):
        if clock() > deadline:
            raise TimeoutError(f"the answer of {ENDPOINT} did not arrive in {seconds} s")
        chunks.append(chunk)
    return b"".join(chunks)


def get(query: str, accept: str) -> bytes:
    url = ENDPOINT + "?" + urllib.parse.urlencode({"query": query})
    req = urllib.request.Request(url, headers={"Accept": accept})
    with urllib.request.urlopen(req, timeout=READ_SECONDS) as resp:  # nosec B310  # the fixed https ENDPOINT
        return read_within(resp, ANSWER_SECONDS)


def main(dest: Path, only: list = None) -> int:
    """`only`: predicates to download again in a stable order, appended to the end of the file. Returns 1 if the file
    read back does not hold the expected number of triples, 0 otherwise."""
    dest.mkdir(parents=True, exist_ok=True)
    with open(dest / "predicates.csv") as f:
        counts = {r["p"]: int(r["n"]) for r in csv.DictReader(f)}
    if only:
        counts = {p: n for p, n in counts.items() if p in only}
    out = dest / "eurovoc.nt"
    if only:
        queries = [(p, q) for p in counts for q in partition_queries(p)]
    else:
        queries = [(p, construct_query(p, off)) for p, off in pages(counts)]
    with open(out, "ab" if only else "wb") as f:
        for i, (p, q) in enumerate(queries):
            if i:
                time.sleep(PAUSE_SECONDS)
            f.write(get(q, "application/n-triples"))
            print(f"{i + 1}/{len(queries)} {p}", flush=True)
    if only:
        with open(dest / "predicates.csv") as f:
            counts = {r["p"]: int(r["n"]) for r in csv.DictReader(f)}

    from pyoxigraph import RdfFormat, parse
    with open(out, "rb") as f:
        triples = set(parse(f, format=RdfFormat.N_TRIPLES))
    distinct = len(triples)
    expected = sum(counts.values())
    print(f"expected {expected}, distinct {distinct}")
    if distinct != expected:
        # missing triples are a failure: an incomplete EuroVoc must never pass for a whole one
        found = Counter(t.predicate.value for t in triples)
        short = [p for p, n in counts.items() if found[p] < n]
        if not short:
            # nothing to download again: the endpoint changed between the counts and the download
            print(f"FAILED: {out} holds {distinct} distinct triples instead of {expected}, and no predicate is short: "
                  "the endpoint changed since predicates.csv was written. Count the predicates again, then download "
                  "from the start.", flush=True)
            return 1
        print(f"FAILED: {out} holds {distinct} distinct triples instead of {expected}. Download the incomplete "
              "predicates again, in a stable order:", flush=True)
        for p in short:
            print(f"  {p}: {found[p]} of {counts[p]}")
        print(f"fetch_eurovoc.py {dest} " + " ".join(short), flush=True)
        return 1
    return 0


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit("Usage: fetch_eurovoc.py FOLDER [PREDICATE...]")
    sys.exit(main(Path(sys.argv[1]), sys.argv[2:]))
