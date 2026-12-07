import pyoxigraph as ox
import pytest

import sparql_suite

MANIFEST = """@prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix mf: <http://www.w3.org/2001/sw/DataAccess/tests/test-manifest#> .
@prefix qt: <http://www.w3.org/2001/sw/DataAccess/tests/test-query#> .
@prefix ut: <http://www.w3.org/2009/sparql/tests/test-update#> .
@prefix dawgt: <http://www.w3.org/2001/sw/DataAccess/tests/test-dawg#> .
@prefix ht: <http://www.w3.org/2011/http#> .
@prefix cnt: <http://www.w3.org/2011/content#> .
@prefix hts: <http://www.w3.org/2011/http-statusCodes#> .
@prefix : <#> .
<> rdf:type mf:Manifest ; mf:entries ( :q1 :q2 :u1 :bad :draft :proto ) .
:q1 a mf:QueryEvaluationTest ; mf:name "select" ; dawgt:approval dawgt:Approved ;
    mf:action [ qt:query <q1.rq> ; qt:data <data.ttl> ] ; mf:result <q1.srj> .
:q2 a mf:QueryEvaluationTest ; mf:name "named graph" ; dawgt:approval dawgt:Approved ;
    mf:action [ qt:query <q2.rq> ; qt:graphData <data.ttl> ] ; mf:result <q2.srj> .
:u1 a mf:UpdateEvaluationTest ; mf:name "insert" ; dawgt:approval dawgt:Approved ;
    mf:action [ ut:request <u1.ru> ; ut:data <data.ttl> ] ;
    mf:result [ ut:data <after.ttl> ; ut:graphData [ ut:graph <g.ttl> ; rdfs:label "http://example/g" ] ] .
:bad a mf:NegativeSyntaxTest11 ; mf:name "invalid" ; dawgt:approval dawgt:Approved ; mf:action <bad.rq> .
:draft a mf:QueryEvaluationTest ; mf:name "proposed" ; dawgt:approval dawgt:Proposed ;
    mf:action [ qt:query <q1.rq> ; qt:data <data.ttl> ] ; mf:result <q1.srj> .
:proto a mf:ProtocolTest ; mf:name "protocol" ; dawgt:approval dawgt:Approved ;
    ut:graphData [ ut:graph <data.ttl> ; rdfs:label "http://example/g" ] ;
    mf:action [ ht:requests ( [ ht:absolutePath "/sparql/?query=ASK%20%7B%7D" ; ht:methodName "POST" ;
        ht:body [ cnt:chars "ASK {}" ; cnt:characterEncoding "UTF-16" ] ;
        ht:headers ( [ ht:fieldName "content-type" ; ht:fieldValue "application/sparql-query" ] ) ;
        ht:resp [ mf:expectedStatus hts:StatusCode2xx , hts:StatusCode3xx ; mf:expectedBoolean true ; mf:expectedFormat "boolean" ] ] ) ] .
"""
FILES = {
    "data.ttl": "<http://example/a> <http://example/p> 1 , 2 .",
    "q1.rq": "SELECT ?o WHERE { ?s ?p ?o } ORDER BY ?o",
    "q1.srj": '{"head":{"vars":["o"]},"results":{"bindings":[{"o":{"type":"literal","value":"01",'
              '"datatype":"http://www.w3.org/2001/XMLSchema#integer"}},{"o":{"type":"literal","value":"2",'
              '"datatype":"http://www.w3.org/2001/XMLSchema#integer"}}]}}',
    "q2.rq": "ASK { GRAPH ?g { <http://example/a> ?p 2 } }",
    "q2.srj": '{"head":{},"boolean":true}',
    "u1.ru": "INSERT DATA { GRAPH <http://example/g> { <http://example/b> <http://example/p> 3 } }",
    "after.ttl": "<http://example/a> <http://example/p> 1 , 2 .",
    "g.ttl": "<http://example/b> <http://example/p> 3 .",
    "bad.rq": "SELECT WHERE",
}


@pytest.fixture
def suite(tmp_path):
    folder = tmp_path / "sparql" / "sparql11" / "aggregates"
    folder.mkdir(parents=True)
    (folder / "manifest.ttl").write_text(MANIFEST)
    for name, text in FILES.items():
        (folder / name).write_text(text)
    return tmp_path


def test_the_manifest_gives_the_tests_in_order_with_their_kind_and_theme(suite):
    tests = sparql_suite.all_tests(suite)
    assert [t["id"] for t in tests] == ["manifest.ttl#q1", "manifest.ttl#q2", "manifest.ttl#u1", "manifest.ttl#bad",
                                        "manifest.ttl#draft", "manifest.ttl#proto"]
    assert [t["kind"] for t in tests] == ["query", "query", "update", "negative_syntax", "query", "protocol"]
    assert {(t["suite"], t["theme"]) for t in tests} == {("sparql11", "aggregates")}
    assert [t["approved"] for t in tests] == [True, True, True, True, False, True]
    assert str(tests[2]["result_graphs"][0][1]) == "http://example/g"


def test_every_kind_of_test_runs_against_the_reference(suite):
    target = sparql_suite.Reference()
    assert [sparql_suite.run(t, target)[0] for t in sparql_suite.all_tests(suite)] == [
        "passed", "passed", "passed", "passed", "skipped", "out of scope"]


def test_a_wrong_answer_and_a_wrong_final_state_fail(suite):
    folder = suite / "sparql" / "sparql11" / "aggregates"
    (folder / "q2.srj").write_text('{"head":{},"boolean":false}')
    (folder / "g.ttl").write_text("<http://example/b> <http://example/p> 4 .")
    results = [sparql_suite.run(t, sparql_suite.Reference()) for t in sparql_suite.all_tests(suite)]
    assert results[1] == ("failed", "different response")
    assert results[2] == ("failed", "different final state")


def test_the_report_writes_one_line_per_test_and_a_summary(suite, tmp_path):
    summary = sparql_suite.report(sparql_suite.all_tests(suite), sparql_suite.Reference(), tmp_path / "out")
    assert dict(summary[("sparql11", "aggregates")]) == {"passed": 4, "skipped": 1, "out of scope": 1}
    assert len((tmp_path / "out" / "sparql_reference-oxigraph.csv").read_text().splitlines()) == 7
    summary_text = (tmp_path / "out" / "sparql_reference-oxigraph_summary.csv").read_text()
    assert summary_text.startswith("suite,theme,passed,failed,skipped,out of scope")
    assert "sparql11,aggregates,4,0,1,1" in summary_text


def test_numbers_are_compared_by_value_and_blank_nodes_without_their_label():
    xsd = "http://www.w3.org/2001/XMLSchema#"
    double = ox.NamedNode(xsd + "double")
    assert sparql_suite.term(ox.Literal("3.21E4", datatype=double)) == sparql_suite.term(ox.Literal("32100", datatype=double))
    assert sparql_suite.term(ox.Literal("01", datatype=ox.NamedNode(xsd + "integer"))) == f'"1"^^<{xsd}integer>'
    assert sparql_suite.term(ox.Literal("2.50", datatype=ox.NamedNode(xsd + "decimal"))) == f'"2.5"^^<{xsd}decimal>'
    assert sparql_suite.term(ox.Literal("abc", datatype=ox.NamedNode(xsd + "integer"))) == f'"abc"^^<{xsd}integer>'
    assert sparql_suite.term(ox.BlankNode("x")) == sparql_suite.term(ox.BlankNode("y")) == "_:b"
    assert sparql_suite.term(ox.Literal("chat", language="fr")) == '"chat"@fr'


