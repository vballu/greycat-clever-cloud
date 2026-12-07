"""SPARQL conformance suite: runs the W3C test suites against a target and keeps the report.

The suites come from the w3c/rdf-tests repository (fetch_suites.sh): SPARQL 1.0 and SPARQL 1.1.
A target is a triple store under test. It can empty itself, load a file into a graph, answer a query,
apply an update and return its whole content. The `reference` target is standalone Oxigraph, running in the
suite's own process: it validates the suite itself and serves as the point of comparison.

What the suite runs:
- query evaluation tests: the data is loaded, the query is asked, and the answer is compared with the
  expected answer;
- update evaluation tests: initial state, update, comparison with the expected state;
- syntax tests: a valid query must be accepted, an invalid one rejected.
A test the W3C only proposed, or withdrew, is skipped. A test with no approval statement, added to the suite
after the recommendation, is run.
- HTTP protocol tests, against a target that is an endpoint: the test's HTTP requests are sent as they are,
  and the status, the format and the answer are compared with what is expected.
- tests that read and write a whole graph, and service description tests, in the same way.
Counted as "out of scope": the old tests described in prose, which the W3C has replaced, and entailment (inference
at query time), which the triple store does not do.

Comparing answers: the solutions of a SELECT are compared without order, unless the query has an ORDER BY.
Blank node labels cannot be compared: within a solution they are all mapped to the same label, and two graphs
are put into canonical form.

The `bridge` target is the Rust SPARQL endpoint in front of a GreyCat (the embedded Oxigraph architecture).
`run_local.sh` starts both locally, runs the suite, then stops them.

The `greycat` target is the SPARQL engine written in GCL (the GreyCat-native architecture), behind the same bridge,
which is then only a pass-through.

Federated queries (theme `service`) need remote endpoints: they are skipped, except with `--federation`. The
suite then runs that theme only. Each remote endpoint of a test (`qt:endpoint`) is an instance of the triple store
(a GreyCat and its bridge), named by the settings CONFORMANCE_REMOTE_URLS and CONFORMANCE_REMOTE_GREYCAT_URLS. The suite empties
it, loads it with the endpoint's data, and rewrites its address in the query text (`rewritten_endpoints`).

A bridge that requires an account: set both CONFORMANCE_BRIDGE_USER and CONFORMANCE_BRIDGE_PASSWORD. Every request to
the bridge then carries an identity (`Authorization: Basic`). The password is never written anywhere.

A remote instance that requires an account: CONFORMANCE_SOURCE_<n>_USER and CONFORMANCE_SOURCE_<n>_PASSWORD, or
CONFORMANCE_SOURCE_<n>_TOKEN, where n is its position in CONFORMANCE_REMOTE_URLS. The target's bridge never forwards the
`Authorization` header it receives: each federated query carries one `SPARQL-Service-Authorization` line per instance
its blocks call and whose identity the suite holds (`source_identities`, `service_lines`). Nothing is ever written.

Usage: uv run sparql_suite.py <rdf-tests folder> <reports folder> [reference|bridge|greycat] [--federation]
"""

import csv
import os
import re
import sys
import urllib.parse
from collections import Counter, defaultdict
from pathlib import Path

import pyoxigraph as ox
from rdflib import Graph, Namespace, URIRef
from rdflib.collection import Collection
from rdflib.namespace import RDF, RDFS

MF = Namespace("http://www.w3.org/2001/sw/DataAccess/tests/test-manifest#")
QT = Namespace("http://www.w3.org/2001/sw/DataAccess/tests/test-query#")
UT = Namespace("http://www.w3.org/2009/sparql/tests/test-update#")
RS = Namespace("http://www.w3.org/2001/sw/DataAccess/tests/result-set#")
DAWGT = Namespace("http://www.w3.org/2001/sw/DataAccess/tests/test-dawg#")
HT = Namespace("http://www.w3.org/2011/http#")
CNT = Namespace("http://www.w3.org/2011/content#")
HTS = Namespace("http://www.w3.org/2011/http-statusCodes#")

KINDS = {
    MF.QueryEvaluationTest: "query", MF.CSVResultFormatTest: "query",
    MF.UpdateEvaluationTest: "update",
    MF.PositiveSyntaxTest: "positive_syntax", MF.PositiveSyntaxTest11: "positive_syntax",
    MF.NegativeSyntaxTest: "negative_syntax", MF.NegativeSyntaxTest11: "negative_syntax",
    MF.PositiveUpdateSyntaxTest11: "positive_update_syntax", MF.NegativeUpdateSyntaxTest11: "negative_update_syntax",
    MF.ProtocolTest: "protocol", MF.GraphStoreProtocolTest: "protocol", MF.ServiceDescriptionTest: "out_of_scope",
}
RDF_FORMATS = {".ttl": ox.RdfFormat.TURTLE, ".nt": ox.RdfFormat.N_TRIPLES, ".rdf": ox.RdfFormat.RDF_XML,
               ".trig": ox.RdfFormat.TRIG, ".nq": ox.RdfFormat.N_QUADS}
RESULT_FORMATS = {".srx": ox.QueryResultsFormat.XML, ".srj": ox.QueryResultsFormat.JSON,
                  ".tsv": ox.QueryResultsFormat.TSV, ".csv": ox.QueryResultsFormat.CSV}
BNODE = "_:b"

# The four outcomes of a test, in the reports and on the final line.
PASSED, FAILED, SKIPPED, OUT_OF_SCOPE = "passed", "failed", "skipped", "out of scope"


class Skip(Exception):
    """The suite cannot run this test: the reason goes into the report."""


def uri(path):
    return Path(path).resolve().as_uri()


def path_of(node):
    return Path(str(node).removeprefix("file://"))


# ---------------------------------------------------------------- manifests

