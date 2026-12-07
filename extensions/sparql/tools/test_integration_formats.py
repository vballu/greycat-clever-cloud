"""GreyCat-native architecture: GreyCat itself writes a query's answer in the requested format (`sparql_api::query_as`).

These tests compare each format GreyCat writes with the reference answer (JSON for results, N-Triples for a
graph), reading both back with Oxigraph (pyoxigraph), which acts as referee: a badly written format does not
read back, or does not give the same terms.
Same conditions as test_integration_loading.py: GreyCat installed in ../server/bin.
"""
import io
import urllib.error

import pyoxigraph as ox
import pytest

from test_integration_loading import greycat  # noqa: F401

GRAPH = "<urn:graph:formats>"
JSON, XML, CSV, TSV = "application/sparql-results+json", "application/sparql-results+xml", "text/csv", "text/tab-separated-values"
NTRIPLES, TURTLE, RDFXML = "application/n-triples", "text/turtle", "application/rdf+xml"

# values that each need escaping in at least one format
DATA = r'''
<http://example.org/s1> <http://example.org/ns#label> "Nantes, \"la belle\" <3 & co"@fr .
<http://example.org/s1> <http://example.org/pop> 325000 .
<http://example.org/s1> <http://example.org/note> "line 1\nline 2\tend\r" .
<http://example.org/s1> <http://example.org/empty> "" .
<http://example.org/s2> <http://example.org/ns#label> "tab\tand back\\slash" .
<http://example.org/s2> <http://example.org/link> <http://example.org/a?x=1&y=2> .
<http://example.org/s2> <http://example.org/price> 12.50 .
<http://example.org/s2> <http://example.org/when> "2026-11-15T10:00:00Z"^^<http://www.w3.org/2001/XMLSchema#dateTime> .
<http://example.org/s3> <http://example.org/2024-price> "a predicate that starts with a digit after the slash" .
<http://example.org/s3> <http://example.org/ns#é> "accentué ✓ 日本"@ja .
<http://example.org/s3> <http://example.org/control> "a\u0001b" .
_:b1 <http://example.org/link> _:b2 .
'''


@pytest.fixture(scope="module")
def data(greycat):
    greycat.call("sparql_api::update", [f"DROP SILENT GRAPH {GRAPH}", True, "f0", None, None])
    greycat.call("sparql_api::update", [f"INSERT DATA {{ GRAPH {GRAPH} {{ {DATA} }} }}", True, "f1", None, None])
    yield greycat
    greycat.call("sparql_api::update", [f"DROP GRAPH {GRAPH}", True, "f2", None, None])


def asked(greycat, query, results="", graph=""):
    """The content type and the text GreyCat returns."""
    written = greycat.call("sparql_api::query_as", [query, True, None, None, None, None, None, None, 0, 0, False, results, graph])
    kind, _, text = written.partition("\n")
    return kind, text


def solutions(text, form):
    """The solutions of an answer, read back by Oxigraph: a sorted list of variable-to-term dictionaries."""
    read = ox.parse_query_results(io.BytesIO(text.encode()), format=form)
    if isinstance(read, ox.QueryBoolean):
        return bool(read)
    names = [v.value for v in read.variables]
    return sorted((sorted((n, str(s[n])) for n in names if s[n] is not None) for s in read), key=str)


def plain(term):
    """The bare value of a term written in N-Triples, as CSV gives it."""
    if term.startswith("<"):
        return term[1:-1]
    if term.startswith("_:"):
        return term
    return ox.parse(io.BytesIO(f"<e:s> <e:p> {term} .".encode()), format=ox.RdfFormat.N_TRIPLES).__next__().object.value


SELECTS = [
    f"SELECT ?s ?p ?o {{ GRAPH {GRAPH} {{ ?s ?p ?o }} }}",
    f"SELECT ?s ?missing ?o {{ GRAPH {GRAPH} {{ ?s <http://example.org/pop> ?o }} }}",
    f"SELECT (COUNT(*) AS ?n) (SUM(?o) AS ?total) {{ GRAPH {GRAPH} {{ ?s <http://example.org/price> ?o }} }}",
    f"SELECT ?s {{ GRAPH {GRAPH} {{ ?s <http://example.org/missing> ?o }} }}",
    f"SELECT * {{ GRAPH {GRAPH} {{ ?s ?p ?o }} VALUES ?odd {{ UNDEF \"a,b\" \"c\\\"d\" }} }} LIMIT 5",
]