def test_solutions_are_compared_without_order_unless_asked():
    one, two = frozenset({("o", "1")}), frozenset({("o", "2")})
    assert sparql_suite.same(("solutions", ["o"], [one, two]), ("solutions", ["o"], [two, one]))
    assert not sparql_suite.same(("solutions", ["o"], [one, two]), ("solutions", ["o"], [two, one]), ordered=True)
    assert not sparql_suite.same(("solutions", ["o"], [one, one]), ("solutions", ["o"], [one]))
    assert not sparql_suite.same(("solutions", ["o"], [one]), ("solutions", ["x"], [one]))
    assert not sparql_suite.same(("bool", True), ("solutions", ["o"], []))


def test_graphs_equal_up_to_blank_node_labels_are_the_same():
    def quads(label):
        n = ox.BlankNode(label)
        return [ox.Quad(n, ox.NamedNode("http://example.org/p"), ox.Literal("x")), ox.Quad(ox.NamedNode("http://example.org/s"), ox.NamedNode("http://example.org/q"), n)]
    assert sparql_suite.canonical(quads("a")) == sparql_suite.canonical(quads("b"))
    assert sparql_suite.canonical(quads("a")) != sparql_suite.canonical(quads("a")[:1])


def test_an_expected_answer_in_rdf_keeps_the_order_of_its_index(tmp_path):
    (tmp_path / "r.ttl").write_text("""@prefix rs: <http://www.w3.org/2001/sw/DataAccess/tests/result-set#> .
[] a rs:ResultSet ; rs:resultVariable "o" ;
   rs:solution [ rs:index 2 ; rs:binding [ rs:variable "o" ; rs:value "b" ] ] ;
   rs:solution [ rs:index 1 ; rs:binding [ rs:variable "o" ; rs:value 01 ] ] .""")
    assert sparql_suite.expected(tmp_path / "r.ttl", False) == (
        "solutions", ["o"], [frozenset({("o", '"1"^^<http://www.w3.org/2001/XMLSchema#integer>')}), frozenset({("o", '"b"')})])
    (tmp_path / "ask.ttl").write_text("""@prefix rs: <http://www.w3.org/2001/sw/DataAccess/tests/result-set#> .
[] a rs:ResultSet ; rs:boolean true .""")
    assert sparql_suite.expected(tmp_path / "ask.ttl", False) == ("bool", True)


def test_an_answer_in_csv_is_compared_on_the_text_the_target_writes(suite):
    folder = suite / "sparql" / "sparql11" / "aggregates"
    (folder / "q1.srj").rename(folder / "q1.csv")
    (folder / "q1.csv").write_text("o\r\n1\r\n2\r\n")
    (folder / "manifest.ttl").write_text(MANIFEST.replace("q1.srj", "q1.csv"))
    assert sparql_suite.run(sparql_suite.all_tests(suite)[0], sparql_suite.Reference()) == ("passed", "")
    (folder / "q1.csv").write_text("o\r\n1\r\n3\r\n")
    assert sparql_suite.run(sparql_suite.all_tests(suite)[0], sparql_suite.Reference())[0] == "failed"
    assert sparql_suite.csv_solutions("s,o\r\n_:x,chat\r\nhttp://example.org/t,\r\n") == (
        "solutions", ["o", "s"], [frozenset({("s", "_:b"), ("o", "chat")}), frozenset({("s", "http://example.org/t")})])


def test_query_forms_and_skips(suite):
    assert sparql_suite.is_graph_form("PREFIX : <http://select/> CONSTRUCT { ?s ?p ?o } WHERE { ?s ?p ?o }")
    assert not sparql_suite.is_graph_form("# CONSTRUCT\nSELECT * { ?s ?p ?o }")
    test = sparql_suite.all_tests(suite)[0]
    (sparql_suite.path_of(test["query"])).write_text("SELECT * FROM <absent.ttl> { ?s ?p ?o }")
    assert sparql_suite.run(test, sparql_suite.Reference())[0] == "skipped"


def test_a_query_that_names_its_data_with_from_gets_these_files_loaded(suite):
    folder = suite / "sparql" / "sparql11" / "aggregates"
    (folder / "other.ttl").write_text("<http://example/b> <http://example/p> 3 .")
    (folder / "q1.rq").write_text("SELECT ?o FROM <other.ttl> WHERE { ?s ?p ?o }")
    (folder / "q1.srj").write_text('{"head":{"vars":["o"]},"results":{"bindings":[{"o":{"type":"literal","value":"3",'
                                   '"datatype":"http://www.w3.org/2001/XMLSchema#integer"}}]}}')
    assert sparql_suite.run(sparql_suite.all_tests(suite)[0], sparql_suite.Reference()) == ("passed", "")


class FakeEndpoint(sparql_suite.Reference):
    """A reference target that also answers the HTTP requests of a protocol test, with canned responses."""
    def __init__(self, answers):
        super().__init__()
        self.answers, self.sent = list(answers), []

    def http(self, method, path, headers, body):
        self.sent.append((method, path, headers, body))
        return self.answers.pop(0)


def test_a_protocol_test_sends_its_requests_and_checks_status_format_and_boolean(suite):
    test = sparql_suite.all_tests(suite)[5]
    request = test["requests"][0]
    assert (request["method"], request["path"], request["statuses"], request["boolean"], request["format"]) == (
        "POST", "/sparql/?query=ASK%20%7B%7D", {"2", "3"}, True, "boolean")
    assert request["headers"] == {"content-type": "application/sparql-query"} and request["body"] == "ASK {}".encode("UTF-16")
    assert str(test["graphs"][0][1]) == "http://example/g"
    yes = (200, "application/sparql-results+json; charset=utf-8", b'{"head":{},"boolean":true}')
    target = FakeEndpoint([yes])
    assert sparql_suite.run(test, target) == ("passed", "")
    assert target.sent[0][:2] == ("POST", "/sparql/?query=ASK%20%7B%7D")
    assert sparql_suite.run(test, FakeEndpoint([(400, "text/plain", b"")]))[1] == "request 1: status 400, expected 2, 3"
    assert sparql_suite.run(test, FakeEndpoint([(200, "text/csv", b"")]))[1] == "request 1: response type text/csv, expected boolean"
    assert sparql_suite.run(test, FakeEndpoint([(200, yes[1], b'{"head":{},"boolean":false}')]))[1] == "request 1: different response"
    # a target that is not an endpoint does not run these tests
    assert sparql_suite.run(test, sparql_suite.Reference())[0] == "out of scope"