def manifest_tests(manifest):
    """The tests of a manifest, in the order of its list."""
    manifest = Path(manifest).resolve()
    g = Graph().parse(str(manifest), format="turtle", publicID=uri(manifest))
    theme, suite = manifest.parent.name, manifest.parent.parent.name
    tests = []
    for entries in g.objects(None, MF.entries):
        for node in Collection(g, entries):
            kind = next((KINDS[t] for t in g.objects(node, RDF.type) if t in KINDS), None)
            if kind is None:
                continue
            test = {"id": str(node).rsplit("/", 1)[-1], "name": str(g.value(node, MF.name) or ""), "kind": kind,
                    "theme": theme, "suite": suite,
                    "approved": g.value(node, DAWGT.approval) in (DAWGT.Approved, None)}
            action, result = g.value(node, MF.action), g.value(node, MF.result)
            if kind == "query":
                test.update(query=g.value(action, QT.query), data=list(g.objects(action, QT.data)),
                            graphs=[(d, d) for d in g.objects(action, QT.graphData)], result=result,
                            endpoints=service_endpoints(g, action))
                test.update(service=bool(test["endpoints"]))
            elif kind == "update":
                test.update(query=g.value(action, UT.request), data=list(g.objects(action, UT.data)),
                            graphs=named_graphs(g, action), result_data=list(g.objects(result, UT.data)),
                            result_graphs=named_graphs(g, result))
            elif kind == "protocol":
                if action is None or g.value(action, HT.requests) is None:
                    # an old test described in prose only: the W3C replaced it with a test described request by request
                    test.update(kind="out_of_scope")
                else:
                    test.update(graphs=named_graphs(g, node), requires={str(r).rsplit("#", 1)[-1] for r in g.objects(node, MF.requires)},
                                requests=[http_request(g, r) for r in Collection(g, g.value(action, HT.requests))])
            elif kind != "out_of_scope":
                test.update(query=action if isinstance(action, URIRef) else g.value(action, QT.query))
            tests.append(test)
    return tests


def http_request(g, node):
    """An HTTP request of a protocol test, and the response the W3C expects."""
    body = g.value(node, HT.body)
    content = b""
    if body is not None:
        content = str(g.value(body, CNT.chars)).encode(str(g.value(body, CNT.characterEncoding) or "UTF-8"))
    headers = {}
    if g.value(node, HT.headers) is not None:
        headers = {str(g.value(h, HT.fieldName)): str(g.value(h, HT.fieldValue)) for h in Collection(g, g.value(node, HT.headers))}
    response = g.value(node, HT.resp)
    boolean, wanted = g.value(response, MF.expectedBoolean), g.value(response, MF.expectedFormat)
    # an answer expected in RDF: its content and its type, for a graph comparison
    graph, graph_type = g.value(response, HT.body), None
    if graph is not None:
        graph = str(g.value(graph, CNT.chars))
        graph_type = next((str(g.value(h, HT.fieldValue)) for h in Collection(g, g.value(response, HT.headers))
                           if str(g.value(h, HT.fieldName)).lower() == "content-type"), "text/turtle")
    return {"method": str(g.value(node, HT.methodName)), "path": str(g.value(node, HT.absolutePath)), "headers": headers,
            "body": content, "statuses": {status_of(c) for c in g.objects(response, MF.expectedStatus)},
            "boolean": None if boolean is None else bool(boolean.toPython()),
            "format": None if wanted is None else str(wanted), "graph": graph, "graph_type": graph_type}


STATUS_NAMES = {"OK": "200", "Created": "201", "Accepted": "202", "NoContent": "204", "BadRequest": "400",
                "NotFound": "404", "MethodNotAllowed": "405", "UnsupportedMediaType": "415"}


def status_of(node):
    """An expected status: its code ("201") or its class ("2" for 2xx)."""
    name = str(node).rsplit("#", 1)[-1]
    return name[-3] if name.startswith("StatusCode") else STATUS_NAMES.get(name, name)


def service_endpoints(g, action):
    """The remote endpoints of a federated test: (address, data files), sorted by address.
    An endpoint declared twice keeps all its files."""
    endpoints = defaultdict(list)
    for service in g.objects(action, QT.serviceData):
        endpoints[str(g.value(service, QT.endpoint))] += sorted(g.objects(service, QT.data))
    return sorted(endpoints.items())


def named_graphs(g, node):
    """The named graphs of an update test: (file, graph name)."""
    return [(g.value(n, UT.graph), URIRef(str(g.value(n, RDFS.label)))) for n in g.objects(node, UT.graphData)]


def all_tests(root):
    """Every test of the SPARQL 1.0 and 1.1 suites, one manifest per theme folder."""
    tests = []
    for manifest in sorted(Path(root).glob("sparql/sparql1[01]/*/manifest*.ttl")):
        tests += manifest_tests(manifest)
    return tests


# ---------------------------------------------------------------- answers

XSD = "http://www.w3.org/2001/XMLSchema#"
INTEGERS = {XSD + n for n in ("integer", "int", "long", "short", "byte", "nonNegativeInteger", "positiveInteger",
                              "nonPositiveInteger", "negativeInteger", "unsignedInt", "unsignedLong",
                              "unsignedShort", "unsignedByte")}
FLOATS = {XSD + "double", XSD + "float"}


def number(literal):
    """A single spelling for a number: "3.21E4" and "32100" are the same double, "01" and "1" the same integer.
    None if the value is not a number of its type."""
    from decimal import Decimal, InvalidOperation
    kind, text = literal.datatype.value, literal.value.strip()
    try:
        if kind in INTEGERS:
            return str(int(text))
        if kind == XSD + "decimal":
            return format(Decimal(text).normalize(), "f")
        if kind in FLOATS:
            return repr(float(text.replace("INF", "inf")))
    except (ValueError, InvalidOperation):
        return None
    return None


def term(t):
    """A term as comparable text. A blank node loses its label; a number gets a single spelling, because two
    triple stores do not write a computed number the same way."""
    if t is None:
        return None
    if isinstance(t, ox.BlankNode):
        return BNODE
    if isinstance(t, ox.Literal):
        n = number(t)
        if n is not None:
            return f'"{n}"^^<{t.datatype.value}>'
    return str(t)


def solutions(results):
    """The answer to a SELECT: (variables, solutions), each solution being a set of (variable, term)."""
    variables = [v.value for v in results.variables]
    rows = [frozenset((v, term(s[v])) for v in variables if s[v] is not None) for s in results]
    return sorted(variables), rows


def canonical(quads):
    """Quads in canonical form: two datasets that are equal up to blank node labels give the same set."""
    d = ox.Dataset(quads)
    d.canonicalize(ox.CanonicalizationAlgorithm.UNSTABLE)
    return {str(q) for q in d}


def normalise(result):
    """The answer of a target, or an expected answer, in a comparable form:
    ("bool", value), ("graph", canonical quads) or ("solutions", variables, rows)."""
    if isinstance(result, ox.QueryBoolean):
        return ("bool", bool(result))
    if isinstance(result, ox.QuerySolutions):
        return ("solutions", *solutions(result))
    return ("graph", canonical(ox.Quad(t.subject, t.predicate, t.object) for t in result))