@pytest.mark.parametrize("query", SELECTS)
def test_xml_and_tsv_give_the_same_terms_as_json(data, query):
    kind, reference = asked(data, query, JSON)
    assert kind == JSON
    expected = solutions(reference, ox.QueryResultsFormat.JSON)
    for wanted, form in ((XML, ox.QueryResultsFormat.XML), (TSV, ox.QueryResultsFormat.TSV)):
        if wanted == XML and "\\u0001" in reference:
            # XML 1.0 cannot carry a control character: the answer is refused, and the refusal says why
            with pytest.raises(urllib.error.HTTPError) as refused:
                asked(data, query, wanted)
            assert '"message":"format: ' in refused.value.read().decode()
            # without the offending value, the document is written and faithful
            without = query.replace("?s ?p ?o }", "?s ?p ?o FILTER(?p != <http://example.org/control>) }", 1)
            kept = [row for row in expected if not any("control" in term for _, term in row)]
            assert solutions(asked(data, without, wanted)[1], form) == kept
            continue
        kind, text = asked(data, query, wanted)
        assert kind == wanted
        assert solutions(text, form) == expected, wanted


@pytest.mark.parametrize("query", SELECTS)
def test_csv_gives_the_bare_value_of_each_term(data, query):
    import csv

    _, reference = asked(data, query, JSON)
    read = ox.parse_query_results(io.BytesIO(reference.encode()), format=ox.QueryResultsFormat.JSON)
    names = [v.value for v in read.variables]
    expected = sorted([("" if s[n] is None else plain(str(s[n]))) for n in names] for s in read)
    kind, text = asked(data, query, CSV)
    assert kind == CSV and text.endswith("\r\n")
    rows = list(csv.reader(io.StringIO(text, newline="")))
    assert rows[0] == names
    assert sorted(rows[1:]) == expected


def test_a_boolean_is_written_in_every_format(data):
    for truth, query in ((True, f"ASK {{ GRAPH {GRAPH} {{ ?s ?p ?o }} }}"), (False, f"ASK {{ GRAPH {GRAPH} {{ ?s <http://example.org/missing> ?o }} }}")):
        assert solutions(asked(data, query, JSON)[1], ox.QueryResultsFormat.JSON) is truth
        assert solutions(asked(data, query, XML)[1], ox.QueryResultsFormat.XML) is truth
        assert asked(data, query, CSV)[1] == str(truth).lower() and asked(data, query, TSV)[1] == str(truth).lower()


def triples(text, form):
    def named(term):
        return "blank" if isinstance(term, ox.BlankNode) else str(term)
    return sorted((named(t.subject), str(t.predicate), named(t.object)) for t in ox.parse(io.BytesIO(text.encode()), format=form))


def test_a_graph_is_the_same_in_every_format(data):
    query = f"CONSTRUCT {{ ?s ?p ?o }} WHERE {{ GRAPH {GRAPH} {{ ?s ?p ?o }} }}"
    kind, reference = asked(data, query, graph=NTRIPLES)
    assert kind == NTRIPLES
    expected = triples(reference, ox.RdfFormat.N_TRIPLES)
    assert len(expected) == 12
    kind, turtle = asked(data, query, graph=TURTLE)
    assert kind == TURTLE and triples(turtle, ox.RdfFormat.TURTLE) == expected
    # RDF/XML cannot write a control character: the same query without it
    without = (f"CONSTRUCT {{ ?s ?p ?o }} WHERE {{ GRAPH {GRAPH} "
               f"{{ ?s ?p ?o FILTER(?p != <http://example.org/control>) }} }}")
    kind, xml = asked(data, without, graph=RDFXML)
    assert kind == RDFXML
    assert triples(xml, ox.RdfFormat.RDF_XML) == [t for t in expected if t[1] != "<http://example.org/control>"]
    # two different blank nodes stay different
    read = [t for t in ox.parse(io.BytesIO(xml.encode()), format=ox.RdfFormat.RDF_XML) if isinstance(t.subject, ox.BlankNode)]
    assert len(read) == 1 and read[0].subject != read[0].object


def test_a_format_the_engine_does_not_write_is_an_error_that_says_so(data):
    for query, results, graph in ((SELECTS[0], "", TURTLE), (SELECTS[0], "image/png", ""), (f"DESCRIBE <http://example.org/s1> FROM {GRAPH}", CSV, "")):
        with pytest.raises(urllib.error.HTTPError) as refused:
            asked(data, query, results, graph)
        assert '"message":"format: ' in refused.value.read().decode()