def test_a_status_is_expected_by_its_code_or_by_its_class():
    from rdflib import URIRef
    hts = "http://www.w3.org/2011/http-statusCodes#"
    assert sparql_suite.status_of(URIRef(hts + "Created")) == "201"
    assert sparql_suite.status_of(URIRef(hts + "StatusCode4xx")) == "4"


def test_a_graph_store_test_compares_the_graph_it_gets_back(suite):
    test = sparql_suite.all_tests(suite)[5]
    test["requests"][0].update(statuses={"200"}, boolean=None, format=None, graph_type="text/turtle",
                               graph="[] <http://example.org/p> \"x\" .")
    same = (200, "application/n-triples", b'_:n <http://example.org/p> "x" .\n')
    assert sparql_suite.run(test, FakeEndpoint([same])) == ("passed", "")
    other = (200, "application/n-triples", b'_:n <http://example.org/p> "y" .\n')
    assert sparql_suite.run(test, FakeEndpoint([other]))[1] == "request 1: different graph returned"
    assert sparql_suite.run(test, FakeEndpoint([(201, "text/plain", b"")]))[1] == "request 1: status 201, expected 200"
    # a graph identified by the request's address, or created by POST, runs like the others
    test["requires"] = {"DirectGraphIdentification", "POSTGraphCreation"}
    assert sparql_suite.run(test, FakeEndpoint([same])) == ("passed", "")
    # the address of a created graph, returned in Location, replaces $LOCATION$ in the next request
    test["requests"] = [dict(test["requests"][0], path="/gsp"), dict(test["requests"][0], path="/gsp?graph=$LOCATION$")]
    target = FakeEndpoint([same, same])
    target.last_location = "http://bridge/store/g1"
    assert sparql_suite.run(test, target) == ("passed", "")
    assert target.sent[1][1] == "/gsp?graph=http%3A%2F%2Fbridge%2Fstore%2Fg1"
    # a multipart upload runs as well
    test["requests"][0]["headers"] = {"content-type": "multipart/form-data; boundary=x"}
    assert sparql_suite.run(test, FakeEndpoint([same, same])) == ("passed", "")


def test_service_description_tests_read_what_the_endpoint_says_about_itself():
    turtle = b"""@prefix sd: <http://www.w3.org/ns/sparql-service-description#> .
[] a sd:Service ; sd:endpoint <http://bridge/sparql> ; sd:supportedLanguage sd:SPARQL11Query ;
   sd:defaultDataset [ a sd:Dataset ; sd:namedGraph [ a sd:NamedGraph ; sd:name <http://example.org/g> ] ] ."""

    def run(name, body=turtle, url="http://bridge/sparql"):
        target = FakeEndpoint([(200, "text/turtle", body)])
        target.sparql_url = url
        test = {"id": f"manifest#{name}", "kind": "out_of_scope", "theme": "service-description", "approved": True}
        return sparql_suite.run(test, target)

    assert run("returns-rdf") == ("passed", "")
    assert run("has-endpoint-triple") == ("passed", "")
    assert run("has-endpoint-triple", url="http://other/sparql")[0] == "failed"
    assert run("conforms-to-schema") == ("passed", "")
    assert run("conforms-to-schema", turtle.replace(b"sd:SPARQL11Query", b"sd:Unknown"))[1] == "supported language unknown or missing"
    assert run("returns-rdf", b"")[1] == "empty description"
    # a target that is not an endpoint does not run these tests
    assert sparql_suite.run({"id": "manifest#returns-rdf", "kind": "out_of_scope", "theme": "service-description", "approved": True},
                            sparql_suite.Reference())[0] == "out of scope"


def test_a_file_named_by_the_manifest_and_by_from_is_loaded_once(suite):
    """The W3C case dataset-11: the file is given by qt:graphData, then named by FROM and by FROM NAMED. Loaded
    three times, its blank node would give three triples."""
    folder = suite / "sparql" / "sparql11" / "aggregates"
    (folder / "data.ttl").write_text("_:x <http://example/p> 1 .")
    (folder / "q2.rq").write_text("SELECT ?o FROM <data.ttl> FROM NAMED <data.ttl> WHERE { { ?s ?p ?o } UNION { GRAPH ?g { ?s ?p ?o } } }")
    one = '{"o":{"type":"literal","value":"1","datatype":"http://www.w3.org/2001/XMLSchema#integer"}}'
    (folder / "q2.srj").write_text('{"head":{"vars":["o"]},"results":{"bindings":[' + one + "," + one + "]}}")
    assert sparql_suite.run(sparql_suite.all_tests(suite)[1], sparql_suite.Reference()) == ("passed", "")


def test_the_bridge_target_loads_a_trig_file_into_the_graphs_it_names(tmp_path):
    """The W3C case graph-from-named-1: the data is a TriG file."""
    data = tmp_path / "data.trig"
    data.write_text("<http://example/a> <http://example/p> 1 . GRAPH <http://example/g1> { _:x <http://example/p> 2 }")
    target = sparql_suite.OxigraphBridge.__new__(sparql_suite.OxigraphBridge)
    target.loads, sent = 0, []
    target.call = lambda function, *arguments: sent.append((function, *arguments)) or {"errors": 0}
    target.load(data)
    assert sorted(sent) == [
        ("load_api::ingest", "<http://example/g1>", ['_:f1xx <http://example/p> "2"^^<http://www.w3.org/2001/XMLSchema#integer> .']),
        ("load_api::ingest", "default", ['<http://example/a> <http://example/p> "1"^^<http://www.w3.org/2001/XMLSchema#integer> .']),
    ]


def test_only_an_order_by_of_the_query_itself_fixes_the_order_of_the_answer():
    """The W3C case sq16: ORDER BY in a subquery, itself inside GRAPH. The order across graphs is free, so the
    answer is compared without order."""
    assert sparql_suite.is_ordered("SELECT ?s { ?s ?p ?o } ORDER BY ?s")
    assert sparql_suite.is_ordered("SELECT ?s { { SELECT ?s { ?s ?p ?o } ORDER BY ?s } } order  by DESC(?s) LIMIT 2")
    assert not sparql_suite.is_ordered("SELECT ?s { GRAPH ?g { SELECT ?s { ?s ?p ?o } ORDER BY ?s LIMIT 2 } }")
    assert not sparql_suite.is_ordered('SELECT ?s { ?s <http://example.org/{ORDER BY> "} ORDER BY" } # ORDER BY\n')
    assert sparql_suite.is_ordered("CONSTRUCT { ?s ?p ?o } WHERE { ?s ?p ?o } ORDER BY ?s LIMIT 1")