def rdf_result_set(path):
    """An expected answer written in RDF with the rs:ResultSet vocabulary (SPARQL 1.0 suite).
    Read with Oxigraph: rdflib rewrites numbers ("01" becomes "1"), which would skew the comparison."""
    path = Path(path)
    store = ox.Store()
    with open(path, "rb") as f:
        store.load(f, format=RDF_FORMATS[path.suffix], base_iri=uri(path))

    def objects(subject, predicate):
        return [q.object for q in store.quads_for_pattern(subject, ox.NamedNode(str(predicate)), None)]

    roots = [q.subject for q in store.quads_for_pattern(None, ox.NamedNode(str(RDF.type)), ox.NamedNode(str(RS.ResultSet)))]
    if not roots:
        return None
    root = roots[0]
    boolean = objects(root, RS.boolean)
    if boolean:
        return ("bool", boolean[0].value == "true")
    variables = sorted(v.value for v in objects(root, RS.resultVariable))
    rows, indexed = [], True
    for solution in objects(root, RS.solution):
        row = frozenset((objects(b, RS.variable)[0].value, term(objects(b, RS.value)[0])) for b in objects(solution, RS.binding))
        index = objects(solution, RS["index"])
        indexed = indexed and bool(index)
        rows.append((int(index[0].value) if index else 0, row))
    if indexed:
        rows.sort(key=lambda r: r[0])
    return ("solutions", variables, [r for _, r in rows])


def expected(path, graph_form):
    """The expected answer of a query test, read from its file."""
    path = Path(path)
    if path.suffix == ".csv":
        # CSV keeps only the text of the terms: Oxigraph refuses to read it back, so it is read here
        return csv_solutions(path.read_text(encoding="utf-8"))
    if path.suffix in RESULT_FORMATS:
        with open(path, "rb") as f:
            return normalise(ox.parse_query_results(f, format=RESULT_FORMATS[path.suffix]))
    if path.suffix not in RDF_FORMATS:
        raise Skip(f"unsupported expected answer format: {path.suffix}")
    if not graph_form:
        result = rdf_result_set(path)
        if result is not None:
            return result
    with open(path, "rb") as f:
        return ("graph", canonical(ox.parse(f, format=RDF_FORMATS[path.suffix], base_iri=uri(path))))


def csv_solutions(text):
    """An answer written in CSV: each term reduced to its text, each blank node to a shared label."""
    rows = list(csv.reader(text.splitlines()))
    variables = rows[0]
    return ("solutions", sorted(variables),
            [frozenset((v, BNODE if x.startswith("_:") else x) for v, x in zip(variables, row) if x != "")
             for row in rows[1:]])


def is_graph_form(query):
    """True if the query is a CONSTRUCT or a DESCRIBE: its answer is a graph."""
    body = re.sub(r"#[^\n]*", "", query)
    body = re.sub(r"<[^>]*>", "", body)
    forms = re.search(r"\b(SELECT|ASK|CONSTRUCT|DESCRIBE)\b", body, re.I)
    return bool(forms) and forms.group(1).upper() in ("CONSTRUCT", "DESCRIBE")


def is_ordered(query):
    """True if the query fixes the order of its solutions: an ORDER BY of its own, outside any braces.
    The ORDER BY of a subquery only sorts that subquery's solutions: it says nothing about the final order."""
    body = re.sub(r"#[^\n]*", "", query)
    body = re.sub(r"<[^>\s]*>", "", body)
    body = re.sub(r"\"(?:[^\"\\\n]|\\.)*\"|'(?:[^'\\\n]|\\.)*'", "", body)
    depth = 0
    for part in re.finditer(r"[{}]|\bORDER\s+BY\b", body, re.I):
        if part.group() == "{":
            depth += 1
        elif part.group() == "}":
            depth -= 1
        elif depth == 0:
            return True
    return False


# an IRI between angle brackets: nothing an IRI cannot contain before the closing bracket
IRI = re.compile(r"<([^<>\"{}|^`\\\x00-\x20]*)>")
# query text with no comment, string or IRI
CODE = re.compile(r"[^#\"'<]+")


def pieces(text):
    """The text of a query in pieces (kind, piece, IRI), split the way the bridge splits it (federation.rs,
    `blocks`). Kinds: "iri" (between angle brackets, `iri` is its content), "other" (a whole comment or string),
    "text" (everything else). A "<" that does not open an IRI is the less-than operator."""
    at, size = 0, len(text)
    while at < size:
        c, kind = text[at], "other"
        if c == "#":
            end = min((i for i in (text.find("\n", at), text.find("\r", at)) if i >= 0), default=size)
        elif c in "\"'":
            quote = text[at:at + 3] if text.startswith(c * 3, at) else c
            end = at + len(quote)
            while end < size and not text.startswith(quote, end):
                end += 2 if text[end] == "\\" else 1
            end = min(end + len(quote), size)
        elif c == "<":
            close = IRI.match(text, at)
            if close:
                yield "iri", close.group(0), close.group(1)
                at = close.end()
                continue
            end, kind = at + 1, "text"
        else:
            end, kind = CODE.match(text, at).end(), "text"
        yield kind, text[at:end], None
        at = end


def rewritten_endpoints(text, addresses):
    """The text of a query where every IRI between angle brackets that is a key of `addresses` becomes its value.
    Only those IRIs change: not the text of a string, nor that of a comment, nor any other IRI.
    An address written as a prefixed name (`ex:sparql`) is not rewritten."""
    return "".join(f"<{addresses[address]}>" if kind == "iri" and address in addresses else piece
                   for kind, piece, address in pieces(text))


# a word of the query (a prefixed name or a variable stays whole: `:service` and `?service` are not the keyword
# SERVICE), or a brace
WORD = re.compile(r"[\w:?$\-]+|[{}]")


