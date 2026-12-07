"""Checks the query files of the examples, as the benchmark tool of the extension reads them (`BENCHMARK_QUERIES_FILE`).

The query IDs line up with the published tables of the extension's benchmark protocol: they never change.
"""

import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FILES = {"dbpedia": ROOT / "dbpedia" / "benchmark_queries.json", "eurovoc": ROOT / "eurovoc" / "benchmark_queries.json"}
# The family of long queries, a constant of the benchmark tool (LONG_FAMILY in extensions/sparql/tools/benchmark.py): the tool
# runs them only with BENCHMARK_LONG_QUERY=1, one at a time, never with the others.
LONG_FAMILY = "long"
# The families of the benchmark tool.
FAMILIES = {"subject lookup", "object lookup", "value lookup", "predicate and object lookup", "join", "filter",
            "aggregate", "sort", "path", "word search (GreyCat only)", LONG_FAMILY}
# The bridge refuses a query text over 64 KiB (BRIDGE_QUERY_TEXT_MAX_KIB).
TEXT_LIMIT = 64 * 1024
# The engine refuses a value computed by a query over TRIPLESTORE_VALUE_MAX_KIB, 1024 KiB by default.
VALUE_MAX_KIB = 1024

IDS = {
    "dbpedia": ["subject-dbpedia", "object", "exact-value", "type", "join-2", "star-3", "optional", "filter",
                "count", "grouping", "sort", "words", "long-join", "long-computation"],
    "eurovoc": ["subject-eurovoc", "children-eurovoc", "path-eurovoc"],
}


def load(name):
    return json.loads(FILES[name].read_text(encoding="utf-8"))


@pytest.mark.parametrize("name", sorted(FILES))
def test_each_file_holds_its_published_queries_in_order(name):
    assert [query["id"] for query in load(name)] == IDS[name]


def test_no_query_id_appears_in_both_files():
    """Both graphs are benchmarked on one instance: a query id names one row of the published tables."""
    assert not set(IDS["dbpedia"]) & set(IDS["eurovoc"])


def test_only_the_queries_that_answer_nothing_by_design_may_be_empty():
    """The benchmark tool refuses an empty answer, and a single row of zero counts as empty, unless the query says
    "may_be_empty": true. words: Oxigraph has no urn:greycat:words and answers no row. long-computation: no text built
    by the query matches its pattern, so it counts 0. Every other query answers rows on the full datasets (counted on
    the public endpoints of DBpedia in French and of the Publications Office)."""
    marked = sorted(query["id"] for name in FILES for query in load(name) if query.get("may_be_empty"))
    assert marked == ["long-computation", "words"]


@pytest.mark.parametrize("name", sorted(FILES))
def test_each_file_keeps_a_stable_json_layout(name):
    """A JSON array, one-space indent, characters as they are: a diff of the file stays readable."""
    text = FILES[name].read_text(encoding="utf-8")
    assert text == json.dumps(json.loads(text), ensure_ascii=False, indent=1) + "\n"


@pytest.mark.parametrize("name", sorted(FILES))
def test_each_query_is_well_formed(name):
    for query in load(name):
        assert set(query) <= {"id", "family", "text", "values", "note", "may_be_empty"}, query["id"]
        assert query.get("may_be_empty", True) is True, query["id"]
        assert query["family"] in FAMILIES and query["text"].strip(), query["id"]
        # a query with a parameter has values, and the other way round
        assert ("{x}" in query["text"]) == bool(query.get("values")), query["id"]
        upper = query["text"].upper()
        assert "LIMIT" in upper or "COUNT" in upper or "ASK" in upper, query["id"]
        assert len(query["text"].encode()) < TEXT_LIMIT, query["id"]


@pytest.mark.parametrize("name", sorted(FILES))
def test_each_parameterised_query_takes_twelve_distinct_values(name):
    """The protocol runs each query once with each of its twelve values, then 24 counted runs."""
    for query in load(name):
        if query.get("values"):
            assert len(query["values"]) == 12 == len(set(query["values"])), query["id"]


def test_the_long_queries_are_in_dbpedia_only_and_count_without_a_limit():
    assert not [query for query in load("eurovoc") if query["family"] == LONG_FAMILY]
    long = [query for query in load("dbpedia") if query["family"] == LONG_FAMILY]
    assert [query["id"] for query in long] == ["long-join", "long-computation"]
    for query in long:
        # bounded by the service timeout, not by an answer volume: a single row returned, nothing cut
        assert query["text"].startswith("SELECT (COUNT(*) AS ?n)"), query["id"]
        assert "LIMIT" not in query["text"].upper() and not query.get("values"), query["id"]
        assert query["note"].strip(), query["id"]


def test_the_long_computation_says_the_size_of_the_text_it_builds():
    """The query doubles a one-character text step by step, then searches the last one: its note states that size."""
    (query,) = [query for query in load("dbpedia") if query["id"] == "long-computation"]
    text = query["text"]
    assert 'BIND("a" AS ?t0)' in text
    steps = re.findall(r"BIND\(CONCAT\(\?t(\d+), \?t(\d+)\) AS \?t(\d+)\)", text)
    assert steps and len(steps) == text.count("BIND(CONCAT(")
    # each step doubles the one before it: ?tN+1 is ?tN twice
    assert [tuple(map(int, step)) for step in steps] == [(n, n, n + 1) for n in range(len(steps))]
    assert f"CONCAT(?t{len(steps)}, STR(?i))" in text
    size = 2 ** len(steps)
    kib = size // 1024
    assert size == kib * 1024
    assert f"{kib} KiB ({size:,} characters)" in query["note"]
    assert "KB" not in query["note"].replace("KiB", "")
    # The largest value that the query computes, the text and the widest STR(?i), stays under the limit of the engine
    # on a value computed by a query: TRIPLESTORE_VALUE_MAX_KIB, 1024 KiB by default
    # (extensions/sparql/docs/settings.md).
    widest = max(len(v) for v in re.search(r"VALUES \?i \{ ([0-9 ]+) \}", text).group(1).split())
    assert size + widest < VALUE_MAX_KIB * 1024


@pytest.mark.parametrize("name, other", [("dbpedia", "eurovoc"), ("eurovoc", "dbpedia")])
def test_each_file_reads_its_own_dataset_only(name, other):
    text = FILES[name].read_text(encoding="utf-8")
    assert other not in text.lower()