def test_only_the_declared_endpoints_are_rewritten_outside_strings_and_comments():
    addresses = {"http://example1.org/sparql": "http://127.0.0.1:4001/sparql", "http://example2.org/sparql": "http://127.0.0.1:4002/sparql"}
    text = ("PREFIX ex: <http://example1.org/> # SERVICE <http://example1.org/sparql>\n"
            "SELECT * { ?s ex:p \"<http://example1.org/sparql>\" . ?s ex:q '''<http://example2.org/sparql>'''\n"
            "SERVICE <http://example1.org/sparql> { ?s ?p ?o OPTIONAL { SERVICE SILENT <http://invalid.endpoint.org/sparql> { ?s ?p2 ?o2 } } }\n"
            "SERVICE <http://example2.org/sparql> { ?s ?p3 ?o3 FILTER(?o3<3) } FILTER(?o <http://example1.org/sparql/x>) }")
    assert sparql_suite.rewritten_endpoints(text, addresses) == (
        "PREFIX ex: <http://example1.org/> # SERVICE <http://example1.org/sparql>\n"
        "SELECT * { ?s ex:p \"<http://example1.org/sparql>\" . ?s ex:q '''<http://example2.org/sparql>'''\n"
        "SERVICE <http://127.0.0.1:4001/sparql> { ?s ?p ?o OPTIONAL { SERVICE SILENT <http://invalid.endpoint.org/sparql> { ?s ?p2 ?o2 } } }\n"
        "SERVICE <http://127.0.0.1:4002/sparql> { ?s ?p3 ?o3 FILTER(?o3<3) } FILTER(?o <http://example1.org/sparql/x>) }")
    # a string holding an escaped quote, or a truncated IRI, does not make anything be rewritten wrongly
    assert sparql_suite.rewritten_endpoints('SELECT * { ?s ?p "a\\" <http://example1.org/sparql>" }', addresses).count("example1") == 1
    assert sparql_suite.rewritten_endpoints("SELECT * { FILTER(?a < <http://example1.org/sparql>) }", addresses).endswith(
        "<http://127.0.0.1:4001/sparql>) }")
    assert sparql_suite.rewritten_endpoints("ASK { <http://example1.org/sparql", addresses) == "ASK { <http://example1.org/sparql"


SERVICE_MANIFEST = """@prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> .
@prefix mf: <http://www.w3.org/2001/sw/DataAccess/tests/test-manifest#> .
@prefix qt: <http://www.w3.org/2001/sw/DataAccess/tests/test-query#> .
@prefix dawgt: <http://www.w3.org/2001/sw/DataAccess/tests/test-dawg#> .
@prefix : <#> .
<> rdf:type mf:Manifest ; mf:entries ( :service1 :service7 ) .
:service1 a mf:QueryEvaluationTest ; mf:name "federated" ; dawgt:approval dawgt:Approved ;
    mf:action [ qt:query <s1.rq> ; qt:data <local.ttl> ;
                qt:serviceData [ qt:endpoint <http://example2.org/sparql> ; qt:data <e2.ttl> ] ;
                qt:serviceData [ qt:endpoint <http://example1.org/sparql> ; qt:data <e1.ttl> ] ] ;
    mf:result <s1.srj> .
:service7 a mf:QueryEvaluationTest ; mf:name "silent" ; dawgt:approval dawgt:Approved ;
    mf:action [ qt:query <s7.rq> ; qt:data <local.ttl> ] ; mf:result <s7.srj> .
"""


class Remote(sparql_suite.Reference):
    """A test remote instance: its address, and what was loaded into it."""
    def __init__(self, url):
        super().__init__()
        self.sparql_url, self.files = url, []

    def reset(self):
        super().reset()
        self.files = []

    def load(self, path, graph=None):
        super().load(path, graph)
        self.files.append(path.name)


class Federated(sparql_suite.Reference):
    """A test target that resolves the SERVICE blocks itself: each one is replaced by the query asked of the instance
    whose address it bears. It keeps the text it received."""
    def __init__(self, remotes):
        super().__init__()
        self.remotes, self.texts = remotes, []

    def query(self, text, base):
        self.texts.append(text)
        for remote in self.remotes:
            for answer in remote.store.query("SELECT ?s ?o2 { ?s <http://example.org/q> ?o2 }"):
                self.store.add(ox.Quad(answer["s"], ox.NamedNode("http://example.org/q"), answer["o2"]))
        return super().query(sparql_suite.re.sub(r"SERVICE\s+(SILENT\s+)?<[^>]*>", "", text), base)


@pytest.fixture
def service_suite(tmp_path):
    folder = tmp_path / "sparql" / "sparql11" / "service"
    folder.mkdir(parents=True)
    (folder / "manifest.ttl").write_text(SERVICE_MANIFEST)
    files = {"local.ttl": "<http://example.org/a> <http://example.org/p> 1 .", "e1.ttl": "<http://example.org/a> <http://example.org/q> 2 .", "e2.ttl": "<http://example.org/b> <http://example.org/r> 3 .",
             "s1.rq": "SELECT ?s ?o2 { ?s <http://example.org/p> ?o . SERVICE <http://example1.org/sparql> { ?s <http://example.org/q> ?o2 } }",
             "s1.srj": '{"head":{"vars":["s","o2"]},"results":{"bindings":[{"s":{"type":"uri","value":"http://example.org/a"},'
                       '"o2":{"type":"literal","value":"2","datatype":"http://www.w3.org/2001/XMLSchema#integer"}}]}}',
             "s7.rq": "SELECT DISTINCT ?s { ?s <http://example.org/p> ?o . SERVICE SILENT <http://invalid.endpoint.org/sparql> { ?s ?p ?x } }",
             "s7.srj": '{"head":{"vars":["s"]},"results":{"bindings":[{"s":{"type":"uri","value":"http://example.org/a"}}]}}'}
    for name, text in files.items():
        (folder / name).write_text(text)
    return tmp_path


def test_a_federated_test_gets_one_loaded_remote_per_endpoint_and_its_address_rewritten(service_suite):
    one, seven = sparql_suite.all_tests(service_suite)
    assert [e for e, _ in one["endpoints"]] == ["http://example1.org/sparql", "http://example2.org/sparql"] and one["service"]
    assert seven["endpoints"] == [] and not seven["service"]
    # without a remote instance, the federated test is skipped, as in the ordinary suite
    assert sparql_suite.run(one, sparql_suite.Reference())[0] == "skipped"
    remotes = [Remote("http://127.0.0.1:4001/sparql"), Remote("http://127.0.0.1:4002/sparql")]
    remotes[1].files = ["leftover.ttl"]
    target = Federated(remotes)
    assert sparql_suite.run(one, target) == ("passed", "")
    # each declared address goes to its own instance, emptied and then loaded with its own data only
    assert [r.files for r in remotes] == [["e1.ttl"], ["e2.ttl"]]
    assert "SERVICE <http://127.0.0.1:4001/sparql>" in target.texts[-1] and "example1" not in target.texts[-1]
    # the W3C's unreachable address is never rewritten: the target must reject it itself
    assert sparql_suite.run(seven, target) == ("passed", "")
    assert "<http://invalid.endpoint.org/sparql>" in target.texts[-1]
    # more endpoints than instances: skipped, with the reason
    assert sparql_suite.run(one, Federated(remotes[:1])) == ("skipped", "federated query: 2 remote endpoints, 1 instances")