def called_endpoints(text):
    """The addresses the query's `SERVICE` blocks call, in text order, counted the way the bridge counts them
    (federation.rs, `services`): outside any other `SERVICE` block, and outside `EXISTS` and `NOT EXISTS`. A block
    nested in another block is called by the remote instance, not by the target. `SERVICE ?variable` and an address
    written as a prefixed name give nothing. Comments and strings are skipped."""
    called, depth, skipped_from, expecting = [], 0, None, None
    for kind, piece, address in pieces(text):
        if kind == "other":
            continue
        for word in [address] if kind == "iri" else WORD.findall(piece):
            if kind == "text" and word == "{":
                depth += 1
                # the group of a SERVICE block or of an EXISTS: nothing in it counts until its closing brace
                if expecting and skipped_from is None:
                    skipped_from = depth
                expecting = None
            elif kind == "text" and word == "}":
                if skipped_from == depth:
                    skipped_from = None
                depth -= 1
            elif skipped_from is not None:
                continue
            elif kind == "text" and word.upper() == "SERVICE":
                expecting = "iri"
            elif kind == "text" and word.upper() == "EXISTS":
                expecting = "group"
            elif expecting == "iri" and kind == "iri":
                called.append(word)
                expecting = "group"
            elif expecting == "iri" and word.upper() != "SILENT":
                expecting = "group"
    return called


def same(actual, wanted, ordered=False):
    """Compares two normalised answers. `ordered`: the order of the solutions matters."""
    if actual[0] != wanted[0]:
        return False
    if actual[0] != "solutions":
        return actual[1] == wanted[1]
    (_, a_vars, a_rows), (_, w_vars, w_rows) = actual, wanted
    if a_vars != w_vars:
        return False
    return a_rows == w_rows if ordered else Counter(a_rows) == Counter(w_rows)


# ---------------------------------------------------------------- targets

class Reference:
    """The reference target: standalone Oxigraph, in the suite's own process."""
    name = "reference-oxigraph"

    def __init__(self):
        self.store = ox.Store()

    def reset(self):
        self.store = ox.Store()

    def load(self, path, graph=None):
        path = Path(path)
        with open(path, "rb") as f:
            self.store.load(f, format=RDF_FORMATS[path.suffix], base_iri=uri(path),
                            to_graph=ox.NamedNode(str(graph)) if graph else None)

    def query(self, text, base):
        return normalise(self.store.query(text, base_iri=base))

    def query_csv(self, text, base):
        """The answer written in CSV by the target itself: it is the target's own writing of the format under test."""
        return self.store.query(text, base_iri=base).serialize(format=ox.QueryResultsFormat.CSV).decode()

    def update(self, text, base):
        self.store.update(text, base_iri=base)

    def dataset(self):
        return canonical(self.store)

    def accepts(self, text, base, update=False):
        """True if the target accepts the syntax: the query is asked of an empty target."""
        self.reset()
        try:
            if update:
                self.store.update(text, base_iri=base)
            else:
                list_or_bool(self.store.query(text, base_iri=base))
        except SyntaxError:
            return False
        except Exception:  # noqa: BLE001, the syntax is accepted, it is the execution that fails
            return True
        return True


def list_or_bool(result):
    return bool(result) if isinstance(result, ox.QueryBoolean) else list(result)