def test_the_remote_instances_come_from_the_settings(monkeypatch):
    made = []
    monkeypatch.setattr(sparql_suite, "OxigraphBridge", lambda *arguments: made.append(arguments) or arguments)
    settings = {"CONFORMANCE_REMOTE_URLS": "http://d1/sparql, http://d2/sparql", "CONFORMANCE_REMOTE_GREYCAT_URLS": "http://g1,http://g2",
                "GREYCAT_USER": "automate", "GREYCAT_PASSWORD": "x"}
    assert sparql_suite.remote_instances(settings) == [("http://d1/sparql", "http://g1", "automate", "x"),
                                                       ("http://d2/sparql", "http://g2", "automate", "x")]
    assert sparql_suite.remote_instances({**settings, "CONFORMANCE_REMOTE_GREYCAT_USER": "other",
                                          "CONFORMANCE_REMOTE_GREYCAT_PASSWORD": "y"})[0][2:] == ("other", "y")
    for wrong in ({**settings, "CONFORMANCE_REMOTE_GREYCAT_URLS": "http://g1"}, {**settings, "CONFORMANCE_REMOTE_URLS": ""}):
        with pytest.raises(SystemExit):
            sparql_suite.remote_instances(wrong)


def test_a_federated_query_rejected_by_the_bridge_was_parsed_not_malformed():
    """A rejected federated query (federation off, address not listed) answers 400, but its syntax was parsed.
    Only a malformed query fails a syntax test. The texts below are the bridge's own refusals."""
    assert sparql_suite.federation_refused(
        "federated query refused: federation is switched off on this bridge (BRIDGE_FEDERATION). A SERVICE SILENT block is silenced here.")
    assert sparql_suite.federation_refused(
        "query refused by the engine: HTTP 400 execution: SERVICE is not supported by this engine: GreyCat cannot ask <x>")
    assert not sparql_suite.federation_refused("malformed query: expected '}'")


def test_a_missing_graph_is_an_update_that_was_parsed():
    """A missing graph answers 400 in the GreyCat-native architecture; the update's syntax was parsed. The texts
    below are the bridge's own refusals."""
    said = ("update refused by the engine: malformed or impossible update: sparql_api::update : HTTP 400 graph "
            "<file:///x/graph> does not exist")
    assert sparql_suite.graph_refused(said)
    assert sparql_suite.graph_refused("HTTP 400 graph <urn:g> already exists")
    assert not sparql_suite.graph_refused(
        "update refused by the engine: malformed or impossible update: sparql_api::update : HTTP 400 expected '}' at 12")


# ---------------------------------------------------------------- a bridge that requires an account