class OxigraphBridge:
    """The `bridge` target: the Rust SPARQL endpoint (the embedded Oxigraph architecture), in front of a GreyCat.
    A test's data is loaded into GreyCat through its loading API. Queries go through the bridge, over HTTP, as a
    client would send them. The bridge must run without the "default graph = union" option: a test's default graph
    is GreyCat's `default` graph.
    Settings, from the environment: CONFORMANCE_ENDPOINT_URL (the endpoint's address), GREYCAT_URL, GREYCAT_USER and
    GREYCAT_PASSWORD (a GreyCat account that can write). A bridge that requires an account: CONFORMANCE_BRIDGE_USER and
    CONFORMANCE_BRIDGE_PASSWORD (see `bridge_authorization`)."""
    name = "oxigraph-bridge"
    BATCH = 5000

    def __init__(self, sparql_url=None, greycat_url=None, user=None, password=None):
        import os
        self.sparql_url = sparql_url or os.environ["CONFORMANCE_ENDPOINT_URL"]
        self.greycat_url = (greycat_url or os.environ["GREYCAT_URL"]).rstrip("/")
        self.authorization = bridge_authorization(os.environ)
        self.token = self.post(f"{self.greycat_url}/runtime::Identity::login",
                               [user or os.environ["GREYCAT_USER"], password or os.environ["GREYCAT_PASSWORD"]])

    def post(self, url, arguments, token=None):
        import json
        import urllib.request
        headers = {"Content-Type": "application/json", **({"Authorization": token} if token else {})}
        request = urllib.request.Request(url, data=json.dumps(arguments).encode(), headers=headers, method="POST")
        # GreyCat is on this machine: never through a proxy, which would see the password and the session in plain
        # text (urllib follows `http_proxy` and `ALL_PROXY` even towards 127.0.0.1)
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=120) as response:
            return json.loads(response.read())

    def call(self, function, *arguments):
        return self.post(f"{self.greycat_url}/{function}", list(arguments), self.token)

    def reset(self):
        self.loads = 0
        for graph in self.call("sparql_api::graphs"):
            self.call("load_api::drop_graph", graph)

    def load(self, path, graph=None):
        path = Path(path)
        with open(path, "rb") as f:
            triples = list(ox.parse(f, format=RDF_FORMATS[path.suffix], base_iri=uri(path)))
        # a blank node label only holds within its file: each load marks its own
        self.loads += 1
        mark = f"f{self.loads}x"

        def written(t):
            return f"_:{mark}{t.value}" if isinstance(t, ox.BlankNode) else str(t)

        # a TriG or N-Quads file names its own graphs: each triple goes into its graph, as the reference target does.
        # Otherwise the whole file would land in the default graph.
        by_graph = defaultdict(list)
        for t in triples:
            own = getattr(t, "graph_name", None)
            named = f"<{own.value}>" if isinstance(own, ox.NamedNode) else None
            name = f"<{graph}>" if graph else named or "default"
            by_graph[name].append(f"{written(t.subject)} {t.predicate} {written(t.object)} .")
        for name, lines in by_graph.items():
            for start in range(0, len(lines), self.BATCH):
                result = self.call("load_api::ingest", name, lines[start:start + self.BATCH])
                if result["errors"]:
                    raise ValueError(f"GreyCat rejects triples of {path.name}: {result['samples'][:1]}")

    def ask(self, text, base, accept, kind="application/sparql-query"):
        """Sends the query or the update to the bridge. Returns (HTTP status, body).
        A query (not an update) carries one `SPARQL-Service-Authorization` line per remote instance its `SERVICE`
        blocks call and whose identity the suite holds (`service_identities`, see `source_identities`).
        The header repeats: the request goes through http.client, which writes each line separately."""
        import http.client
        text = f"BASE <{base}>\n{text}"
        body = text.encode()
        headers = [("Content-Type", kind), ("Accept", accept), ("Content-Length", str(len(body)))]
        if getattr(self, "authorization", None):
            headers.append(("Authorization", self.authorization))
        if kind == "application/sparql-query":
            headers += [(SERVICE_AUTHORIZATION, line) for line in service_lines(text, getattr(self, "service_identities", None))]
        endpoint = urllib.parse.urlsplit(self.sparql_url)
        connect = http.client.HTTPSConnection if endpoint.scheme == "https" else http.client.HTTPConnection
        connection = connect(endpoint.hostname, endpoint.port, timeout=120)
        try:
            connection.putrequest("POST", (endpoint.path or "/") + (f"?{endpoint.query}" if endpoint.query else ""))
            for name, value in headers:
                connection.putheader(name, value)
            connection.endheaders(body)
            response = connection.getresponse()
            return response.status, response.read()
        finally:
            connection.close()

    def answered(self, text, base, accept):
        status, body = self.ask(text, base, accept)
        if status != 200:
            raise ValueError(f"HTTP {status}: {body[:200].decode(errors='replace')}")
        return body

    def query(self, text, base):
        import io
        if is_graph_form(text):
            body = self.answered(text, base, "application/n-triples")
            return ("graph", canonical(ox.Quad(t.subject, t.predicate, t.object)
                                       for t in ox.parse(io.BytesIO(body), format=ox.RdfFormat.N_TRIPLES)))
        body = self.answered(text, base, "application/sparql-results+json")
        return normalise(ox.parse_query_results(io.BytesIO(body), format=ox.QueryResultsFormat.JSON))

    def query_csv(self, text, base):
        return self.answered(text, base, "text/csv").decode()

    def http(self, method, path, headers, body):
        """Sends an HTTP request to the bridge as it is. In the W3C tests `path` starts with /sparql/: that is the
        endpoint. Returns (status, content type, body).
        The request goes out with nothing added: urllib would give a POST a content type of its own accord,
        whereas some tests check precisely what the endpoint does when it is missing."""
        import http.client
        import urllib.parse
        endpoint = urllib.parse.urlsplit(self.sparql_url)
        connection = http.client.HTTPConnection(endpoint.hostname, endpoint.port, timeout=120)
        try:
            # /sparql/ is the query endpoint, /gsp the whole-graph one
            if path.startswith("/gsp"):
                path = endpoint.path.rsplit("/", 1)[0] + "/store" + path.removeprefix("/gsp")
            else:
                path = endpoint.path + path.removeprefix("/sparql/")
            # the suite's identity, unless the test sets an Authorization header itself
            if getattr(self, "authorization", None) and not any(h.lower() == "authorization" for h in headers):
                headers = {**headers, "Authorization": self.authorization}
            connection.request(method, path, body=body or None, headers=headers)
            response = connection.getresponse()
            self.last_location = response.getheader("Location")
            return response.status, response.getheader("Content-Type", ""), response.read()
        finally:
            connection.close()

    def update(self, text, base):
        status, body = self.ask(text, base, "text/plain", "application/sparql-update")
        if status != 200:
            raise ValueError(f"HTTP {status}: {body[:200].decode(errors='replace')}")

    def dataset(self):
        """The whole content, read through the bridge: the default graph, then the named graphs."""
        import io
        base = "urn:w3c-conformance:"
        default = ox.parse(io.BytesIO(self.answered("CONSTRUCT { ?s ?p ?o } WHERE { ?s ?p ?o }", base, "application/n-triples")),
                           format=ox.RdfFormat.N_TRIPLES)
        quads = [ox.Quad(t.subject, t.predicate, t.object) for t in default]
        named = ox.parse_query_results(io.BytesIO(self.answered(
            "SELECT ?g ?s ?p ?o WHERE { GRAPH ?g { ?s ?p ?o } }", base, "application/sparql-results+json")),
            format=ox.QueryResultsFormat.JSON)
        quads += [ox.Quad(r["s"], r["p"], r["o"], r["g"]) for r in named]
        return canonical(quads)

    def accepts(self, text, base, update=False):
        """True if the bridge accepts the syntax: it answers 400 "malformed" to what it cannot parse."""
        self.reset()
        if update:
            status, body = self.ask(text, base, "text/plain", "application/sparql-update")
            self.last_refusal = body.decode(errors="replace") if status == 400 else ""
            return not (status == 400 and "malformed" in self.last_refusal and not graph_refused(self.last_refusal))
        status, body = self.ask(text, base, "application/sparql-results+json")
        self.last_refusal = body.decode(errors="replace") if status == 400 else ""
        # a federated query rejected because federation is off (400) has been parsed: its syntax passes
        return status != 400 or federation_refused(self.last_refusal)


def bridge_authorization(environ):
    """The `Authorization` header of the requests to the bridge, from CONFORMANCE_BRIDGE_USER and CONFORMANCE_BRIDGE_PASSWORD.
    Neither set: None, the bridge has no account, as locally. Only one set: the suite stops. The message names the
    missing setting, never a value. This account only applies to the target's bridge: the bridge never forwards the
    `Authorization` header to a remote instance. Each instance's identity comes from its own settings
    (`source_identities`)."""
    import base64
    user, password = environ.get("CONFORMANCE_BRIDGE_USER", ""), environ.get("CONFORMANCE_BRIDGE_PASSWORD", "")
    if not user and not password:
        return None
    if not user or not password:
        missing = "CONFORMANCE_BRIDGE_PASSWORD" if user else "CONFORMANCE_BRIDGE_USER"
        raise SystemExit(f"Incomplete bridge account: {missing} is missing. "
                         "Set CONFORMANCE_BRIDGE_USER and CONFORMANCE_BRIDGE_PASSWORD together, or neither.")
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


def graph_refused(message):
    """True if a 400 refusal says a named graph is missing or already exists: the update was parsed, then run.
    GreyCat returns this refusal as a 400, as the embedded Oxigraph architecture does; the pass-through of the
    GreyCat-native architecture presents it like any engine refusal, "malformed or impossible"."""
    return " does not exist" in message or " already exists" in message


def federation_refused(message):
    """True if a 400 refusal comes from federation being off or the address not being listed, not from the syntax:
    the text was parsed. The matched texts are the bridge's own refusals."""
    return "federated query refused" in message or "SERVICE refused" in message or "SERVICE is not supported by this engine" in message


class GreyCatEngine(OxigraphBridge):
    """The `greycat` target: the GreyCat-native architecture. The SPARQL engine is written in GCL, inside GreyCat;
    the bridge, started with BRIDGE_ENGINE=greycat, is only an HTTP pass-through that forwards the query and returns
    the answer."""
    name = "greycat-engine"


TARGETS = {"reference": Reference, "bridge": OxigraphBridge, "greycat": GreyCatEngine}


# ---------------------------------------------------------------- running the tests

def run(test, target):
    """Runs a test. Returns (status, detail): status is passed, failed, skipped or out of scope."""
    kind = test["kind"]
    if kind == "out_of_scope" and test["theme"] == "service-description" and hasattr(target, "http"):
        try:
            return run_description(test, target)
        except Exception as e:  # noqa: BLE001, any error from the target fails the test
            return FAILED, f"{type(e).__name__}: {str(e)[:200]}"
    if kind == "out_of_scope":
        return OUT_OF_SCOPE, "test described in prose, or needing an HTTP endpoint"
    if test["theme"] == "entailment":
        return OUT_OF_SCOPE, "entailment: not done by the triple store"
    if not test["approved"]:
        return SKIPPED, "test proposed or withdrawn, not approved by the W3C"
    if kind == "protocol":
        if not hasattr(target, "http"):
            return OUT_OF_SCOPE, "needs an HTTP endpoint"
        try:
            return run_protocol(test, target)
        except Skip as e:
            return SKIPPED, str(e)
        except Exception as e:  # noqa: BLE001, any error from the target fails the test
            return FAILED, f"{type(e).__name__}: {str(e)[:200]}"
    try:
        query_path = path_of(test["query"])
        text, base = query_path.read_text(encoding="utf-8"), uri(query_path)
        if kind.endswith("_syntax"):
            accepted = target.accepts(text, base, update="update" in kind)
            wanted = kind.startswith("positive")
            if accepted == wanted:
                return PASSED, ""
            # what the target answered when rejecting, when it says: to know what to fix
            why = getattr(target, "last_refusal", "")
            return FAILED, "accepted" if accepted else f"rejected: {why}"[:300].rstrip(" :")
        target.reset()
        for data in test["data"]:
            target.load(path_of(data))
        for data, graph in test["graphs"]:
            target.load(path_of(data), graph)
        if kind == "query":
            return run_query(test, target, text, base)
        target.update(text, base)
        wanted = Reference()
        for data in test["result_data"]:
            wanted.load(path_of(data))
        for data, graph in test["result_graphs"]:
            wanted.load(path_of(data), graph)
        return (PASSED, "") if target.dataset() == wanted.dataset() else (FAILED, "different final state")
    except Skip as e:
        return SKIPPED, str(e)
    except Exception as e:  # noqa: BLE001, any error from the target fails the test
        return FAILED, f"{type(e).__name__}: {str(e)[:200]}"


SD = "http://www.w3.org/ns/sparql-service-description#"


def run_description(test, target):
    """Runs a service description test. The W3C describes them in one sentence each: each one is written here.
    The endpoint is asked with no query, and must describe itself in RDF."""
    import io
    status, kind, body = target.http("GET", "/sparql/", {"Accept": "text/turtle"}, b"")
    kind = kind.split(";")[0].strip()
    if status != 200 or kind != "text/turtle":
        return FAILED, f"status {status}, type {kind}"
    triples = list(ox.parse(io.BytesIO(body), format=ox.RdfFormat.TURTLE, base_iri=target.sparql_url))
    if not triples:
        return FAILED, "empty description"

    def objects(subject, name):
        return [t.object for t in triples if t.predicate.value == SD + name and (subject is None or t.subject == subject)]

    def typed(node, name):
        return any(t.subject == node and t.predicate.value.endswith("#type") and t.object.value == SD + name for t in triples)

    services = [t.subject for t in triples if t.predicate.value == SD + "endpoint"]
    if test["id"].endswith("returns-rdf"):
        return PASSED, ""
    if test["id"].endswith("has-endpoint-triple"):
        found = any(isinstance(o, ox.NamedNode) and o.value == target.sparql_url for o in objects(None, "endpoint"))
        return (PASSED, "") if found else (FAILED, f"no sd:endpoint triple pointing to {target.sparql_url}")
    # conforms to the schema: a typed service, known languages, a well-formed dataset and named graphs
    problems = []
    if not services or not all(typed(s, "Service") for s in services):
        problems.append("the subject of sd:endpoint is not an sd:Service")
    known = {SD + n for n in ("SPARQL10Query", "SPARQL11Query", "SPARQL11Update")}
    if not objects(None, "supportedLanguage") or any(o.value not in known for o in objects(None, "supportedLanguage")):
        problems.append("supported language unknown or missing")
    if any(not typed(d, "Dataset") for d in objects(None, "defaultDataset")):
        problems.append("the dataset is not an sd:Dataset")
    for graph in objects(None, "namedGraph"):
        names = objects(graph, "name")
        if len(names) != 1 or not isinstance(names[0], ox.NamedNode):
            problems.append("a named graph without an IRI")
    return (PASSED, "") if not problems else (FAILED, "; ".join(problems))


TABULAR = ("application/sparql-results+json", "application/sparql-results+xml", "text/csv", "text/tab-separated-values")
FORMATS = {"boolean": TABULAR[:2], "tabular": TABULAR,
           "RDF": ("application/n-triples", "text/turtle", "application/rdf+xml", "text/html", "application/xhtml+xml")}