class AccountBridge:
    """A small test bridge, on a random port, that requires a Basic account. With the right account, it answers
    true to any query. Without it, it answers 401. It keeps the Authorization header of every request received."""
    def __init__(self, user, password):
        import base64
        import http.server
        import threading
        wanted = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()
        received = self.received = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                received.append(self.headers.get("Authorization"))
                ok = self.headers.get("Authorization") == wanted
                body = b'{"head":{},"boolean":true}' if ok else b"identity rejected"
                self.send_response(200 if ok else 401)
                self.send_header("Content-Type", "application/sparql-results+json" if ok else "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *arguments):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/sparql"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def fake_greycat(self, url, arguments, token=None):
    """A test GreyCat: login returns a token, the graph list is empty, every load succeeds."""
    return {"runtime::Identity::login": "token", "sparql_api::graphs": []}.get(url.rsplit("/", 1)[-1], {"errors": 0})


@pytest.fixture
def account(monkeypatch):
    import secrets
    for name in ("CONFORMANCE_BRIDGE_USER", "CONFORMANCE_BRIDGE_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(sparql_suite.OxigraphBridge, "post", fake_greycat)
    user, password = "suite-reader", "test-" + secrets.token_urlsafe(16)
    bridge = AccountBridge(user, password)
    yield bridge, user, password
    bridge.close()


def test_without_the_account_settings_a_bridge_that_requires_one_fails_with_401(account, suite):
    bridge, _, _ = account
    target = sparql_suite.OxigraphBridge(bridge.url, "http://greycat", "automate", "x")
    tests = sparql_suite.all_tests(suite)
    status, detail = sparql_suite.run(tests[1], target)
    assert status == "failed" and "HTTP 401" in detail
    assert sparql_suite.run(tests[5], target) == ("failed", "request 1: status 401, expected 2, 3")
    # without the account settings, no header is sent
    assert bridge.received == [None, None]


def test_with_the_account_settings_every_request_to_the_bridge_carries_it(account, suite, monkeypatch):
    bridge, user, password = account
    monkeypatch.setenv("CONFORMANCE_BRIDGE_USER", user)
    monkeypatch.setenv("CONFORMANCE_BRIDGE_PASSWORD", password)
    target = sparql_suite.OxigraphBridge(bridge.url, "http://greycat", "automate", "x")
    tests = sparql_suite.all_tests(suite)
    # through the endpoint (ask) and through a raw HTTP request (http, protocol tests)
    assert sparql_suite.run(tests[1], target) == ("passed", "")
    assert sparql_suite.run(tests[5], target) == ("passed", "")
    assert len(bridge.received) == 2 and all(h and h.startswith("Basic ") for h in bridge.received)
    # the GreyCat account used for loading stays separate: the GreyCat login has not changed
    assert target.token == "token"


def test_the_remote_instances_get_the_same_bridge_account_and_keep_their_own_greycat_account(account, monkeypatch):
    bridge, user, password = account
    monkeypatch.setenv("CONFORMANCE_BRIDGE_USER", user)
    monkeypatch.setenv("CONFORMANCE_BRIDGE_PASSWORD", password)
    logins = []
    monkeypatch.setattr(sparql_suite.OxigraphBridge, "post", lambda self, url, arguments, token=None: logins.append(arguments) or "token")
    target = sparql_suite.OxigraphBridge(bridge.url, "http://greycat", "automate", "x")
    remotes = sparql_suite.remote_instances({"CONFORMANCE_REMOTE_URLS": bridge.url, "CONFORMANCE_REMOTE_GREYCAT_URLS": "http://g1",
                                             "CONFORMANCE_REMOTE_GREYCAT_USER": "remote", "CONFORMANCE_REMOTE_GREYCAT_PASSWORD": "y",
                                             "GREYCAT_USER": "automate", "GREYCAT_PASSWORD": "x"})
    assert remotes[0].authorization == target.authorization
    assert logins == [["automate", "x"], ["remote", "y"]]


def test_a_single_account_setting_stops_the_suite_without_showing_the_password(account, suite, tmp_path, monkeypatch):
    bridge, user, password = account
    monkeypatch.setenv("CONFORMANCE_ENDPOINT_URL", bridge.url)
    monkeypatch.setenv("GREYCAT_URL", "http://greycat")
    monkeypatch.setenv("GREYCAT_USER", "automate")
    monkeypatch.setenv("GREYCAT_PASSWORD", "x")
    monkeypatch.setenv("CONFORMANCE_BRIDGE_PASSWORD", password)
    with pytest.raises(SystemExit) as stop:
        sparql_suite.main([str(suite), str(tmp_path / "out"), "bridge"])
    assert "CONFORMANCE_BRIDGE_USER is missing" in str(stop.value) and password not in str(stop.value)
    # the same stop for the reference target, and from the target itself
    with pytest.raises(SystemExit):
        sparql_suite.main([str(suite), str(tmp_path / "out"), "reference"])
    monkeypatch.delenv("CONFORMANCE_BRIDGE_PASSWORD")
    monkeypatch.setenv("CONFORMANCE_BRIDGE_USER", user)
    with pytest.raises(SystemExit) as stop:
        sparql_suite.OxigraphBridge(bridge.url, "http://greycat", "automate", "x")
    assert "CONFORMANCE_BRIDGE_PASSWORD is missing" in str(stop.value)
    assert bridge.received == [] and not (tmp_path / "out").exists()


def test_the_bridge_password_appears_in_no_output(account, suite, tmp_path, monkeypatch, capsys, caplog):
    """Neither in what the suite prints, nor in its reports, nor in a failure message, nor in an exception: neither
    in plain text nor in the encoded header."""
    import base64
    import logging
    caplog.set_level(logging.DEBUG)
    bridge, user, password = account
    encoded = base64.b64encode(f"{user}:{password}".encode()).decode()
    monkeypatch.setenv("CONFORMANCE_ENDPOINT_URL", bridge.url)
    monkeypatch.setenv("GREYCAT_URL", "http://greycat")
    monkeypatch.setenv("GREYCAT_USER", "automate")
    monkeypatch.setenv("GREYCAT_PASSWORD", "x")
    monkeypatch.setenv("CONFORMANCE_BRIDGE_USER", user)
    seen = []
    for given in (password, password + "-wrong"):  # the right account, then a rejected one (401)
        monkeypatch.setenv("CONFORMANCE_BRIDGE_PASSWORD", given)
        out = tmp_path / given[-4:]
        sparql_suite.main([str(suite), str(out), "bridge"])
        monkeypatch.setenv("CONFORMANCE_FILTER", "q2")
        sparql_suite.main([str(suite), str(out), "bridge"])
        monkeypatch.delenv("CONFORMANCE_FILTER")
        seen += [f.read_text() for f in out.iterdir()]
        target = sparql_suite.OxigraphBridge(bridge.url, "http://greycat", "automate", "x")
        try:
            target.answered("ASK {}", "urn:w3c-conformance:", "application/sparql-results+json")
        except ValueError as e:
            import traceback
            seen.append("".join(traceback.format_exception(e)))
        seen += [repr(target), str(vars(target).keys())]
    statuses = "".join(seen)
    assert "passed" in statuses and "HTTP 401" in statuses
    captured = capsys.readouterr()
    everything = "\n".join([*seen, captured.out, captured.err, caplog.text])
    for value in (password, encoded):
        assert value not in everything


# ---------------------------------------------------------------- the identity of each remote source

D1, D2 = "http://127.0.0.1:4001/sparql", "http://127.0.0.1:4002/sparql"


def test_the_called_endpoints_are_the_service_blocks_the_target_itself_calls():
    """As the bridge counts them (federation.rs, `services`): outside any other SERVICE block, outside EXISTS, with
    no variable."""
    called = sparql_suite.called_endpoints
    # service01, service07: one block in the query, SILENT or not
    assert called(f"SELECT * {{ ?s ?p ?o . SERVICE <{D1}> {{ ?s ?p2 ?o2 }} }}") == [D1]
    assert called(f"SELECT * {{ ?s ?p ?o . service silent <{D1}> {{ ?s ?p2 ?o2 }} }}") == [D1]
    # service02: the second block, inside OPTIONAL, is called by the target
    assert called(f"SELECT * {{ SERVICE <{D1}> {{ ?s ?p ?o }} OPTIONAL {{ SERVICE <{D2}> {{ ?s ?p2 ?o2 }} }} }}") == [D1, D2]
    # service03: the block for D2 is inside the block for D1, so instance 1 would call it
    assert called(f"SELECT * {{ SERVICE <{D1}> {{ ?s ?p ?o OPTIONAL {{ SERVICE <{D2}> {{ ?s ?p2 ?o2 }} }} }} }}") == [D1]
    # service05: SERVICE ?variable calls no given address
    assert called("SELECT * { ?p <http://example.org/end> ?service . SERVICE ?service { ?x ?y ?z } }") == []
    # a block inside EXISTS or NOT EXISTS is not counted by the bridge, which rejects it
    assert called(f"SELECT * {{ ?s ?p ?o FILTER NOT EXISTS {{ SERVICE <{D1}> {{ ?s ?p ?o }} }} }}") == []
    assert called(f"SELECT * {{ ?s ?p ?o FILTER EXISTS {{ ?s ?p ?o }} SERVICE <{D2}> {{ ?s ?q ?o }} }}") == [D2]
    # neither a comment, nor a string, nor a prefixed name or a variable spelt "service"
    assert called(f"# SERVICE <{D1}> {{ }}\nSELECT * {{ ?s ?p \"SERVICE <{D1}> {{ }}\" . ?s :service <{D2}> . ?service ?q <{D2}> }}") == []
    # a query with no block, and the BASE preamble the suite adds
    assert called(f"BASE <{D1}>\nASK {{ ?s ?p <{D1}> }}") == []


def test_the_suite_sends_a_line_only_for_the_sources_the_query_calls_and_that_have_an_identity():
    identities = {D1: "Basic YTpi", D2: "Bearer t0k3n"}
    two = f"SELECT * {{ SERVICE <{D1}> {{ ?s ?p ?o }} OPTIONAL {{ SERVICE <{D2}> {{ ?s ?q ?r }} }} SERVICE <{D1}> {{ ?s ?p ?x }} }}"
    # exact form: the address, a space, the full value of the Authorization header; a single line per address
    assert sparql_suite.service_lines(two, identities) == [f"{D1} Basic YTpi", f"{D2} Bearer t0k3n"]
    assert sparql_suite.service_lines(f"SELECT * {{ SERVICE <{D2}> {{ ?s ?p ?o }} }}", identities) == [f"{D2} Bearer t0k3n"]
    # a source with no identity is public: no line
    assert sparql_suite.service_lines(two, {D2: "Bearer t0k3n"}) == [f"{D2} Bearer t0k3n"]
    assert sparql_suite.service_lines(two, {}) == [] and sparql_suite.service_lines(two, None) == []
    # the nested block, the W3C's invalid address, a query with no block: no line
    assert sparql_suite.service_lines(f"SELECT * {{ SERVICE <{D1}> {{ SERVICE <{D2}> {{ ?s ?p ?o }} }} }}", identities) == [f"{D1} Basic YTpi"]
    assert sparql_suite.service_lines("SELECT * { SERVICE SILENT <http://invalid.endpoint.org/sparql> { ?s ?p ?o } }", identities) == []
    assert sparql_suite.service_lines(f"ASK {{ ?s ?p <{D1}> }}", identities) == []


def test_the_identity_of_each_source_comes_from_its_own_settings():
    import base64
    urls = {"CONFORMANCE_REMOTE_URLS": f"{D1},{D2}"}
    assert sparql_suite.source_identities(urls) == {}
    basic = sparql_suite.source_identities({**urls, "CONFORMANCE_SOURCE_1_USER": "bob", "CONFORMANCE_SOURCE_1_PASSWORD": "pw of B"})
    assert basic == {D1: "Basic " + base64.b64encode(b"bob:pw of B").decode()}
    assert sparql_suite.source_identities({**urls, "CONFORMANCE_SOURCE_2_TOKEN": "abc.def"}) == {D2: "Bearer abc.def"}
    # an empty setting counts as absent
    assert sparql_suite.source_identities({**urls, "CONFORMANCE_SOURCE_2_TOKEN": ""}) == {}
    both = sparql_suite.source_identities({**urls, "CONFORMANCE_SOURCE_1_TOKEN": "t1", "CONFORMANCE_SOURCE_2_USER": "u",
                                           "CONFORMANCE_SOURCE_2_PASSWORD": "p"})
    assert set(both) == {D1, D2} and both[D1] == "Bearer t1"


SECRET = "s3cret-of-the-source"


@pytest.mark.parametrize("settings, named", [
    ({"CONFORMANCE_SOURCE_1_USER": "bob"}, "CONFORMANCE_SOURCE_1_PASSWORD is missing"),
    ({"CONFORMANCE_SOURCE_2_PASSWORD": SECRET}, "CONFORMANCE_SOURCE_2_USER is missing"),
    ({"CONFORMANCE_SOURCE_1_TOKEN": SECRET, "CONFORMANCE_SOURCE_1_PASSWORD": SECRET}, "CONFORMANCE_SOURCE_1_TOKEN and CONFORMANCE_SOURCE_1_PASSWORD"),
    ({"CONFORMANCE_SOURCE_3_TOKEN": SECRET}, "CONFORMANCE_SOURCE_3_TOKEN: no remote instance number 3"),
    ({"CONFORMANCE_SOURCE_0_TOKEN": SECRET}, "CONFORMANCE_SOURCE_0_TOKEN: no remote instance number 0"),
    ({"CONFORMANCE_SOURCE_1_PASSWD": SECRET}, "CONFORMANCE_SOURCE_1_PASSWD: unknown setting"),
    ({"CONFORMANCE_SOURCE_1_TOKEN": "Bearer " + SECRET}, "CONFORMANCE_SOURCE_1_TOKEN contains whitespace"),
    ({"CONFORMANCE_SOURCE_1_TOKEN": SECRET + ",x"}, "CONFORMANCE_SOURCE_1_TOKEN contains whitespace, a comma"),
    ({"CONFORMANCE_SOURCE_1_USER": "bo:b", "CONFORMANCE_SOURCE_1_PASSWORD": SECRET}, "CONFORMANCE_SOURCE_1_USER contains a colon"),
])
def test_an_incomplete_source_identity_stops_with_a_message_that_names_the_setting(settings, named):
    with pytest.raises(SystemExit) as stop:
        sparql_suite.source_identities({"CONFORMANCE_REMOTE_URLS": f"{D1},{D2}", **settings})
    assert named in str(stop.value) and SECRET not in str(stop.value)


class RecordingBridge:
    """A test bridge, on a random port, that keeps from each request its Authorization header, all its
    SPARQL-Service-Authorization lines and its body. It answers with `answer(lines)`: (status, type, body)."""
    def __init__(self, answer):
        import http.server
        import threading
        received = self.received = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
                lines = self.headers.get_all(sparql_suite.SERVICE_AUTHORIZATION) or []
                received.append({"authorization": self.headers.get("Authorization"), "lines": lines, "body": body,
                                 "kind": self.headers.get("Content-Type")})
                status, kind, content = answer(lines)
                self.send_response(status)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)

            def log_message(self, *arguments):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/sparql"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


EMPTY = (200, "application/sparql-results+json", b'{"head":{"vars":["s","o2"]},"results":{"bindings":[]}}')


@pytest.fixture
def recording(monkeypatch):
    for name in ("CONFORMANCE_BRIDGE_USER", "CONFORMANCE_BRIDGE_PASSWORD", "CONFORMANCE_FILTER"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(sparql_suite.OxigraphBridge, "post", fake_greycat)
    bridges = []

    def make(answer=lambda lines: EMPTY):
        bridges.append(RecordingBridge(answer))
        return bridges[-1]
    yield make
    for bridge in bridges:
        bridge.close()


def test_a_federated_query_to_the_bridge_carries_one_line_per_called_source_and_nothing_else(recording, service_suite):
    bridge = recording()
    target = sparql_suite.OxigraphBridge(bridge.url, "http://greycat", "automate", "x")
    target.remotes = [Remote(D1), Remote(D2)]
    target.service_identities = {D1: "Basic YTpi", D2: "Bearer t0k3n"}
    one, seven = sparql_suite.all_tests(service_suite)
    sparql_suite.run(one, target)
    # service1 only calls the first instance: a single line, its own, and no Authorization from the suite
    assert bridge.received[-1]["lines"] == [f"{D1} Basic YTpi"] and bridge.received[-1]["authorization"] is None
    assert f"SERVICE <{D1}>" in bridge.received[-1]["body"]
    # the W3C's invalid address has no identity: no line
    sparql_suite.run(seven, target)
    assert bridge.received[-1]["lines"] == []
    # never an identity on a query with no SERVICE block, nor on an update, even with a SERVICE block: the bridge
    # rejects any line on an update
    target.ask(f"ASK {{ ?s ?p <{D1}> }}", "urn:w3c-conformance:", "application/sparql-results+json")
    target.ask(f"INSERT {{ ?s ?p ?o }} WHERE {{ SERVICE <{D1}> {{ ?s ?p ?o }} }}", "urn:w3c-conformance:", "text/plain",
               "application/sparql-update")
    assert [r["lines"] for r in bridge.received[-2:]] == [[], []]
    # a source with no identity: no line, even when called
    target.service_identities = {D2: "Bearer t0k3n"}
    sparql_suite.run(one, target)
    assert bridge.received[-1]["lines"] == []


def test_the_suite_sends_the_lines_and_keeps_the_bridge_account_for_the_target(recording, service_suite, monkeypatch):
    bridge = recording()
    monkeypatch.setenv("CONFORMANCE_BRIDGE_USER", "target")
    monkeypatch.setenv("CONFORMANCE_BRIDGE_PASSWORD", "target-pw")
    target = sparql_suite.OxigraphBridge(bridge.url, "http://greycat", "automate", "x")
    target.remotes = [Remote(D1), Remote(D2)]
    target.service_identities = {D1: "Basic YTpi"}
    sparql_suite.run(sparql_suite.all_tests(service_suite)[0], target)
    assert bridge.received[-1]["authorization"] == target.authorization != "Basic YTpi"
    assert bridge.received[-1]["lines"] == [f"{D1} Basic YTpi"]


def settings_for(monkeypatch, bridge):
    for name, value in {"CONFORMANCE_ENDPOINT_URL": bridge.url, "GREYCAT_URL": "http://greycat", "GREYCAT_USER": "automate",
                        "GREYCAT_PASSWORD": "x", "CONFORMANCE_REMOTE_URLS": f"{D1},{D2}",
                        "CONFORMANCE_REMOTE_GREYCAT_URLS": "http://g1,http://g2"}.items():
        monkeypatch.setenv(name, value)


def test_an_incomplete_source_identity_stops_the_suite_before_any_test(recording, service_suite, tmp_path, monkeypatch):
    bridge = recording()
    settings_for(monkeypatch, bridge)
    monkeypatch.setenv("CONFORMANCE_SOURCE_2_PASSWORD", SECRET)
    called = []
    monkeypatch.setattr(sparql_suite.OxigraphBridge, "post", lambda *arguments: called.append(arguments))
    with pytest.raises(SystemExit) as stop:
        sparql_suite.main([str(service_suite), str(tmp_path / "out"), "bridge", "--federation"])
    assert "CONFORMANCE_SOURCE_2_USER is missing" in str(stop.value) and SECRET not in str(stop.value)
    # neither the bridge nor any GreyCat was called, and no report is written
    assert bridge.received == [] and called == [] and not (tmp_path / "out").exists()
    # without --federation, the ordinary suite does not read these settings
    monkeypatch.setattr(sparql_suite.OxigraphBridge, "post", fake_greycat)
    sparql_suite.main([str(service_suite), str(tmp_path / "out"), "bridge"])
    assert bridge.received and all(r["lines"] == [] for r in bridge.received)


@pytest.mark.parametrize("form", ["account", "token"])
def test_the_source_secret_appears_in_no_output(recording, service_suite, tmp_path, monkeypatch, capsys, caplog, form):
    """Neither on screen, nor in the reports, nor in a failure message, nor in an exception: neither in plain text nor
    encoded. The test bridge does receive it: that proves the line is sent."""
    import base64
    import logging
    import traceback
    caplog.set_level(logging.DEBUG)

    def refusing(lines):
        # as the bridge does: an instance's refusal quotes its address, never the value received
        if lines:
            return 502, "text/plain; charset=utf-8", f"the query failed: {lines[0].split(' ')[0]} answered 401".encode()
        return EMPTY
    bridge = recording(refusing)
    settings_for(monkeypatch, bridge)
    if form == "account":
        monkeypatch.setenv("CONFORMANCE_SOURCE_1_USER", "source-one")
        monkeypatch.setenv("CONFORMANCE_SOURCE_1_PASSWORD", SECRET)
        secrets = (SECRET, base64.b64encode(f"source-one:{SECRET}".encode()).decode())
    else:
        monkeypatch.setenv("CONFORMANCE_SOURCE_1_TOKEN", SECRET)
        secrets = (SECRET,)
    out = tmp_path / "out"
    sparql_suite.main([str(service_suite), str(out), "bridge", "--federation"])
    monkeypatch.setenv("CONFORMANCE_FILTER", "service1")
    sparql_suite.main([str(service_suite), str(out), "bridge", "--federation"])
    seen = [f.read_text() for f in out.iterdir()]
    target = sparql_suite.OxigraphBridge(bridge.url, "http://greycat", "automate", "x")
    target.service_identities = sparql_suite.source_identities(sparql_suite.os.environ)
    try:
        target.answered(f"SELECT * {{ SERVICE <{D1}> {{ ?s ?p ?o }} }}", "urn:w3c-conformance:", "application/sparql-results+json")
    except ValueError as e:
        seen.append("".join(traceback.format_exception(e)))
    for wrong in ({"CONFORMANCE_SOURCE_1_TOKEN": SECRET, "CONFORMANCE_SOURCE_1_USER": "x", "CONFORMANCE_SOURCE_1_PASSWORD": SECRET},
                  {"CONFORMANCE_SOURCE_1_TOKEN": SECRET + " x"}):
        try:
            sparql_suite.source_identities({"CONFORMANCE_REMOTE_URLS": D1, **wrong})
        except SystemExit as e:
            seen.append("".join(traceback.format_exception(e)))
    seen += [repr(target), str(vars(target).keys())]
    captured = capsys.readouterr()
    everything = "\n".join([*seen, captured.out, captured.err, caplog.text])
    assert "answered 401" in everything and "SystemExit" in everything
    # the line did go to the bridge, and only for the called instance
    assert any(r["lines"] for r in bridge.received) and all(len(r["lines"]) <= 1 for r in bridge.received)
    assert all(secrets[-1] in r["lines"][0] for r in bridge.received if r["lines"])
    for value in secrets:
        assert value not in everything


# Fail fast: an unknown target, no test to run, a misspelt switch.

def test_an_unknown_target_stops_the_suite_and_lists_the_known_ones(suite, tmp_path, monkeypatch):
    """A misspelt target stops the suite and lists the known targets, rather than ending in a traceback (KeyError)."""
    for name in ("CONFORMANCE_FILTER", "CONFORMANCE_SHOW_FAILURES", "CONFORMANCE_BRIDGE_USER", "CONFORMANCE_BRIDGE_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(SystemExit, match="unknown target: brdige.*reference, bridge, greycat"):
        sparql_suite.main([str(suite), str(tmp_path / "out"), "brdige"])
    assert not (tmp_path / "out").exists()


def test_a_suite_without_tests_stops(suite, tmp_path, monkeypatch):
    """A misspelt suites folder, or a CONFORMANCE_FILTER that keeps nothing, stops the suite: an empty report would
    pass for a passing suite."""
    for name in ("CONFORMANCE_FILTER", "CONFORMANCE_SHOW_FAILURES", "CONFORMANCE_BRIDGE_USER", "CONFORMANCE_BRIDGE_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(SystemExit, match="no test"):
        sparql_suite.main([str(tmp_path / "elsewhere"), str(tmp_path / "out"), "reference"])
    monkeypatch.setenv("CONFORMANCE_FILTER", "no-such-test")
    with pytest.raises(SystemExit, match="CONFORMANCE_FILTER"):
        sparql_suite.main([str(suite), str(tmp_path / "out"), "reference"])


def test_the_show_switch_is_one_or_nothing(suite, tmp_path, monkeypatch):
    """CONFORMANCE_SHOW_FAILURES is a switch like those of the tools: 1 turns it on, empty or 0 leaves it off, and any
    other value, such as "no", stops the suite before the first test."""
    for name in ("CONFORMANCE_FILTER", "CONFORMANCE_BRIDGE_USER", "CONFORMANCE_BRIDGE_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    for value in ("no", "yes"):
        monkeypatch.setenv("CONFORMANCE_SHOW_FAILURES", value)
        with pytest.raises(SystemExit, match="CONFORMANCE_SHOW_FAILURES"):
            sparql_suite.main([str(suite), str(tmp_path / "out"), "reference"])


def test_the_final_line_counts_each_status(suite, tmp_path, monkeypatch, capsys):
    """The final line is read by the verification launcher: `<target>: N failed, N out of scope, N passed, N skipped`,
    statuses in alphabetical order, absent ones left out."""
    for name in ("CONFORMANCE_FILTER", "CONFORMANCE_SHOW_FAILURES", "CONFORMANCE_BRIDGE_USER", "CONFORMANCE_BRIDGE_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    sparql_suite.main([str(suite), str(tmp_path / "out"), "reference"])
    assert capsys.readouterr().out.splitlines()[-1] == "reference-oxigraph: 1 out of scope, 4 passed, 1 skipped"