def run_protocol(test, target):
    """Runs a protocol test: its graphs are loaded, its HTTP requests sent in order, and each response compared
    with what the W3C expects: the status class, the format, the value of an ASK."""
    import io
    target.reset()
    for data, graph in test["graphs"]:
        target.load(path_of(data), graph)
    location = ""
    for number, request in enumerate(test["requests"], 1):
        # $LOCATION$: the address of the graph an earlier request created, returned in the Location header
        path = request["path"].replace("$LOCATION$", urllib.parse.quote(location, safe=""))
        status, kind, body = target.http(request["method"], path, request["headers"], request["body"])
        location = getattr(target, "last_location", None) or location
        kind = kind.split(";")[0].strip()
        if str(status) not in request["statuses"] and str(status)[0] not in request["statuses"]:
            return FAILED, f"request {number}: status {status}, expected {', '.join(sorted(request['statuses']))}"
        if request["graph"] is not None:
            def graph_of(content, media):
                media = media.split(";")[0].strip()
                formats = {"text/turtle": ox.RdfFormat.TURTLE, "application/n-triples": ox.RdfFormat.N_TRIPLES,
                           "application/rdf+xml": ox.RdfFormat.RDF_XML}
                return canonical(ox.Quad(t.subject, t.predicate, t.object)
                                 for t in ox.parse(io.BytesIO(content), format=formats[media], base_iri="http://www.example/"))
            if graph_of(body, kind) != graph_of(request["graph"].encode(), request["graph_type"]):
                return FAILED, f"request {number}: different graph returned"
        if request["format"] and kind not in FORMATS[request["format"]]:
            return FAILED, f"request {number}: response type {kind}, expected {request['format']}"
        if request["boolean"] is not None:
            formats = {TABULAR[0]: ox.QueryResultsFormat.JSON, TABULAR[1]: ox.QueryResultsFormat.XML}
            if kind not in formats:
                return FAILED, f"request {number}: boolean answer in {kind}"
            if bool(ox.parse_query_results(io.BytesIO(body), format=formats[kind])) != request["boolean"]:
                return FAILED, f"request {number}: different response"
    return PASSED, ""


def run_query(test, target, text, base):
    if test["service"]:
        text = with_remote_endpoints(test, target, text)
    # a query that describes its dataset with FROM names files of the suite: each one is loaded into the graph that
    # bears its address, and the target builds the dataset itself.
    # A file is loaded only once into its graph: the manifest may already have given it (qt:graphData), and the
    # query may name it twice (FROM and FROM NAMED). Loaded twice, its blank nodes would be taken for different
    # nodes, and their triples counted twice.
    loaded = {str(graph) for _, graph in test["graphs"]}
    for name in re.findall(r"\bFROM\s+(?:NAMED\s+)?<([^>]*)>", re.sub(r"#[^\n]*", "", text), re.I):
        data = (path_of(test["query"]).parent / name).resolve()
        if not data.is_file():
            raise Skip(f"FROM names something other than a file of the suite: {name}")
        if uri(data) not in loaded:
            loaded.add(uri(data))
            target.load(data, uri(data))
    if test["result"] is None:
        raise Skip("no expected answer")
    result_path = path_of(test["result"])
    wanted = expected(result_path, is_graph_form(text))
    if result_path.suffix == ".csv":
        actual = csv_solutions(target.query_csv(text, base))
    else:
        actual = target.query(text, base)
    ordered = is_ordered(text)
    ok = same(actual, wanted, ordered)
    if not ok and os.environ.get("CONFORMANCE_SHOW_FAILURES") == "1":
        # to examine a test: what was expected and what the target answered
        print(f"  expected: {str(wanted)[:1500]}\n  actual:   {str(actual)[:1500]}")
    return (PASSED, "") if ok else (FAILED, "different response")


def with_remote_endpoints(test, target, text):
    """Prepares the remote endpoints of a federated test, and returns the query text that names them.
    Each declared address (`qt:endpoint`) gets a remote instance of the target (`target.remotes`), emptied and
    then loaded with that endpoint's data. Any other address stays as it is: the one the W3C wants unreachable
    (`http://invalid.endpoint.org/sparql`) is on no list, and the bridge must reject it."""
    remotes = getattr(target, "remotes", None)
    if not remotes:
        raise Skip("federated query: needs a second endpoint (run the suite with --federation)")
    if len(test["endpoints"]) > len(remotes):
        raise Skip(f"federated query: {len(test['endpoints'])} remote endpoints, {len(remotes)} instances")
    addresses = {}
    for (endpoint, files), remote in zip(test["endpoints"], remotes):
        remote.reset()
        for data in files:
            remote.load(path_of(data))
        addresses[endpoint] = remote.sparql_url
    return rewritten_endpoints(text, addresses)


def listed(environ, name):
    """The values of a setting that holds several, separated by commas."""
    return [one.strip() for one in environ.get(name, "").split(",") if one.strip()]


def remote_instances(environ):
    """The remote instances of the federated suite, from the settings: CONFORMANCE_REMOTE_URLS (the addresses of their
    endpoints, the ones the target allows in BRIDGE_FEDERATION_INSTANCES) and CONFORMANCE_REMOTE_GREYCAT_URLS (their GreyCat
    servers, to load them), separated by commas, in the same order. The GreyCat account is CONFORMANCE_REMOTE_GREYCAT_USER
    and CONFORMANCE_REMOTE_GREYCAT_PASSWORD, or else the target's. The suite never talks to their bridge: it only loads
    their data, through GreyCat. Their identity towards the target's bridge: `source_identities`."""
    urls, greycats = listed(environ, "CONFORMANCE_REMOTE_URLS"), listed(environ, "CONFORMANCE_REMOTE_GREYCAT_URLS")
    if not urls or len(urls) != len(greycats):
        raise SystemExit("--federation: CONFORMANCE_REMOTE_URLS and CONFORMANCE_REMOTE_GREYCAT_URLS must name the same number of instances, at least one")
    user = environ.get("CONFORMANCE_REMOTE_GREYCAT_USER") or environ["GREYCAT_USER"]
    password = environ.get("CONFORMANCE_REMOTE_GREYCAT_PASSWORD") or environ["GREYCAT_PASSWORD"]
    return [OxigraphBridge(url, greycat, user, password) for url, greycat in zip(urls, greycats)]


# ---------------------------------------------------------------- the identity of each remote source

SERVICE_AUTHORIZATION = "SPARQL-Service-Authorization"
SOURCE_SETTING = re.compile(r"CONFORMANCE_SOURCE_(\d+)_(USER|PASSWORD|TOKEN)")
SOURCE_FORMS = "CONFORMANCE_SOURCE_<n>_USER and CONFORMANCE_SOURCE_<n>_PASSWORD (Basic), or CONFORMANCE_SOURCE_<n>_TOKEN (Bearer)"


def source_identities(environ):
    """The identity of each remote instance, for the target's bridge: {address of its endpoint: full value of the
    `Authorization` header to present to it}. The target's bridge never forwards the `Authorization` it receives:
    the suite gives each source's identity through a `SPARQL-Service-Authorization` line (`service_lines`).

    Settings, from the environment, for source number n (its position in CONFORMANCE_REMOTE_URLS, starting at 1):
    CONFORMANCE_SOURCE_<n>_USER and CONFORMANCE_SOURCE_<n>_PASSWORD (`Basic`), or CONFORMANCE_SOURCE_<n>_TOKEN (`Bearer`). A
    source with no setting is public: no line. An empty setting counts as absent.

    The suite stops before any test, with a message that names the setting and never a value, on: an unknown
    CONFORMANCE_SOURCE_ name (a typo would silently make the source public), a number with no instance, a half-set
    account, both an account and a token for the same source, a user name containing a colon (Basic does not allow
    it), a token containing whitespace, a comma or a control character (the bridge would reject the line)."""
    import base64
    urls = listed(environ, "CONFORMANCE_REMOTE_URLS")
    given = defaultdict(dict)
    for name, value in sorted(environ.items()):
        if not name.startswith("CONFORMANCE_SOURCE_") or not value:
            continue
        match = SOURCE_SETTING.fullmatch(name)
        if match is None:
            raise SystemExit(f"{name}: unknown setting. A source's identity is set with {SOURCE_FORMS}.")
        number = int(match.group(1))
        if not 1 <= number <= len(urls):
            raise SystemExit(f"{name}: no remote instance number {number}. CONFORMANCE_REMOTE_URLS names {len(urls)}, "
                             "numbered from 1.")
        given[number][match.group(2)] = value
    identities = {}
    for number, values in sorted(given.items()):
        prefix = f"CONFORMANCE_SOURCE_{number}_"
        user, password, token = values.get("USER"), values.get("PASSWORD"), values.get("TOKEN")
        if token and (user or password):
            raise SystemExit(f"Ambiguous identity for source {number}: {prefix}TOKEN and {prefix}"
                             f"{'USER' if user else 'PASSWORD'} are both set. A token or an account, not both.")
        if token:
            if any(c.isspace() or c == "," or not c.isprintable() for c in token):
                raise SystemExit(f"{prefix}TOKEN contains whitespace, a comma or a control character: the bridge would "
                                 "reject the line. Give the token alone, without \"Bearer\".")
            identities[urls[number - 1]] = f"Bearer {token}"
            continue
        if not user or not password:
            missing = f"{prefix}PASSWORD" if user else f"{prefix}USER"
            raise SystemExit(f"Incomplete identity for source {number}: {missing} is missing. "
                             f"Set {prefix}USER and {prefix}PASSWORD together.")
        if ":" in user:
            raise SystemExit(f"{prefix}USER contains a colon: the Basic header does not allow it.")
        identities[urls[number - 1]] = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()
    return identities


def service_lines(text, identities):
    """The `SPARQL-Service-Authorization` lines of a query: one per remote instance its blocks call
    (`called_endpoints`) and whose identity the suite holds, once each, in text order. The bridge rejects (400) a
    line for an instance no block calls, or two lines for the same one: a query with no `SERVICE` block carries
    none."""
    if not identities:
        return []
    return [f"{address} {identities[address]}" for address in dict.fromkeys(called_endpoints(text)) if address in identities]


def report(tests, target, out):
    """Runs every test and writes the detailed report and the summary. Returns the summary."""
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    summary = defaultdict(Counter)
    with open(out / f"sparql_{target.name}.csv", "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["suite", "theme", "test", "name", "type", "status", "detail"])
        for test in tests:
            status, detail = run(test, target)
            summary[(test["suite"], test["theme"])][status] += 1
            writer.writerow([test["suite"], test["theme"], test["id"], test["name"], test["kind"], status, detail])
    columns = [PASSED, FAILED, SKIPPED, OUT_OF_SCOPE]
    with open(out / f"sparql_{target.name}_summary.csv", "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["suite", "theme", *columns])
        for key in sorted(summary):
            writer.writerow([*key, *(summary[key][c] for c in columns)])
    return summary


def main(argv):
    if len(argv) < 2:
        raise SystemExit(__doc__)
    import os
    federation = "--federation" in argv
    bridge_authorization(os.environ)  # an incomplete bridge account stops the suite before any test
    # CONFORMANCE_SHOW_FAILURES is a switch: any value other than empty, "0" or "1" stops the suite
    if os.environ.get("CONFORMANCE_SHOW_FAILURES", "") not in ("", "0", "1"):
        raise SystemExit(f"CONFORMANCE_SHOW_FAILURES is a switch: 1 to turn it on, empty to leave it off. Got {os.environ['CONFORMANCE_SHOW_FAILURES']!r}")
    # likewise for the identity of a remote source, read before any network call
    identities = source_identities(os.environ) if federation else {}
    argv = [a for a in argv if a != "--federation"]
    chosen = argv[2] if len(argv) > 2 else "reference"
    if chosen not in TARGETS:
        # a misspelt target would otherwise end in a traceback
        raise SystemExit(f"unknown target: {chosen}. Known targets: {', '.join(TARGETS)}")
    tests = all_tests(argv[0])
    if not tests:
        # a misspelt folder would run no test, and the suite would end in success on an empty report
        raise SystemExit(f"no test under {argv[0]}: the folder must hold sparql/sparql10 and sparql/sparql11 (fetch_suites.sh)")
    target = TARGETS[chosen]()
    if federation:
        # the federated suite runs only the federated queries, and counts them in a report of its own
        target.remotes = remote_instances(os.environ)
        target.service_identities = identities
        target.name += "-federation"
        tests = [t for t in tests if t["theme"] == "service"]
        if not tests:
            raise SystemExit(f"--federation: no test of the service theme under {argv[0]}")
    # CONFORMANCE_FILTER: run only the tests whose identifier or theme contains this text, to examine one
    wanted = os.environ.get("CONFORMANCE_FILTER")
    if wanted:
        tests = [t for t in tests if wanted in t["id"] or wanted in t["theme"]]
        if not tests:
            raise SystemExit(f"CONFORMANCE_FILTER={wanted!r} keeps no test: nothing was run")
        for test in tests:
            print(test["theme"], test["id"], run(test, target))
        return
    summary = report(tests, target, argv[1])
    total = Counter()
    for counts in summary.values():
        total.update(counts)
    print(f"{target.name}: " + ", ".join(f"{n} {status}" for status, n in sorted(total.items())))


if __name__ == "__main__":
    main(sys.argv[1:])
