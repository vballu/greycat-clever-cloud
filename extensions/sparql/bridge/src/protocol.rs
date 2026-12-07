//! The SPARQL 1.1 protocol: an HTTP request comes in, an HTTP response goes out.
//! Nothing here touches the network: `answer` is tested without a server.
//!
//! Reading, on `/sparql`:
//! - `GET /sparql?query=…`;
//! - `POST` with a form (`application/x-www-form-urlencoded`, field `query`);
//! - `POST` with the query text as the body (`application/sparql-query`).
//!
//! `default-graph-uri` and `named-graph-uri` choose the dataset.
//! The response format follows the `Accept` header.
//!
//! Writing, on `/sparql`:
//! - `POST` with a form, field `update`;
//! - `POST` with the update text as the body (`application/sparql-update`).
//!
//! Reading and writing a whole graph (Graph Store HTTP Protocol), on `/store`:
//! `?graph=<iri>` names a named graph, `?default` the default graph.
//! `GET` reads it, `PUT` replaces it, `POST` adds to it, `DELETE` deletes it.
//!
//! Writing requires the bridge to be open for writing, and the write account if there is one.

use crate::dataset::Bridge;
use crate::source::{Change, Dataset, GraphFilter, Pattern, Row, Source, SourceError};
use crate::update::{self, Loaded, UpdateError};
use oxrdf::{GraphName, NamedNode, NamedOrBlankNode};
use oxrdfio::{RdfFormat, RdfParser, RdfSerializer};
use sparesults::{QueryResultsFormat, QueryResultsSerializer};
use spareval::{QueryEvaluator, QueryResults};
use spargebra::SparqlParser;

pub struct Request<'a> {
    pub method: &'a str,
    /// Path and parameters, as in the request line: `/sparql?query=…`.
    pub url: &'a str,
    pub content_type: Option<&'a str>,
    pub accept: Option<&'a str>,
    pub authorization: Option<&'a str>,
    pub body: &'a [u8],
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Response {
    pub status: u16,
    pub content_type: String,
    pub body: Vec<u8>,
    /// The address of what was just created, for the `Location` header of a 201 response.
    pub location: Option<String>,
}

/// The path of a request says which architecture answers it. Under `/greycat/`, the engine written in GCL
/// inside GreyCat answers (the GreyCat-native architecture). Elsewhere, the Oxigraph engine inside the bridge
/// answers (the embedded Oxigraph architecture). Returns this choice and the path without its prefix.
pub fn route(url: &str) -> (bool, &str) {
    match url.strip_prefix("/greycat") {
        Some(rest) if rest.starts_with('/') => (true, rest),
        _ => (false, url),
    }
}

/// Bridge settings.
#[derive(Default, Clone)]
pub struct Settings {
    /// Expected value of the `Authorization` header. `None`: no password required.
    pub authorization: Option<String>,
    /// True: the default graph of a query is the union of all graphs in the source.
    pub default_graph_is_union: bool,
    /// True: the bridge accepts writes.
    pub writable: bool,
    /// Expected value of the `Authorization` header for writing. `None`: the read value is enough.
    pub write_authorization: Option<String>,
    /// Other accounts that may read, and others that may read and write: their `Authorization` values.
    pub more_readers: Vec<String>,
    pub more_writers: Vec<String>,
    /// Address against which a relative IRI in a request is resolved: the endpoint address.
    pub base_iri: Option<String>,
    /// True: queries are evaluated by the engine of the source (the GreyCat-native architecture). The bridge
    /// is then only a front: it receives the query, passes it on unchanged and returns the response.
    pub engine_in_source: bool,
    /// Maximum size of the text of a SPARQL query or update, in bytes. 0: no limit.
    pub text_max: usize,
    /// Maximum complexity of a parsed query, in points (see `shape.rs`). 0: no limit.
    pub complexity_max: u64,
    /// Maximum depth of the tree of a parsed query (`BRIDGE_QUERY_TREE_HEIGHT_MAX`). 0: no limit.
    pub depth_max: usize,
    /// Federated query in the GreyCat-native architecture: the largest number of remote solutions written into
    /// the query (`BRIDGE_FEDERATION_SOLUTIONS_MAX`) and the largest size of the rewritten text, in bytes
    /// (`BRIDGE_FEDERATION_QUERY_TEXT_MAX_KIB`). 0: no limit.
    pub injected_max: usize,
    pub rewritten_max: usize,
}

/// Queries another SPARQL endpoint, for a federated query (`SERVICE`). Receives its address and the
/// query text, and returns the response in the SPARQL JSON results format. The rules for this outgoing call
/// (allowed instances, forwarded identity, bounds, loops) are in `federation.rs`.
pub type Remote = std::sync::Arc<
    dyn Fn(&str, &str) -> Result<crate::federation::Fetched, crate::federation::Failure>
        + Send
        + Sync,
>;

/// Says whether a text value carries all the words of a search, both written as in N-Triples.
/// GreyCat answers: word splitting exists in one place only.
/// `Err`: the search could not answer (GreyCat failed, right refused, ceiling reached). The query fails
/// with this message, instead of counting the value as lacking the words.
pub type WordsCheck = std::sync::Arc<dyn Fn(&str, &str) -> Result<bool, String> + Send + Sync>;

/// The SPARQL function of the word search: `<urn:greycat:contains>(?value, "words")`.
pub const WORDS_FUNCTION: &str = "urn:greycat:contains";

/// Passes the `SERVICE` part of a query to the endpoint it names.
struct Federation {
    remote: Remote,
    /// The instances that the query names only in `SERVICE SILENT` blocks: their failures stay silent.
    silent: Vec<String>,
    /// The first failure of another block, or of a `SILENT` block that stops the query (identity refused, call
    /// ceiling). The Oxigraph engine does not always return it: inside `MINUS`, it takes it for an absence of
    /// solutions. The query therefore fails according to what is recorded here.
    failed: std::sync::Arc<std::sync::Mutex<Option<crate::federation::Failure>>>,
}

#[derive(Debug)]
struct FederationError(String);

impl std::fmt::Display for FederationError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for FederationError {}

impl spareval::DefaultServiceHandler for Federation {
    type Error = FederationError;

    fn handle(
        &self,
        service_name: &NamedNode,
        pattern: &spargebra::algebra::GraphPattern,
        _base_iri: Option<&oxiri::Iri<String>>,
    ) -> Result<spareval::QuerySolutionIter<'static>, FederationError> {
        // The pattern to evaluate remotely becomes a SELECT query again, without a base IRI: the parser has already
        // resolved relative IRIs, and `BASE <BRIDGE_PUBLIC_URL>` would reveal the bridge address to every instance.
        // A SILENT block written inside the block becomes an empty group there (`federation::sent`).
        let query = spargebra::Query::Select {
            dataset: None,
            pattern: crate::federation::sent(pattern),
            base_iri: None,
        };
        // Only the variables of the block are kept, as in the GreyCat-native architecture (`VALUES` on
        // its variables). An extra variable returned by the instance does not join the rest of the query.
        let mut kept = Vec::new();
        pattern.on_in_scope_variable(|variable| {
            if !kept.contains(variable) {
                kept.push(variable.clone());
            }
        });
        let kept: std::sync::Arc<[spargebra::term::Variable]> = kept.into();
        let answered =
            (self.remote)(service_name.as_str(), &query.to_string()).and_then(|fetched| {
                let parsed = sparesults::QueryResultsParser::from_format(QueryResultsFormat::Json)
                    .for_reader(fetched.as_slice())
                    .map_err(|e| crate::federation::unreadable(service_name.as_str(), &e))?;
                match QueryResults::from(parsed) {
                    QueryResults::Solutions(solutions) => {
                        // All solutions are read here, before they are handed to the engine. An unreadable term is a
                        // failure of the instance (502), silenced by SILENT as in the GreyCat-native architecture. Read
                        // during evaluation, it would come out as an engine error (500), and SILENT would not silence it.
                        let read = solutions
                            .map(|solution| {
                                solution.map(|solution| {
                                    kept.iter()
                                        .map(|variable| solution.get(variable).cloned())
                                        .collect::<Vec<_>>()
                                })
                            })
                            .collect::<Result<Vec<_>, _>>()
                            .map_err(|e| {
                                crate::federation::unreadable(service_name.as_str(), &e)
                            })?;
                        // (the session accounts for the response in the memory budget until the end of the query)
                        Ok(spareval::QuerySolutionIter::from_tuples(
                            std::sync::Arc::clone(&kept),
                            read.into_iter().map(Ok),
                        ))
                    }
                    _ => Err(crate::federation::unreadable(
                        service_name.as_str(),
                        &"no solutions",
                    )),
                }
            });
        answered.map_err(|failure| {
            if failure.stops || !self.silent.iter().any(|name| name == service_name.as_str()) {
                crate::ops::locked(&self.failed, "SERVICE block failure")
                    .get_or_insert_with(|| failure.clone());
                // The query will fail, so its evaluation stops here. Inside MINUS, the engine takes this error for an
                // absence of solutions, and would evaluate the rest until the deadline.
                crate::isolate::stop_with(&failure.response());
            }
            FederationError(failure.why)
        })
    }
}

/// What a query needs besides the source: to write, and to query elsewhere.
pub struct Writing<'a> {
    /// Queries another endpoint, for `SERVICE`. `None`: federated queries are refused.
    pub remote: Option<Remote>,
    /// The instances for which the client gave an identity (`SPARQL-Service-Authorization`), normalised.
    pub identified: Vec<String>,
    /// Answers the word search function. `None`: the function returns an error.
    pub words: Option<WordsCheck>,
    /// Fetches the document of a `LOAD`.
    pub load: &'a dyn Fn(&str) -> Result<Loaded, String>,
    /// Blank node mark for this request: different for each request.
    pub mark: &'a str,
    /// Stops the evaluation of the query when raised: this is how the maximum duration holds even
    /// for a query that reads nothing from the source.
    pub cancel: Option<spareval::CancellationToken>,
    /// Maximum size of the response, in bytes. A response that exceeds it is abandoned while being
    /// written, without waiting for the evaluation to finish. 0: no ceiling.
    pub answer_max: u64,
    /// A token has already been checked for this request: `Some(true)` if it allows writing. `None`: no
    /// token, the password accounts decide.
    pub granted: Option<bool>,
}

/// A response being written, which reports its size to whoever watches it.
struct Sized {
    bytes: Vec<u8>,
    written: std::rc::Rc<std::cell::Cell<usize>>,
}

impl std::io::Write for Sized {
    fn write(&mut self, part: &[u8]) -> std::io::Result<usize> {
        self.bytes.extend_from_slice(part);
        self.written.set(self.bytes.len());
        Ok(part.len())
    }

    fn flush(&mut self) -> std::io::Result<()> {
        Ok(())
    }
}

pub(crate) fn text(status: u16, message: impl Into<String>) -> Response {
    Response {
        status,
        content_type: "text/plain; charset=utf-8".into(),
        body: message.into().into_bytes(),
        location: None,
    }
}

const RESULT_FORMATS: [(&str, QueryResultsFormat); 4] = [
    ("application/sparql-results+json", QueryResultsFormat::Json),
    ("application/sparql-results+xml", QueryResultsFormat::Xml),
    ("text/csv", QueryResultsFormat::Csv),
    ("text/tab-separated-values", QueryResultsFormat::Tsv),
];
const GRAPH_FORMATS: [(&str, RdfFormat); 3] = [
    ("application/n-triples", RdfFormat::NTriples),
    ("text/turtle", RdfFormat::Turtle),
    ("application/rdf+xml", RdfFormat::RdfXml),
];

/// The first format in `accept` that the bridge can write, otherwise the first in the table.
/// `None` if `accept` names only unknown formats.
fn pick<T: Copy>(accept: Option<&str>, table: &[(&'static str, T)]) -> Option<(&'static str, T)> {
    let Some(accept) = accept else {
        return Some(table[0]);
    };
    let mut any = false;
    for wanted in accept
        .split(',')
        .map(|a| a.split(';').next().unwrap_or("").trim())
    {
        if let Some(found) = table.iter().find(|(mime, _)| *mime == wanted) {
            return Some(*found);
        }
        any = any
            || wanted == "*/*"
            || wanted.is_empty()
            || wanted == "application/*"
            || wanted == "text/*";
    }
    any.then_some(table[0])
}

/// The 406 refusal of a query whose client accepts no format for its form: the same choice as when writing.
pub fn format_refused(query: &spargebra::Query, accept: Option<&str>) -> Result<(), Response> {
    let graph = matches!(
        query,
        spargebra::Query::Construct { .. } | spargebra::Query::Describe { .. }
    );
    let found = if graph {
        pick(accept, &GRAPH_FORMATS).is_some()
    } else {
        pick(accept, &RESULT_FORMATS).is_some()
    };
    if found {
        Ok(())
    } else {
        Err(text(406, "unsupported response format"))
    }
}

/// True for a character that XML 1.0 cannot carry, even written as `&#x1;`: control characters other than
/// tab and the two line endings, U+FFFE and U+FFFF (XML 1.0 `Char` production).
fn not_xml_char(c: char) -> bool {
    (c < ' ' && !matches!(c, '\t' | '\n' | '\r')) || c == '\u{FFFE}' || c == '\u{FFFF}'
}

/// The refusal of an XML response in which a term carries a character that XML 1.0 forbids, `None` for a writable term.
/// The Oxigraph serialisers (`sparesults`, `oxrdfxml`) copy these characters as they are, and the response (200)
/// would be unreadable for any strict XML reader. The GreyCat engine refuses them
/// (`SpWriter::not_xml`, status 406 from the bridge). The bridge does the same, with the reason and the writable formats.
fn not_xml(term: oxrdf::TermRef<'_>) -> Option<Response> {
    let (written, rest): (&str, &str) = match term {
        oxrdf::TermRef::NamedNode(n) => (n.as_str(), ""),
        oxrdf::TermRef::BlankNode(b) => (b.as_str(), ""),
        oxrdf::TermRef::Literal(l) => (l.value(), l.language().unwrap_or(l.datatype().as_str())),
    };
    let found = written
        .chars()
        .chain(rest.chars())
        .find(|&c| not_xml_char(c))?;
    let shown: String = term.to_string().chars().take(200).collect();
    Some(text(
        406,
        format!(
            "format: the value {shown} contains the character U+{:04X}, which XML 1.0 cannot carry. Ask for another format: application/sparql-results+json, text/csv or text/tab-separated-values for results, application/n-triples or text/turtle for a graph.",
            found as u32
        ),
    ))
}

/// The XML refusal of a triple, if one is needed: see `not_xml`.
fn triple_not_xml(
    subject: oxrdf::TermRef<'_>,
    predicate: oxrdf::TermRef<'_>,
    object: oxrdf::TermRef<'_>,
) -> Result<(), Response> {
    match not_xml(subject)
        .or_else(|| not_xml(predicate))
        .or_else(|| not_xml(object))
    {
        Some(refused) => Err(refused),
        None => Ok(()),
    }
}

/// The parameters of a protocol request.
#[derive(Default, Debug, PartialEq, Eq)]
struct Parameters {
    query: Option<String>,
    update: Option<String>,
    /// number of queries and updates received: more than one is an error
    count: usize,
    using_graphs: Vec<String>,
    using_named_graphs: Vec<String>,
    default_graphs: Vec<String>,
    named_graphs: Vec<String>,
}

impl Parameters {
    fn read(&mut self, encoded: &[u8]) {
        for (key, value) in form_urlencoded::parse(encoded) {
            match key.as_ref() {
                "query" => {
                    self.query = Some(value.into_owned());
                    self.count += 1;
                }
                "update" => {
                    self.update = Some(value.into_owned());
                    self.count += 1;
                }
                "using-graph-uri" => self.using_graphs.push(value.into_owned()),
                "using-named-graph-uri" => self.using_named_graphs.push(value.into_owned()),
                "default-graph-uri" => self.default_graphs.push(value.into_owned()),
                "named-graph-uri" => self.named_graphs.push(value.into_owned()),
                _ => {}
            }
        }
    }
}

fn parameters(request: &Request<'_>) -> Result<Parameters, Response> {
    let mut found = Parameters::default();
    let query_string = request.url.split_once('?').map_or("", |(_, q)| q);
    found.read(query_string.as_bytes());
    match request.method {
        "GET" => {}
        "POST" => {
            let kind = request
                .content_type
                .unwrap_or("")
                .split(';')
                .next()
                .unwrap_or("")
                .trim()
                .to_ascii_lowercase();
            match kind.as_str() {
                "application/x-www-form-urlencoded" => found.read(request.body),
                "application/sparql-query" => {
                    let body = std::str::from_utf8(request.body)
                        .map_err(|_| text(400, "the request body is not UTF-8"))?;
                    found.query = Some(body.to_owned());
                    found.count += 1;
                }
                "application/sparql-update" => {
                    let body = std::str::from_utf8(request.body)
                        .map_err(|_| text(400, "the request body is not UTF-8"))?;
                    found.update = Some(body.to_owned());
                    found.count += 1;
                }
                _ => return Err(text(415, format!("unsupported content type: {kind}"))),
            }
        }
        _ => return Err(text(405, "unsupported method: GET or POST")),
    }
    Ok(found)
}

/// True if the request is recognised with certainty as a read, or targets no endpoint. This is the only
/// classification of requests, for the write lock as for the protocol (`may_write` refuses to write what
/// it calls a read). Safe by default: on `/store`, only `GET` and `HEAD` read. On `/sparql`, a request reads only
/// if `parameters`, the protocol's own parsing, finds no update in it. Everything else counts as a write,
/// including what will be refused (405, 415). The content type is parsed once only: if the lock parsed it
/// differently, a non-breaking space before the type would let an update through without the lock.
pub fn reads(request: &Request<'_>) -> bool {
    let path = request.url.split('?').next().unwrap_or("");
    if path == "/store" || path.starts_with("/store/") {
        return matches!(request.method, "GET" | "HEAD");
    }
    path != "/sparql" || parameters(request).is_ok_and(|found| found.update.is_none())
}

/// The number of distinct graphs that an upload made with a token may name: each one is a fact given to the token.
pub const DEPOSIT_GRAPHS_MAX: usize = 1000;

fn graph(iri: &str) -> Result<NamedNode, Response> {
    NamedNode::new(iri).map_err(|e| text(400, format!("invalid graph IRI: {iri} ({e})")))
}

/// The graph that the `/store/…` path of a request names directly, under the endpoint address. It is parsed like
/// any graph IRI given another way (`graph`). Sent unparsed, the path would let GreyCat decode its `\u` escapes,
/// and `PUT /store/secre\u0074` would write into the graph `…/store/secret` under a token that
/// closes it: the token would judge an IRI other than the one written. A backslash is refused here (400).
fn designated(path: &str, base: &str) -> Result<NamedNode, Response> {
    graph(&format!(
        "{}{path}",
        base.strip_suffix("/sparql").unwrap_or(base)
    ))
}

/// The graphs that the protocol chooses for the GreyCat-native architecture (`default-graph-uri`, `named-graph-uri`,
/// `using-graph-uri`, `using-named-graph-uri`), parsed as in the embedded Oxigraph architecture before going to GreyCat.
fn dataset_read(dataset: &Dataset<'_>) -> Result<(), Response> {
    dataset
        .defaults
        .iter()
        .chain(dataset.named.iter())
        .try_for_each(|g| graph(g).map(|_| ()))
}

/// What the bridge tells the accompanying token about a request (see `tokens`). `architecture` is `oxigraph` (embedded
/// Oxigraph) or `greycat` (GreyCat-native), `client` the address of the caller, `now` the time in seconds since 1970.
/// A request that the bridge cannot parse has neither a form nor an update kind: a token that tests
/// either of them refuses it.
///
/// In the GreyCat-native architecture (`settings.engine_in_source`), the description of a SPARQL request comes from
/// the source: its engine will run it, so its engine parses it (`Source::described`). In the embedded Oxigraph
/// architecture, the bridge parses it itself.
pub fn context(
    request: &Request<'_>,
    settings: &Settings,
    source: &dyn Source,
    architecture: &str,
    client: &str,
    now: u64,
) -> crate::tokens::Context {
    let (path, query_string) = request.url.split_once('?').unwrap_or((request.url, ""));
    let mut context = crate::tokens::Context {
        operation: "read".into(),
        point: "sparql".into(),
        architecture: architecture.into(),
        method: request.method.into(),
        client: client.into(),
        now,
        ..crate::tokens::Context::default()
    };
    if path.starts_with("/store") {
        context.point = "store".into();
        if !matches!(request.method, "GET" | "HEAD" | "OPTIONS") {
            context.operation = "write".into();
        }
        // What the request does, described as for an update: `PUT` clears then adds, `DELETE` drops the graph,
        // `POST` adds. Without this, a token with `reject if update("clear")` would let `PUT` clear a graph.
        context.updates = match request.method {
            "PUT" => vec!["clear".into(), "insert".into()],
            "DELETE" => vec!["drop".into()],
            "POST" => vec!["insert".into()],
            _ => Vec::new(),
        };
        // The token judges the IRI as `store` parses and writes it. An unreadable IRI
        // targets no graph: `store` refuses it first, and the token is told the request is unreadable.
        let mut unreadable = false;
        let mut read = |iri: Result<NamedNode, Response>| {
            unreadable |= iri.is_err();
            iri.ok().map(NamedNode::into_string)
        };
        if path.len() > "/store".len() {
            // direct naming: the graph is the request address itself
            if let Some(base) = &settings.base_iri {
                context.target = read(designated(path, base));
            }
        }
        for (key, value) in form_urlencoded::parse(query_string.as_bytes()) {
            match key.as_ref() {
                "default" => context.target = Some(crate::tokens::DEFAULT_GRAPH.into()),
                "graph" => context.target = read(graph(&value)),
                _ => {}
            }
        }
        context.unreadable |= unreadable;
        if context.target.is_none() && request.method == "POST" {
            // an upload without a named target graph: in N-Quads or TriG, the body names the graphs written
            let kind = request
                .content_type
                .and_then(|k| RdfFormat::from_media_type(k.split(';').next().unwrap_or("").trim()));
            if kind.is_none_or(|format| format.supports_datasets()) {
                let address = settings
                    .base_iri
                    .clone()
                    .unwrap_or_else(|| "urn:bridge:default".to_owned());
                // (the parsed document is kept for writing: it is not parsed again)
                match update::dataset_graphs(request.body, request.content_type, &address) {
                    // (a set: a line-by-line search through a list would take a time in the square of the number of
                    // graphs)
                    Ok(graphs) => {
                        context.more_targets = graphs
                            .into_iter()
                            .map(|graph| {
                                graph.unwrap_or_else(|| crate::tokens::DEFAULT_GRAPH.to_owned())
                            })
                            .collect::<std::collections::BTreeSet<_>>()
                            .into_iter()
                            .collect()
                    }
                    Err(_) => context.unreadable = true,
                }
            } else {
                // a single-graph document: the bridge creates a new graph whose name the token cannot know.
                // It is reported as "?", like a graph taken from a variable: a token limited to some graphs refuses it.
                context.more_targets.push("?".into());
            }
        }
        return context;
    }
    let Ok(parameters) = parameters(request) else {
        context.unreadable = true;
        return context;
    };
    let text = parameters
        .query
        .as_deref()
        .or(parameters.update.as_deref())
        .unwrap_or("");
    let update = parameters.update.is_some();
    if update {
        context.operation = "write".into();
    }
    // Word search and SERVICE are first looked for in the received text, declared as soon as the word appears.
    // Too often rather than too rarely: a token can only use them to refuse.
    let mut words = uses_words(text);
    let mut service = text.to_ascii_uppercase().contains("SERVICE");
    if parameters.query.is_some() || update {
        // Who parses the text: in the embedded Oxigraph architecture the bridge, which runs it. In the GreyCat-native
        // architecture GreyCat, which runs it. The token always judges the parsing of whoever will run it, on the exact
        // text that will be sent: a text that two parsers read differently could hide a DROP from the token.
        let read = if settings.engine_in_source {
            source
                .described(&sent_to_engine(text, settings), update)
                .map_err(|_| ())
        } else {
            facts(text, update, settings)
        };
        match read {
            Ok(described) => {
                words |= described.words;
                service |= described.service;
                context.form = described.form;
                context.updates = described.updates;
                context.updates.sort_unstable();
                context.updates.dedup();
                context.more_targets = described.targets;
                context.more_targets.sort_unstable();
                context.more_targets.dedup();
            }
            Err(()) => context.unreadable = true,
        }
    }
    if words {
        context.features.push("words".into());
    }
    if service {
        context.features.push("service".into());
    }
    context
}

/// The text as it goes to the source engine in the GreyCat-native architecture: the client's text, byte for byte,
/// preceded by the base IRI of the endpoint. The same text is described for the token, then run.
fn sent_to_engine(text: &str, settings: &Settings) -> String {
    match &settings.base_iri {
        Some(base) => format!("BASE <{base}>\n{text}"),
        None => text.to_owned(),
    }
}

fn uses_words(text: &str) -> bool {
    text.contains("urn:greycat:words") || text.contains("urn:greycat:contains")
}

/// What the bridge parser (spargebra) learns from a query or an update: the embedded Oxigraph architecture. `Err`: the
/// bridge cannot parse it. Word search is also looked for in the query as rewritten by the parser: a prefix
/// (`PREFIX g: <urn:greycat:>`) is replaced there by the full IRI.
pub fn facts(
    text: &str,
    update: bool,
    settings: &Settings,
) -> Result<crate::source::Described, ()> {
    use spargebra::{GraphUpdateOperation, Query};
    let mut described = crate::source::Described {
        words: uses_words(text),
        service: text.to_ascii_uppercase().contains("SERVICE"),
        ..crate::source::Described::default()
    };
    if update {
        use spargebra::algebra::GraphTarget;
        use spargebra::term::{GraphName as Written, GraphNamePattern};
        let parsed = read_update(text, settings).map_err(|_| ())?;
        described.words |= uses_words(&parsed.to_string());
        let mut kinds: Vec<&str> = Vec::new();
        let mut graphs: Vec<String> = Vec::new();
        let default = || crate::tokens::DEFAULT_GRAPH.to_owned();
        let written = |name: &Written| match name {
            Written::NamedNode(graph) => graph.as_str().to_owned(),
            Written::DefaultGraph => default(),
        };
        let pattern = |name: &GraphNamePattern| match name {
            GraphNamePattern::NamedNode(graph) => graph.as_str().to_owned(),
            GraphNamePattern::DefaultGraph => default(),
            GraphNamePattern::Variable(_) => "?".to_owned(),
        };
        let target = |graph: &GraphTarget| match graph {
            GraphTarget::NamedNode(graph) => graph.as_str().to_owned(),
            GraphTarget::DefaultGraph => default(),
            GraphTarget::NamedGraphs | GraphTarget::AllGraphs => "*".to_owned(),
        };
        for operation in &parsed.operations {
            match operation {
                GraphUpdateOperation::InsertData { data } => {
                    kinds.push("insert");
                    graphs.extend(data.iter().map(|quad| written(&quad.graph_name)));
                }
                GraphUpdateOperation::DeleteData { data } => {
                    kinds.push("delete");
                    graphs.extend(data.iter().map(|quad| written(&quad.graph_name)));
                }
                GraphUpdateOperation::DeleteInsert { delete, insert, .. } => {
                    if !delete.is_empty() {
                        kinds.push("delete");
                    }
                    if !insert.is_empty() {
                        kinds.push("insert");
                    }
                    graphs.extend(delete.iter().map(|quad| pattern(&quad.graph_name)));
                    graphs.extend(insert.iter().map(|quad| pattern(&quad.graph_name)));
                }
                GraphUpdateOperation::Load { destination, .. } => {
                    kinds.push("load");
                    graphs.push(written(destination));
                }
                GraphUpdateOperation::Clear { graph, .. } => {
                    kinds.push("clear");
                    graphs.push(target(graph));
                }
                GraphUpdateOperation::Create { graph, .. } => {
                    kinds.push("create");
                    graphs.push(graph.as_str().to_owned());
                }
                GraphUpdateOperation::Drop { graph, .. } => {
                    kinds.push("drop");
                    graphs.push(target(graph));
                }
            }
        }
        described.updates = kinds.into_iter().map(str::to_owned).collect();
        described.targets = graphs;
    } else {
        let parsed = read_query(text, settings).map_err(|_| ())?;
        described.words |= uses_words(&parsed.to_string());
        described.form = Some(
            match parsed {
                Query::Select { .. } => "select",
                Query::Ask { .. } => "ask",
                Query::Construct { .. } => "construct",
                Query::Describe { .. } => "describe",
            }
            .into(),
        );
    }
    Ok(described)
}

/// Answers an HTTP request: SPARQL protocol on `/sparql`, whole graph on `/store`.
pub fn answer(
    request: &Request<'_>,
    source: &dyn Source,
    settings: &Settings,
    writing: &Writing<'_>,
) -> Response {
    let path = request.url.split('?').next().unwrap_or("");
    if path != "/sparql" && path != "/store" && !path.starts_with("/store/") {
        return text(404, "the endpoints are /sparql and /store");
    }
    if writing.granted.is_none() && !admitted(request.authorization, settings) {
        return text(401, "password required");
    }
    let outcome = if path.starts_with("/store") {
        crate::federation::uncalled(&writing.identified, &[])
            .and_then(|()| store(request, source, settings, writing))
    } else {
        evaluate(request, source, settings, writing)
    };
    match outcome {
        Ok(response) | Err(response) => response,
    }
}

/// The service description (SPARQL 1.1 Service Description): what the endpoint can do,
/// the formats it returns and the graphs it holds.
fn describe(
    request: &Request<'_>,
    source: &dyn Source,
    settings: &Settings,
) -> Result<Response, Response> {
    const SD: &str = "http://www.w3.org/ns/sparql-service-description#";
    const FORMATS: &str = "http://www.w3.org/ns/formats/";
    // GreyCat not answering is a GreyCat outage (502), not a bridge error
    let failed = |e: &dyn std::fmt::Display| failed_as("the description failed", e);
    let Some((mime, format)) = pick(
        request.accept,
        &[GRAPH_FORMATS[1], GRAPH_FORMATS[0], GRAPH_FORMATS[2]],
    ) else {
        return Err(text(406, "unsupported response format"));
    };
    let node = |iri: String| NamedNode::new(iri).map_err(|e| failed(&e));
    let sd = |name: &str| node(format!("{SD}{name}"));
    let kind = node("http://www.w3.org/1999/02/22-rdf-syntax-ns#type".into())?;
    let service = oxrdf::BlankNode::new("service").map_err(|e| failed(&e))?;
    let dataset = oxrdf::BlankNode::new("dataset").map_err(|e| failed(&e))?;
    let default = oxrdf::BlankNode::new("default").map_err(|e| failed(&e))?;
    let mut triples: Vec<oxrdf::Triple> = vec![oxrdf::Triple::new(
        service.clone(),
        kind.clone(),
        sd("Service")?,
    )];
    if let Some(endpoint) = &settings.base_iri {
        triples.push(oxrdf::Triple::new(
            service.clone(),
            sd("endpoint")?,
            node(endpoint.clone())?,
        ));
    }
    triples.push(oxrdf::Triple::new(
        service.clone(),
        sd("supportedLanguage")?,
        sd("SPARQL11Query")?,
    ));
    if settings.writable {
        triples.push(oxrdf::Triple::new(
            service.clone(),
            sd("supportedLanguage")?,
            sd("SPARQL11Update")?,
        ));
    }
    for name in [
        "SPARQL_Results_JSON",
        "SPARQL_Results_XML",
        "SPARQL_Results_CSV",
        "SPARQL_Results_TSV",
        "N-Triples",
        "Turtle",
        "RDF_XML",
    ] {
        triples.push(oxrdf::Triple::new(
            service.clone(),
            sd("resultFormat")?,
            node(format!("{FORMATS}{name}"))?,
        ));
    }
    if settings.writable {
        for name in ["N-Triples", "Turtle", "RDF_XML"] {
            triples.push(oxrdf::Triple::new(
                service.clone(),
                sd("inputFormat")?,
                node(format!("{FORMATS}{name}"))?,
            ));
        }
    }
    if settings.default_graph_is_union {
        triples.push(oxrdf::Triple::new(
            service.clone(),
            sd("feature")?,
            sd("UnionDefaultGraph")?,
        ));
    }
    triples.push(oxrdf::Triple::new(
        service.clone(),
        sd("defaultDataset")?,
        dataset.clone(),
    ));
    triples.push(oxrdf::Triple::new(
        dataset.clone(),
        kind.clone(),
        sd("Dataset")?,
    ));
    triples.push(oxrdf::Triple::new(
        dataset.clone(),
        sd("defaultGraph")?,
        default.clone(),
    ));
    triples.push(oxrdf::Triple::new(default, kind.clone(), sd("Graph")?));
    for (number, name) in source
        .graphs()
        .map_err(|e| failed(&e))?
        .into_iter()
        .enumerate()
    {
        let named = oxrdf::BlankNode::new(format!("graph{number}")).map_err(|e| failed(&e))?;
        triples.push(oxrdf::Triple::new(
            dataset.clone(),
            sd("namedGraph")?,
            named.clone(),
        ));
        triples.push(oxrdf::Triple::new(
            named.clone(),
            kind.clone(),
            sd("NamedGraph")?,
        ));
        triples.push(oxrdf::Triple::new(named, sd("name")?, node(name)?));
    }
    let mut writer = RdfSerializer::from_format(format).for_writer(Vec::new());
    for triple in &triples {
        writer.serialize_triple(triple).map_err(|e| failed(&e))?;
    }
    Ok(Response {
        status: 200,
        content_type: mime.into(),
        body: writer.finish().map_err(|e| failed(&e))?,
        location: None,
    })
}

/// The front of the GreyCat-native architecture: the query goes unchanged to the source engine, which answers
/// in JSON. The front does not parse SPARQL. It only rewrites the response in the requested format.
/// The status of a refusal from the source engine: 400 for what it cannot parse, 500 for what it has
/// parsed but could not do (it marks these with "execution:").
///
/// `writing`: the call was writing. Refusals specific to a write (closed graph, conflicting write) are recognised
/// only there: a read never receives "nothing was written".
/// What GreyCat says when the object cache of its worker is full: an exhausted resource, not a malformed
/// request. The bridge therefore returns 503, as for `NO_ROOM`, and not 400.
const OUT_OF_CACHE: &str = "ran out of cache space";

/// The refusal of a request that GreyCat could not run for lack of cache: a fixed text, with the detail in the log.
/// The GreyCat message does not go to the client: the function name and the cache size of each worker
/// ("used 15374432 target 14222222") reveal the size of the instance.
fn cache_full(what: &str, message: &str) -> Option<Response> {
    if !message.contains(OUT_OF_CACHE) {
        return None;
    }
    crate::ops::warn(&format!("{what}: GreyCat is short of cache: {message}"));
    Some(text(503, format!("{what}: {CACHE_FULL}")))
}

/// What the client reads when GreyCat is short of cache.
pub const CACHE_FULL: &str = "GreyCat does not have enough cache for this request, nothing was written. Send a write in several parts, or ask for less. The detail is in the bridge's log.";

fn refusal(e: &SourceError, writing: bool) -> u16 {
    if let Some((status, _)) = write_held_off(&e.0).filter(|_| writing) {
        status
    } else if ceiling_passed(greycat_said(&e.0)) {
        // a read request carrying an IRI too long for GreyCat: a refusal of the request, never a 500
        400
    } else if denied(&e.0) {
        403
    } else if e.0.contains(crate::source::NO_ROOM) || e.0.contains(OUT_OF_CACHE) {
        503
    } else if e.0.contains(crate::source::UNREACHABLE)
        || e.0.contains(crate::source::ACCOUNT_REFUSED)
    {
        // GreyCat did not receive or did not finish the call, or refuses the bridge account: an outage, not a malformed request
        502
    } else if too_long(&e.0) {
        504
    } else if e
        .0
        .contains("execution: SERVICE is not supported by this engine")
    {
        // a federated query sent to GreyCat with federation off: the query is refused
        400
    } else if e.0.contains("\"message\":\"execution: ")
        || e.0.starts_with("execution: ")
        || e.0.contains(" execution: ")
        || e.0.contains(crate::source::TOO_MUCH)
    {
        500
    // GreyCat's refusal of the request (`greycat::call_raw` keeps " : HTTP " before GreyCat's status), or a request
    // this source cannot carry out (`SourceError::cannot`): the request is refused
    } else if e.0.contains(" : HTTP 4") || e.0.starts_with(crate::source::CANNOT) {
        400
    } else {
        // GreyCat did not answer, or answered with an error that is not a refusal of the request
        502
    }
}

/// The status of a request that the bridge engine could not finish: 504 if it took too long, 500 otherwise.
pub(crate) fn failure(e: &dyn std::fmt::Display) -> Response {
    failed_as("the query failed", e)
}

/// What the bridge says about a write that conflicts with another one: nothing is written, the client replays it.
pub const CONFLICTING: &str = "conflicting write with another write to the same graph";
/// What the bridge says about a write to a graph that its loader holds during a reload.
pub const HELD: &str = "graph held by a bulk load";

/// GreyCat write refusals that are neither a client fault nor an outage:
/// - two writes to the same graph overlapped. GreyCat refuses the one that finishes second, at the end of its
///   transaction, with its own message ("incompatible fusion", "fusion error"): 409, to be replayed;
/// - the loader holds the graph, closed to writes, during a reload (`HELD_BY_BULK_LOAD`): 503;
/// - a text literal carries more distinct words than the ceiling of the GreyCat word index
///   (`TRIPLESTORE_WORDS_PER_LITERAL_MAX`, "literal with too many words"): 413, since sent again as is it would be
///   refused again. Without a ceiling, a single literal of 5 million words would hold the write lock far beyond its
///   bound on its removal;
/// - a `LOAD` sent to the GreyCat engine (the GreyCat-native architecture), which fetches no document from an
///   IRI ("LOAD is not supported by this engine"): 501, with a fixed text. The GreyCat message carried the name
///   of an internal function and its HTTP status, and the bridge returned 500.
///
/// Returns the status and the sentence to say, without the raw GreyCat message.
pub fn write_held_off(message: &str) -> Option<(u16, String)> {
    let message = greycat_said(message);
    if iri_too_long(message) {
        return Some((400, IRI_REFUSED.to_string()));
    }
    if message.starts_with(crate::source::LANG_TOO_LONG) {
        return Some((400, LANGUAGE_TOO_LONG.to_string()));
    }
    if message.starts_with(TOO_MANY_GRAPHS) {
        return Some((413, "too many graphs: the write would create a graph beyond the GreyCat ceiling on the number of graphs (TRIPLESTORE_GRAPHS_MAX). Nothing was written. Write to an existing graph, delete some graphs, or raise the ceiling.".to_string()));
    }
    if message.starts_with(GRAPH_CREATIONS_TOO_FAST) {
        return Some((429, GRAPH_CREATIONS_TOLD.to_string()));
    }
    if message.starts_with(HASH_COLLISION) {
        return Some((400, "name refused: a graph name or a written term has both hashes of two names or terms already stored, and would be taken for one of them. Nothing was written. Choose another name.".to_string()));
    }
    if message.starts_with(LOAD_UNSUPPORTED) {
        return Some((501, "LOAD is not supported by the GreyCat engine, which fetches no document from an IRI. Nothing was written. Upload the document through /greycat/store, or run this LOAD through /sparql.".to_string()));
    }
    if let Some(rest) = message.strip_prefix(TOO_MANY_WORDS) {
        let ceiling: String = rest
            .chars()
            .take_while(char::is_ascii_digit)
            .take(12)
            .collect();
        let ceiling = if ceiling.is_empty() {
            String::new()
        } else {
            format!(" ({ceiling})")
        };
        return Some((
            413,
            format!(
                "literal refused: a text literal carries more distinct words than the ceiling of the GreyCat word index{ceiling}, setting TRIPLESTORE_WORDS_PER_LITERAL_MAX. Nothing was written. Split the text into several literals."
            ),
        ));
    }
    if message.starts_with("graph ") && message.contains(HELD_BY_BULK_LOAD) {
        return Some((
            503,
            format!(
                "{HELD}: a reload of this graph is under way, nothing was written. Try again later."
            ),
        ));
    }
    if message.starts_with("incompatible fusion") || message.starts_with("fusion error") {
        return Some((
            409,
            format!(
                "{CONFLICTING}: nothing was written. Replay the same write after a short random wait."
            ),
        ));
    }
    None
}

/// What the bridge says about a write refused for an IRI that is too long, by the bridge before any send or by GreyCat:
/// a fixed text, which does not quote the IRI.
pub const IRI_REFUSED: &str = "IRI refused: an IRI or a blank node label exceeds the IRI length ceiling (BRIDGE_IRI_MAX_BYTES, to keep equal to the GreyCat TRIPLESTORE_IRI_MAX_BYTES). Nothing was written.";

/// What the bridge says about a write refused for a language tag that is too long (`source::LANG_MAX`), by the bridge
/// before any send or by GreyCat: a fixed text, which does not quote the tag.
pub const LANGUAGE_TOO_LONG: &str =
    "language tag refused: a language tag exceeds 64 bytes. Nothing was written.";

/// True when a refusal, already stripped of its surroundings (`greycat_said`), is that of an IRI that is too long.
fn iri_too_long(said: &str) -> bool {
    said.starts_with(crate::source::IRI_TOO_LONG) || said.starts_with(crate::source::LABEL_TOO_LONG)
}

/// True when a refusal is that of an IRI or a language tag that is too long: a refusal of the request, 400.
fn ceiling_passed(said: &str) -> bool {
    iri_too_long(said) || said.starts_with(crate::source::LANG_TOO_LONG)
}

/// What GreyCat says, after `graph <name>`, of a write to a graph its loader holds (`Graph::writable` on the server).
pub const HELD_BY_BULK_LOAD: &str = " is held by a bulk load";

/// The start of the GreyCat refusal for a literal that exceeds the word index ceiling (`Words::TOO_MANY` on the server).
pub const TOO_MANY_WORDS: &str = "literal with too many words: more than ";

/// The start of the GreyCat refusal for a new graph beyond the ceiling on the number of graphs (`Graph::TOO_MANY` on the
/// server, setting `TRIPLESTORE_GRAPHS_MAX`).
pub const TOO_MANY_GRAPHS: &str = "too many graphs: ";

/// The start of the GreyCat refusal for a new graph beyond the graph creation rate of accounts without
/// `load` (`Graph::TOO_FAST` on the server, setting `TRIPLESTORE_GRAPH_CREATIONS_PER_MINUTE`).
pub const GRAPH_CREATIONS_TOO_FAST: &str = "too many graph creations: ";
/// What the bridge says about it (429, `Retry-After` of one minute).
pub const GRAPH_CREATIONS_TOLD: &str = "too many graphs created: in the last minute, the bridge accounts created as many graphs as the GreyCat rate allows (TRIPLESTORE_GRAPH_CREATIONS_PER_MINUTE). Nothing was written. Try again in a minute. A write that creates more graphs than the rate never goes through: split it, or load it with the loaders.";

/// The start of the GreyCat refusal for a graph name or a term that meets both hashes of another one
/// (`Graph::TWINS_MET` on the server).
pub const HASH_COLLISION: &str = "hash collision: ";

/// The start of the refusal of a `LOAD` by the GreyCat engine (`update.gcl` on the server).
pub const LOAD_UNSUPPORTED: &str = "LOAD is not supported by this engine";

/// What GreyCat says in a call failure (`function : HTTP 400 {"message":"execution: …`), without its surroundings.
/// A refusal is recognised at the start of what GreyCat says, never in the middle: a client who writes these words in
/// its query would see them quoted by a parse error, and would wrongly receive a 409, a 413 or a 503.
pub(crate) fn greycat_said(message: &str) -> &str {
    let said = message.find(" : HTTP ").map_or(message, |at| {
        message[at + 8..]
            .trim_start_matches(|c: char| c.is_ascii_digit())
            .trim_start()
    });
    let said = said.strip_prefix("{\"message\":\"").unwrap_or(said);
    said.strip_prefix("execution: ").unwrap_or(said)
}

/// True when a message is a refusal for a right the token does not give (`source::DENIED`): the bridge's own refusal,
/// or GreyCat's (`execution: permission denied: …`). Recognised at the start of the message only: a native GreyCat
/// or library message that carries these words elsewhere, for example in a quoted value, is not a 403.
fn denied(message: &str) -> bool {
    greycat_said(message).starts_with(crate::source::DENIED)
}

/// The status of a failed `LOAD` document (`update::LOAD_FAILED`): 502, a third party's failure, except for a fetch
/// that could not even start because the request had already reached its maximum duration (`source::time_left`):
/// 504, like every other request stopped at its deadline.
fn load_failure_status(message: &str) -> u16 {
    let late = message
        .strip_prefix(update::LOAD_FAILED)
        .and_then(|rest| rest.strip_prefix(": "))
        .is_some_and(|rest| rest.starts_with(crate::source::TOO_LONG));
    if late { 504 } else { 502 }
}

/// True when a message is a stop at the deadline (`source::TOO_LONG`): the bridge's own, or GreyCat's
/// (`execution: deadline exceeded: …`), or GreyCat's own deadline (`GREYCAT_REQUEST_TTL`), which answers 503 with
/// `{"message":"timeout","stack":[…]}` (GreyCat 8.4.666's answer, for a query and for an update). Recognised at
/// the start of the message only, as for `denied`; GreyCat's own deadline, as the whole of what it said.
fn too_long(message: &str) -> bool {
    greycat_said(message).starts_with(crate::source::TOO_LONG) || greycat_timed_out(message)
}

/// What follows the first ` : HTTP ` in the error of a call GreyCat's own deadline (`GREYCAT_REQUEST_TTL`) stopped,
/// as `GreyCat::call_raw` writes it: the status, then GreyCat's message, `timeout`, without its call stack
/// (`refusal_of`).
const GREYCAT_TIMEOUT: &str = "503 timeout";

/// True when the whole of what GreyCat said, after the first ` : HTTP `, is its own deadline: never a refusal whose
/// quoted text happens to end with these words. The note that the call of a write never left (`; ` then
/// `greycat::NOT_SENT`), which the embedded architecture adds when a read of an update fails, is not part of what
/// GreyCat said: GreyCat's deadline during that read stays a 504.
fn greycat_timed_out(message: &str) -> bool {
    let not_sent = format!("; {}", crate::greycat::NOT_SENT);
    let message = message.strip_suffix(not_sent.as_str()).unwrap_or(message);
    message
        .split_once(" : HTTP ")
        .is_some_and(|(_, said)| said == GREYCAT_TIMEOUT)
}

/// The start of what `load_api::apply_within` says when stopped at its deadline (`Loader::LATE` on the server): GreyCat
/// wrote nothing from the call.
pub const GREYCAT_LATE: &str = "write deadline passed: ";

/// True when GreyCat stopped a write at the deadline it received from the bridge (`load_api::apply_within`).
pub fn stopped_by_greycat_deadline(message: &str) -> bool {
    greycat_said(message).starts_with(GREYCAT_LATE)
}

/// The response to a source failure, for everything the bridge does with it: query, graph read,
/// write, description. The status says what is at fault: 403 a right, 504 the duration, 503 memory room,
/// 502 GreyCat not answering, 500 the rest. All paths go through here: if each one chose its own status,
/// a stopped GreyCat would give 502 to a read and 500 to a write.
fn failed_as(what: &str, e: &dyn std::fmt::Display) -> Response {
    let message = e.to_string();
    if let Some(full) = cache_full(what, &message) {
        return full;
    }
    if denied(&message) {
        return text(403, format!("{what}: {message}"));
    }
    // stopped by the source at the deadline, or by the engine when the evaluation was interrupted
    if too_long(&message) || message.to_ascii_lowercase().contains("cancel") {
        return text(
            504,
            format!(
                "{what}: {}: the query reached its maximum duration",
                crate::source::TOO_LONG
            ),
        );
    }
    if message.contains(crate::source::NO_ROOM) {
        return text(503, format!("{what}: {message}"));
    }
    // a GreyCat outage is not a bridge error: 502, so that the counters tell them apart
    if message.contains(crate::source::UNREACHABLE)
        || message.contains(crate::source::ACCOUNT_REFUSED)
    {
        return text(502, format!("{what}: {message}"));
    }
    text(500, format!("{what}: {message}"))
}

/// The same, for a call that writes. Refusals specific to a write (graph closed for a reload,
/// conflicting write) are recognised only there. And a write stopped at the deadline may have gone through: GreyCat may still
/// apply it, and the client must know this before replaying it. GreyCat's own deadline rolls the write back
/// (`greycat::refused_before_commit`): its 504 does not say that the write may have gone through.
pub(crate) fn failed_writing(what: &str, e: &dyn std::fmt::Display) -> Response {
    let message = e.to_string();
    if let Some((status, told)) = write_held_off(&message) {
        return text(status, format!("{what}: {told}"));
    }
    if greycat_timed_out(&message) {
        return failed_as(what, e);
    }
    may_have_gone(failed_as(what, e))
}

/// What the bridge says about a write whose outcome it does not know.
pub const MAY_HAVE_GONE: &str = "The write may have gone through: GreyCat may still apply it. Read it back before replaying it.";

/// A write stopped at the deadline (504), or to which GreyCat did not answer properly (502), may have gone through:
/// its response warns of it. GreyCat may apply the write and then cut the connection, answer with HTML or exceed the
/// timeout of a call: a plain "502, GreyCat does not answer the bridge" would make the client confidently replay an
/// applied write. The bridge does not know whether GreyCat received the call: it states this in all these cases,
/// a stopped GreyCat included.
fn may_have_gone(mut failed: Response) -> Response {
    // a call that never left is reported as such (`greycat::NOT_SENT`), without "may have gone through"
    let not_sent = failed
        .body
        .windows(crate::greycat::NOT_SENT.len())
        .any(|window| window == crate::greycat::NOT_SENT.as_bytes());
    if (failed.status == 504 || failed.status == 502) && !not_sent {
        failed
            .body
            .extend_from_slice(format!(". {MAY_HAVE_GONE}").as_bytes());
    }
    failed
}

/// A response larger than the ceiling is not sent: the client receives 500 and knows why.
pub fn capped(response: Response, answer_max: u64) -> Response {
    if response.body.len() as u64 > answer_max {
        return text(
            500,
            format!(
                "{}: the response is {} bytes, the ceiling is {answer_max}. Add LIMIT, or ask for less.",
                crate::source::TOO_MUCH,
                response.body.len()
            ),
        );
    }
    response
}

/// The full health check: the bridge answers, and GreyCat answers the bridge.
/// The response says neither where GreyCat is nor under which account the bridge talks to it: it is readable without an account.
/// The reason for a failure is returned separately, for the log.
pub fn health(source: &dyn Source) -> (Response, Option<String>) {
    match source.graphs() {
        // (not the number of graphs: this page is readable without an account, and the count would include closed graphs)
        Ok(_) => (
            text(200, "SPARQL bridge running, GreyCat reachable\n"),
            None,
        ),
        Err(e) => (text(503, "GreyCat does not answer the bridge\n"), Some(e.0)),
    }
}

/// `from_sources`: the text was rewritten with values returned by other instances (`federation::rewritten`).
/// A failure is then reported by `federation::failed_in_calculation`, as in the embedded Oxigraph architecture.
fn facade(
    request: &Request<'_>,
    source: &dyn Source,
    settings: &Settings,
    parameters: &Parameters,
    query_text: &str,
    from_sources: bool,
) -> Result<Response, Response> {
    // The query goes out as the client wrote it. With a token, GreyCat described this same text for the token
    // (`context`): the token judged the parsing of whoever runs it.
    let sent = sent_to_engine(query_text, settings);
    // the engine refuses a malformed query, or one that uses what it does not support yet: 400 in both cases
    let dataset = Dataset {
        defaults: &parameters.default_graphs,
        named: &parameters.named_graphs,
    };
    dataset_read(&dataset)?;
    // the format: the one the client accepts, for results and for a graph. GreyCat writes the response.
    let formats = crate::source::Formats {
        results: pick(request.accept, &RESULT_FORMATS).map_or("", |(mime, _)| mime),
        graph: pick(request.accept, &GRAPH_FORMATS).map_or("", |(mime, _)| mime),
    };
    let written = source
        .query(&sent, settings.default_graph_is_union, dataset, formats)
        .map_err(|e| {
            // A GreyCat refusal of a text rewritten with values from a source may come from these values. Its status
            // cannot be read from its message, which quotes them.
            if from_sources {
                return crate::federation::failed_in_calculation(&e);
            }
            if let Some(at) = e.0.find(crate::source::NO_FORMAT) {
                // a value that XML cannot carry (`SpWriter::not_xml`): the GreyCat reason is returned as is,
                // with the writable formats (the same refusal as in the embedded Oxigraph architecture)
                if e.0.contains("XML 1.0") {
                    return text(
                        406,
                        format!("format: {}", &e.0[at + crate::source::NO_FORMAT.len()..]),
                    );
                }
                return text(406, "unsupported response format");
            }
            // GreyCat did not answer, not in time, or answered nonsense: this is not a refusal of the query by the engine
            if e.0.contains(crate::source::UNREACHABLE)
                || e.0.contains(crate::source::ACCOUNT_REFUSED)
                || too_long(&e.0)
                || e.0.contains(crate::source::NO_ROOM)
            {
                return failed_as("the query failed", &e);
            }
            if let Some(full) = cache_full("the query failed", &e.0) {
                return full;
            }
            text(
                refusal(&e, false),
                format!("query refused by the engine: {e}"),
            )
        })?;
    // the engine response: its content type on the first line, then the text, returned as is
    let Some(end) = written.find('\n') else {
        return Err(text(
            500,
            "unreadable engine response: content type missing",
        ));
    };
    // the first line is removed in place: the response is not copied once more
    let mut body = written;
    let mime = body[..end].to_owned();
    body.drain(..=end);
    Ok(Response {
        status: 200,
        content_type: mime,
        body: body.into_bytes(),
        location: None,
    })
}

/// Checks that a write is allowed for this request.
fn may_write(
    request: &Request<'_>,
    settings: &Settings,
    writing: &Writing<'_>,
) -> Result<(), Response> {
    if reads(request) {
        // (unreachable: it would be a write that the write lock did not see)
        return Err(text(
            500,
            "internal bridge error: write from a request classified as a read",
        ));
    }
    if !settings.writable {
        return Err(text(403, "this endpoint is not open for writing"));
    }
    match writing.granted {
        // a checked token decides alone
        Some(true) => return Ok(()),
        Some(false) => return Err(text(403, "this token does not allow writing")),
        None => {}
    }
    match write_refused(request.authorization, settings) {
        Some(reason) => Err(text(403, reason)),
        None => Ok(()),
    }
}

/// The reason why this password account does not write on this endpoint, if there is one. It is read
/// from the headers: a refused write is refused before its body is read.
pub fn write_refused(authorization: Option<&str>, settings: &Settings) -> Option<&'static str> {
    if !settings.writable {
        return Some("this endpoint is not open for writing");
    }
    let writers = settings
        .write_authorization
        .iter()
        .chain(&settings.more_writers);
    if (settings.write_authorization.is_some() || !settings.more_writers.is_empty())
        && !one_of(authorization, writers)
    {
        return Some("this account cannot write");
    }
    // an account declared for reading never writes, even when no write account is set
    if one_of(authorization, settings.more_readers.iter()) {
        return Some("this account cannot write");
    }
    None
}

/// Compares two texts in a time that does not depend on where they differ: a password cannot
/// be guessed by measuring how long the refusal takes.
pub(crate) fn same(a: &str, b: &str) -> bool {
    let (a, b) = (a.as_bytes(), b.as_bytes());
    let mut different = a.len() ^ b.len();
    for i in 0..a.len().max(b.len()) {
        different |= usize::from(a.get(i).copied().unwrap_or(0) ^ b.get(i).copied().unwrap_or(0));
    }
    different == 0
}

fn one_of<'a>(given: Option<&str>, expected: impl Iterator<Item = &'a String>) -> bool {
    let Some(given) = given else { return false };
    // every value is compared, even after one that matches
    expected.fold(false, |found, value| same(given, value) | found)
}

/// True if the caller may read: the bridge has no account set, or the call presents one of them.
pub fn admitted(authorization: Option<&str>, settings: &Settings) -> bool {
    let all = settings
        .authorization
        .iter()
        .chain(&settings.write_authorization)
        .chain(&settings.more_readers)
        .chain(&settings.more_writers);
    let open = settings.authorization.is_none()
        && settings.more_readers.is_empty()
        && settings.more_writers.is_empty();
    open || one_of(authorization, all)
}

/// Reads a list of accounts: `name:right:password`, one per line or separated by semicolons.
/// The right is `read` (read) or `write` (write). Returns the expected values of the `Authorization` header,
/// readers then writers.
pub fn accounts(list: &str) -> Result<(Vec<String>, Vec<String>), String> {
    use base64::Engine;
    let (mut readers, mut writers) = (Vec::new(), Vec::new());
    for (number, entry) in list
        .split(['\n', ';'])
        .map(str::trim)
        .filter(|entry| !entry.is_empty())
        .enumerate()
    {
        let mut parts = entry.splitn(3, ':');
        let (Some(name), Some(right), Some(password)) = (parts.next(), parts.next(), parts.next())
        else {
            return Err(format!(
                "account {}: the form is name:right:password",
                number + 1
            ));
        };
        if name.is_empty() || password.is_empty() {
            return Err(format!("account {}: empty name or password", number + 1));
        }
        // at least 32 characters, 8 of them different (the name is given, never the password)
        crate::config::account_password(&format!("account {} ({name})", number + 1), password)?;
        let value = format!(
            "Basic {}",
            base64::engine::general_purpose::STANDARD.encode(format!("{name}:{password}"))
        );
        match right {
            "read" => readers.push(value),
            "write" => writers.push(value),
            other => {
                return Err(format!(
                    "account {name}: the right \"{other}\" is neither read nor write"
                ));
            }
        }
    }
    Ok((readers, writers))
}

fn write(source: &dyn Source, changes: &[Change]) -> Result<(), Response> {
    if changes.is_empty() {
        return Ok(());
    }
    replayed(REPLAY_FIRST, || {
        crate::isolate::sending(changes, || source.apply(changes))
    })
    .map_err(|e| failed_writing("the write failed", &e))
}

/// The number of times a conflicting write is replayed, and the first wait before replaying it.
const REPLAYS: u32 = 4;
const REPLAY_FIRST: std::time::Duration = std::time::Duration::from_millis(25);

/// Makes a write in GreyCat, and replays it if GreyCat refuses it because it conflicted with another write to the same
/// graph (`write_held_off`, 409): GreyCat then says that nothing was written, and that replaying it is enough.
///
/// The bridge orders only the writes of the embedded Oxigraph architecture, among themselves (write lock,
/// `listen.rs`). A write of the GreyCat-native architecture, or of the loader, goes out when it arrives: if it conflicts
/// with another one in the same graph, GreyCat refuses one of them, and the replay is the bridge's response to this refusal.
/// Without it, the client would receive 409 and would have to replay itself. An update of the embedded Oxigraph
/// architecture is evaluated again at each replay (see `run_update`).
///
/// At most four replays, after a random wait that triples each time (between one and two times 25, 75,
/// 225 then 675 ms: 2 s of waiting in all at worst), and never beyond the deadline of the request. The write is
/// redone in full at each replay: the worst case therefore lasts 2 s plus five times the write duration. A graph closed
/// for a reload (503) is not replayed: it stays closed for a long time. Any other error is returned as is.
fn replayed(
    first: std::time::Duration,
    write: impl Fn() -> Result<(), SourceError>,
) -> Result<(), SourceError> {
    replayed_counting(first, write, &REPLAYS_HERE)
}

/// The replays made in this process: the bridge itself, or an compute process, which reports its count to the
/// bridge with its response. Read by `/metrics`: frequent replays mean that several clients write at the same time
/// to the same graph.
pub static REPLAYS_HERE: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);

thread_local! {
    /// Says whether the token of the request handled by this thread is still valid: asked before each replay.
    static STILL_VALID: std::cell::RefCell<Option<Box<dyn Fn() -> bool>>> = const { std::cell::RefCell::new(None) };
}

/// Handles a token request: before each replay of a conflicting write, `valid` judges the token again. Judged only at
/// the start, the token would let a replay go out after its expiry date.
pub fn under_token<T>(valid: Option<Box<dyn Fn() -> bool>>, work: impl FnOnce() -> T) -> T {
    let before = STILL_VALID.with(|held| held.replace(valid));
    let done = work();
    STILL_VALID.with(|held| held.replace(before));
    done
}

fn replayed_counting(
    first: std::time::Duration,
    write: impl Fn() -> Result<(), SourceError>,
    replays: &std::sync::atomic::AtomicU64,
) -> Result<(), SourceError> {
    let mut wait = first;
    for replay in 0.. {
        let refused = match write() {
            Err(refused)
                if replay < REPLAYS && matches!(write_held_off(&refused.0), Some((409, _))) =>
            {
                refused
            }
            done => return done,
        };
        // drawn at random between one and two times the wait: two writes refused together do not come back together
        let drawn = std::hash::BuildHasher::hash_one(
            &std::collections::hash_map::RandomState::new(),
            replay,
        ) % 1000;
        let pause = wait + wait.mul_f64(drawn as f64 / 1000.0);
        // the request deadline is too close to wait: the refusal is returned
        if crate::source::time_left(pause * 2).map_or(true, |left| left < pause * 2) {
            return Err(refused);
        }
        crate::ops::warn(&format!(
            "conflicting write in GreyCat, nothing was written: replayed in {} ms (replay {} of {REPLAYS})",
            pause.as_millis(),
            replay + 1
        ));
        replays.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
        std::thread::sleep(pause);
        // the token may have expired during the refused write or during the wait: nothing is replayed, the 409 is returned
        if !STILL_VALID.with(|held| held.borrow().as_ref().is_none_or(|valid| valid())) {
            return Err(refused);
        }
        wait *= 3;
    }
    unreachable!("the loop always returns a result")
}

/// A query parser that resolves relative IRIs against the endpoint address.
/// The text of a query or an update does not exceed its maximum size. The parser goes down one level
/// per nesting: this size, with the stack of the workers, bounds its descent.
fn short_enough(written: &str, settings: &Settings) -> Result<(), Response> {
    if settings.text_max > 0 && written.len() > settings.text_max {
        return Err(text(
            413,
            format!(
                "SPARQL text of {} bytes, the ceiling is {} (BRIDGE_QUERY_TEXT_MAX_KIB). To load data, send a document instead of an update.",
                written.len(),
                settings.text_max
            ),
        ));
    }
    Ok(())
}

/// Parses a query, and refuses one whose shape exceeds the ceilings, before any plan is computed. In an
/// compute process, parsing is timed, and done only once (see `read`).
pub fn read_query(written: &str, settings: &Settings) -> Result<spargebra::Query, Response> {
    short_enough(written, settings)?;
    crate::parse::query(written, || {
        let query = parser(settings)?
            .parse_query(written)
            .map_err(|e| text(400, format!("malformed query: {e}")))?;
        match crate::shape::Shape::of_query(&query)
            .over(settings.complexity_max, settings.depth_max)
        {
            Some(reason) => Err(text(400, reason)),
            None => Ok(query),
        }
    })
}

/// Parses an update, under the same ceilings.
pub fn read_update(written: &str, settings: &Settings) -> Result<spargebra::Update, Response> {
    short_enough(written, settings)?;
    crate::parse::update(written, || {
        let update = parser(settings)?
            .parse_update(written)
            .map_err(|e| text(400, format!("malformed update: {e}")))?;
        match crate::shape::Shape::of_update(&update)
            .over(settings.complexity_max, settings.depth_max)
        {
            Some(reason) => Err(text(400, reason)),
            None => Ok(update),
        }
    })
}

fn parser(settings: &Settings) -> Result<SparqlParser, Response> {
    match &settings.base_iri {
        Some(base) => SparqlParser::new()
            .with_base_iri(base.as_str())
            .map_err(|e| text(500, format!("invalid base IRI: {e}"))),
        None => Ok(SparqlParser::new()),
    }
}

/// True if the text of an update chooses its dataset itself, with `USING` or `WITH`.
fn names_its_dataset(update_text: &str) -> bool {
    let mut bare = String::new();
    let (mut in_iri, mut in_string, mut in_comment) = (false, None::<char>, false);
    for c in update_text.chars() {
        if in_comment {
            in_comment = c != '\n';
        } else if let Some(quote) = in_string {
            if c == quote {
                in_string = None;
            }
        } else if in_iri {
            in_iri = c != '>';
        } else if c == '#' {
            in_comment = true;
        } else if c == '"' || c == '\'' {
            in_string = Some(c);
        } else if c == '<' {
            in_iri = true;
        } else {
            bare.push(c.to_ascii_uppercase());
        }
    }
    bare.split(|c: char| !c.is_ascii_alphanumeric() && c != '_' && c != ':')
        .any(|word| word == "USING" || word == "WITH")
}

/// The refusal of an update that carries a `SERVICE` block, the same in both architectures.
const UPDATE_WITH_SERVICE: &str = "update refused: a SERVICE block is not allowed in an update. Only a read queries another instance.";

fn run_update(
    request: &Request<'_>,
    source: &dyn Source,
    settings: &Settings,
    writing: &Writing<'_>,
    parameters: &Parameters,
    update_text: &str,
) -> Result<Response, Response> {
    if request.method != "POST" {
        return Err(text(405, "an update is sent with POST"));
    }
    may_write(request, settings, writing)?;
    if settings.engine_in_source {
        short_enough(update_text, settings)?;
        // GreyCat reads `SERVICE SILENT` as an empty group and would apply the update without the data of
        // the instance. The bridge refuses here, as in the embedded Oxigraph architecture, any block found by the
        // federation splitter. A text that it cannot split is refused as soon as it carries the word.
        if crate::federation::blocks_in(update_text.as_bytes()) > 0 {
            return Err(text(400, UPDATE_WITH_SERVICE));
        }
        // GreyCat-native architecture: the update goes unchanged to the source engine, which applies it in one transaction,
        // the same text that GreyCat described for the token (see `facade`)
        let sent = sent_to_engine(update_text, settings);
        let dataset = Dataset {
            defaults: &parameters.using_graphs,
            named: &parameters.using_named_graphs,
        };
        dataset_read(&dataset)?;
        replayed(REPLAY_FIRST, || {
            source.update(
                &sent,
                settings.default_graph_is_union,
                writing.mark,
                dataset,
            )
        })
        .map_err(|e| match write_held_off(&e.0) {
            Some((status, told)) => text(status, format!("update refused by the engine: {told}")),
            // A timeout, an outage or a lack of room say nothing about the update itself: a slow GreyCat
            // does not give "malformed or impossible update: timeout exceeded".
            None if e.0.contains(crate::source::UNREACHABLE)
                || e.0.contains(crate::source::ACCOUNT_REFUSED)
                || too_long(&e.0)
                || e.0.contains(crate::source::NO_ROOM)
                || e.0.contains(OUT_OF_CACHE) =>
            {
                failed_writing("the update failed", &e)
            }
            None => may_have_gone(text(
                refusal(&e, true),
                format!("update refused by the engine: malformed or impossible update: {e}"),
            )),
        })?;
        return Ok(text(200, "update applied\n"));
    }
    let mut parsed = read_update(update_text, settings)?;
    // COPY and ADD without SILENT, read before the protocol dataset changes the operations
    let copied = update::copied_sources(update_text, &parsed);
    // an update queries no other instance: a refused request (400), not an engine failure (500)
    let shape = crate::shape::Shape::of_update(&parsed);
    if shape.services + shape.services_tested > 0 {
        return Err(text(400, UPDATE_WITH_SERVICE));
    }
    if !parameters.using_graphs.is_empty() || !parameters.using_named_graphs.is_empty() {
        // the dataset comes from the protocol: the update cannot choose another one
        if names_its_dataset(update_text) {
            return Err(text(
                400,
                "update refused: dataset chosen both by the protocol and by USING or WITH",
            ));
        }
        let dataset = spargebra::algebra::QueryDataset {
            default: parameters
                .using_graphs
                .iter()
                .map(|g| graph(g))
                .collect::<Result<Vec<_>, _>>()?,
            named: Some(
                parameters
                    .using_named_graphs
                    .iter()
                    .map(|g| graph(g))
                    .collect::<Result<Vec<_>, _>>()?,
            ),
        };
        for operation in &mut parsed.operations {
            if let spargebra::GraphUpdateOperation::DeleteInsert { using, .. } = operation {
                *using = Some(dataset.clone());
            }
        }
    }
    // Embedded Oxigraph architecture: the bridge reads from GreyCat, computes the changes, then sends them. If GreyCat
    // refuses the send because it conflicts with another write (GreyCat-native architecture, loader), what was read is stale:
    // each replay therefore redoes the whole update, reading and computing included, under the write lock that the
    // request still holds. Sending only the changes already computed would lose one unit on a counter increased by 1.
    let unread = std::cell::RefCell::new(None);
    replayed(REPLAY_FIRST, || {
        match update::changes_checked(
            &parsed,
            source,
            writing.load,
            writing.mark,
            writing.cancel.as_ref(),
            &copied,
        ) {
            Ok(changes) if changes.is_empty() => Ok(()),
            // the send to GreyCat, a single call: estimated within the lock bound before leaving, never cut on the way by the
            // bridge, stopped by GreyCat at the deadline it carries (see `isolate::sending`)
            Ok(changes) => crate::isolate::sending(&changes, || source.apply(&changes)),
            Err(e) => {
                *unread.borrow_mut() = Some(e);
                Ok(())
            }
        }
    })
    .map_err(|e| failed_writing("the write failed", &e))?;
    match unread.into_inner() {
        Some(UpdateError::Refused(message)) if denied(&message) => Err(text(403, message)),
        Some(UpdateError::Refused(message)) => Err(text(400, format!("update refused: {message}"))),
        // The document of a `LOAD` is a third-party response: its failure (unreachable, too slow, unreadable) is a 502,
        // which does not count against the client, whatever the document says
        Some(UpdateError::Failed(message)) if message.starts_with(update::LOAD_FAILED) => {
            Err(text(
                load_failure_status(&message),
                format!("the update failed: {message}; {}", crate::greycat::NOT_SENT),
            ))
        }
        // The changes could not be computed (a read failed): none of them left, and the response does not say
        // that the write "may have gone through"
        Some(UpdateError::Failed(message)) => Err(failed_as(
            "the update failed",
            &format!("{message}; {}", crate::greycat::NOT_SENT),
        )),
        None => Ok(text(200, "update applied\n")),
    }
}

/// Reading and writing a whole graph.
/// The formats of a whole dataset, named graphs included.
const DATASET_FORMATS: [(&str, RdfFormat); 2] = [
    ("application/n-quads", RdfFormat::NQuads),
    ("application/trig", RdfFormat::TriG),
];

/// The triples of a source graph, page after page, each one handed to `each` as an N-Quads line.
///
/// `spent` counts the bytes already returned for this response, from one graph to the next: at the response ceiling,
/// or at the stop signal, reading stops: a whole graph is never held in memory before being measured.
fn each_line(
    source: &dyn Source,
    graph: &Option<String>,
    writing: &Writing<'_>,
    spent: &std::cell::Cell<u64>,
    each: &mut dyn FnMut(&str) -> Result<(), Response>,
) -> Result<(), Response> {
    let pattern = Pattern {
        graph: graph
            .clone()
            .map_or(GraphFilter::Default, GraphFilter::Named),
        subject: None,
        predicate: None,
        object: None,
    };
    let mut cursor: Option<String> = None;
    loop {
        let (rows, next) = source
            .page(&pattern, cursor.as_deref(), crate::dataset::PAGE)
            .map_err(|e| failed_as("the read failed", &e))?;
        for row in rows {
            let line = match graph {
                Some(name) => format!(
                    "{} {} {} <{name}> .",
                    row.subject, row.predicate, row.object
                ),
                None => format!("{} {} {} .", row.subject, row.predicate, row.object),
            };
            spent.set(spent.get() + line.len() as u64 + 1);
            if writing.answer_max > 0 && spent.get() > writing.answer_max {
                return Err(text(
                    500,
                    format!(
                        "{}: the response exceeds {} bytes. Read graph by graph, or with a query using LIMIT.",
                        crate::source::TOO_MUCH,
                        writing.answer_max
                    ),
                ));
            }
            each(&line)?;
        }
        if writing
            .cancel
            .as_ref()
            .is_some_and(spareval::CancellationToken::is_cancelled)
        {
            return Err(failure(&crate::source::TOO_LONG));
        }
        match next {
            Some(c) => cursor = Some(c),
            None => return Ok(()),
        }
    }
}

/// The whole dataset, on `/store` without a named target graph: read in N-Quads or TriG, or extended with
/// a document in one of these formats, each triple going into the graph that the document names.
fn dataset(
    request: &Request<'_>,
    source: &dyn Source,
    settings: &Settings,
    writing: &Writing<'_>,
) -> Result<Response, Response> {
    let failed = |e: &dyn std::fmt::Display| failed_as("the read failed", e);
    match request.method {
        "GET" | "HEAD" => {
            // asked for explicitly: otherwise, the call forgot to name a graph
            let chosen = request.accept.and_then(|accept| {
                DATASET_FORMATS
                    .iter()
                    .find(|(mime, _)| accept.contains(mime))
                    .copied()
            });
            let Some((mime, format)) = chosen else {
                return Err(text(
                    400,
                    "graph or default parameter missing; the whole dataset is read in N-Quads or TriG",
                ));
            };
            let spent = std::cell::Cell::new(0u64);
            let mut writer = RdfSerializer::from_format(format).for_writer(Vec::new());
            let names = source.graphs().map_err(|e| failed(&e))?;
            for graph in std::iter::once(None).chain(names.into_iter().map(Some)) {
                each_line(source, &graph, writing, &spent, &mut |line| {
                    for quad in RdfParser::from_format(RdfFormat::NQuads).for_slice(line.as_bytes())
                    {
                        writer
                            .serialize_quad(&quad.map_err(|e| failed(&e))?)
                            .map_err(|e| failed(&e))?;
                    }
                    Ok(())
                })?;
            }
            let body = if request.method == "HEAD" {
                Vec::new()
            } else {
                writer.finish().map_err(|e| failed(&e))?
            };
            Ok(Response {
                status: 200,
                content_type: mime.into(),
                body,
                location: None,
            })
        }
        "POST" => {
            may_write(request, settings, writing)?;
            let kind = request
                .content_type
                .and_then(|k| RdfFormat::from_media_type(k.split(';').next().unwrap_or("").trim()));
            if kind.is_some_and(|format| !format.supports_datasets()) {
                // a single-graph document, without a named target graph: the bridge creates a graph and gives its IRI
                let Some(base) = &settings.base_iri else {
                    return Err(text(
                        400,
                        "the bridge does not know its own address (BRIDGE_PUBLIC_URL): name the graph with the graph parameter",
                    ));
                };
                let name = format!(
                    "{}/store/g{}",
                    base.strip_suffix("/sparql").unwrap_or(base),
                    writing.mark
                );
                let rows = update::parse_document(
                    request.body,
                    request.content_type,
                    &name,
                    &Some(name.clone()),
                    writing.mark,
                )
                .map_err(|e| match e {
                    UpdateError::Refused(message) | UpdateError::Failed(message) => {
                        text(400, format!("document refused: {message}"))
                    }
                })?;
                let mut changes = vec![Change::Create(name.clone())];
                if !rows.is_empty() {
                    changes.push(Change::Add(Some(name.clone()), rows));
                }
                write(source, &changes)?;
                return Ok(Response {
                    location: Some(name),
                    ..text(201, "")
                });
            }
            let address = settings
                .base_iri
                .clone()
                .unwrap_or_else(|| "urn:bridge:default".to_owned());
            let rows =
                update::parse_dataset(request.body, request.content_type, &address, writing.mark)
                    .map_err(|e| match e {
                    UpdateError::Refused(message) | UpdateError::Failed(message) => {
                        text(400, format!("document refused: {message}"))
                    }
                })?;
            // a graph named by the document that does not exist is created; the additions go graph by graph
            // (through a set and a table: the time does not depend on the number of graphs)
            let known: std::collections::HashSet<String> = source
                .graphs()
                .map_err(|e| failed(&e))?
                .into_iter()
                .collect();
            let mut by_graph: Vec<(Option<String>, Vec<Row>)> = Vec::new();
            let mut places: std::collections::HashMap<Option<String>, usize> =
                std::collections::HashMap::new();
            for row in rows {
                let place = *places.entry(row.graph.clone()).or_insert_with(|| {
                    by_graph.push((row.graph.clone(), Vec::new()));
                    by_graph.len() - 1
                });
                by_graph[place].1.push(row);
            }
            let mut changes = Vec::new();
            for (graph, rows) in by_graph {
                if let Some(name) = &graph
                    && !known.contains(name)
                {
                    changes.push(Change::Create(name.clone()));
                }
                changes.push(Change::Add(graph, rows));
            }
            write(source, &changes)?;
            Ok(text(204, ""))
        }
        _ => Err(text(405, "on the whole dataset: GET, HEAD or POST")),
    }
}

/// The graph that a `/store` request names: `Some(None)` the default graph, `Some(Some(iri))` a named
/// graph, `None` the whole dataset.
fn store_target(
    request: &Request<'_>,
    settings: &Settings,
) -> Result<Option<Option<String>>, Response> {
    let query_string = request.url.split_once('?').map_or("", |(_, q)| q);
    let path = request.url.split('?').next().unwrap_or("");
    let mut graph: Option<Option<String>> = None;
    if path.starts_with("/store/") {
        // direct naming: the graph is the request address itself
        let Some(base) = &settings.base_iri else {
            return Err(text(
                400,
                "the bridge does not know its own address (BRIDGE_PUBLIC_URL): name the graph with the graph parameter",
            ));
        };
        graph = Some(Some(designated(path, base)?.into_string()));
    }
    let mut named = 0;
    for (key, value) in form_urlencoded::parse(query_string.as_bytes()) {
        match key.as_ref() {
            "default" => graph = Some(None),
            "graph" => graph = Some(Some(self::graph(&value)?.into_string())),
            _ => continue,
        }
        named += 1;
    }
    if named > 1 || (named == 1 && path.starts_with("/store/")) {
        // a single graph per request: otherwise the log, the token and the write might not target the same one
        return Err(text(
            400,
            "a single graph per request: graph, default or the address itself, not several",
        ));
    }
    Ok(graph)
}

/// Parses ahead, in an compute process, everything that handling the request will parse with an Oxigraph
/// parser: the SPARQL text of the embedded Oxigraph architecture, the federated query of the GreyCat-native
/// architecture, the `LOAD` documents, and the document received on `/store` in both architectures. Each parse is
/// timed and kept (see `read`): handling reuses them without parsing again. Nothing is returned or refused here: a
/// malformed text, a refused right or a refused shape is refused later by the handling, as without parsing ahead.
/// No call to GreyCat.
///
/// The checks that come before a parse in the handling come before it here too: what the handling would not parse
/// is not parsed (an update from an account that does not write, a `LOAD` document for a graph that the token
/// does not write: `may_write_in`). What parsing ahead missed would be parsed by the handling, timed the same
/// way, and the log would record it (`parse::timed`).
pub fn read_ahead(
    request: &Request<'_>,
    settings: &Settings,
    writing: &Writing<'_>,
    may_write_in: &dyn Fn(Option<&str>) -> bool,
) {
    let path = request.url.split('?').next().unwrap_or("");
    if path == "/store" || path.starts_with("/store/") {
        if !matches!(request.method, "PUT" | "POST")
            || may_write(request, settings, writing).is_err()
        {
            return;
        }
        match store_target(request, settings) {
            Ok(Some(graph)) => {
                // as in `store`
                let kind = request.content_type.unwrap_or("");
                let address = graph
                    .clone()
                    .unwrap_or_else(|| "urn:bridge:default".to_owned());
                if kind
                    .trim_start()
                    .to_ascii_lowercase()
                    .starts_with("multipart/form-data")
                {
                    for part in update::multipart(request.body, kind).unwrap_or_default() {
                        update::read_document_ahead(
                            part.content,
                            part.kind.as_deref(),
                            &address,
                            &graph,
                        );
                    }
                } else {
                    update::read_document_ahead(request.body, Some(kind), &address, &graph);
                }
            }
            Ok(None) if request.method == "POST" => {
                // as in `dataset`
                let kind = request.content_type.and_then(|k| {
                    RdfFormat::from_media_type(k.split(';').next().unwrap_or("").trim())
                });
                if kind.is_some_and(|format| !format.supports_datasets()) {
                    if let Some(base) = &settings.base_iri {
                        let name = format!(
                            "{}/store/g{}",
                            base.strip_suffix("/sparql").unwrap_or(base),
                            writing.mark
                        );
                        update::read_document_ahead(
                            request.body,
                            request.content_type,
                            &name,
                            &Some(name.clone()),
                        );
                    }
                } else {
                    update::read_dataset_ahead(
                        request.body,
                        request.content_type,
                        &settings
                            .base_iri
                            .clone()
                            .unwrap_or_else(|| "urn:bridge:default".to_owned()),
                    );
                }
            }
            _ => {}
        }
        return;
    }
    // as in `evaluate`
    let Ok(parameters) = parameters(request) else {
        return;
    };
    if path != "/sparql" || parameters.count > 1 {
        return;
    }
    if let Some(update_text) = &parameters.update {
        // as in `run_update`: the GreyCat-native architecture passes the update to GreyCat without parsing it
        if request.method != "POST"
            || settings.engine_in_source
            || may_write(request, settings, writing).is_err()
        {
            return;
        }
        let Ok(parsed) = read_update(update_text, settings) else {
            return;
        };
        let shape = crate::shape::Shape::of_update(&parsed);
        let protocol_dataset =
            !parameters.using_graphs.is_empty() || !parameters.using_named_graphs.is_empty();
        if shape.services + shape.services_tested > 0
            || (protocol_dataset && names_its_dataset(update_text))
        {
            return;
        }
        // the `LOAD` documents, fetched and parsed before the write lock; the right to write to the destination
        // graph is checked before fetching the document, as in `update::changes_checked`
        for operation in &parsed.operations {
            if let spargebra::GraphUpdateOperation::Load {
                source,
                destination,
                ..
            } = operation
            {
                let graph = match destination {
                    spargebra::term::GraphName::NamedNode(graph) => Some(graph.as_str()),
                    spargebra::term::GraphName::DefaultGraph => None,
                };
                if may_write_in(graph) && update::load_address_refused(source.as_str()).is_none() {
                    let _ = update::loaded(source.as_str(), writing.load);
                }
            }
        }
    } else if let Some(query_text) = &parameters.query {
        if !settings.engine_in_source {
            let _ = read_query(query_text, settings);
            if writing.remote.is_some() {
                let _ = crate::federation::relative_in_block(query_text, settings);
            }
        } else if writing.remote.is_some() {
            crate::federation::read_ahead(query_text, settings);
        }
    }
}

fn store(
    request: &Request<'_>,
    source: &dyn Source,
    settings: &Settings,
    writing: &Writing<'_>,
) -> Result<Response, Response> {
    let Some(graph) = store_target(request, settings)? else {
        return dataset(request, source, settings, writing);
    };
    let exists = match &graph {
        None => true,
        Some(name) => source
            .graphs()
            .map_err(|e| failed_as("the read failed", &e))?
            .iter()
            .any(|g| g == name),
    };
    match request.method {
        "GET" | "HEAD" => {
            if !exists {
                return Err(text(404, "this graph does not exist"));
            }
            let Some((mime, format)) = pick(request.accept, &GRAPH_FORMATS) else {
                return Err(text(406, "unsupported response format"));
            };
            let failed = |e: &dyn std::fmt::Display| failed_as("the read failed", e);
            let spent = std::cell::Cell::new(0u64);
            let xml = format == RdfFormat::RdfXml;
            let mut writer = RdfSerializer::from_format(format).for_writer(Vec::new());
            each_line(source, &graph, writing, &spent, &mut |line| {
                for quad in RdfParser::from_format(RdfFormat::NQuads).for_slice(line.as_bytes()) {
                    let quad = quad.map_err(|e| failed(&e))?;
                    if xml {
                        triple_not_xml(
                            quad.subject.as_ref().into(),
                            quad.predicate.as_ref().into(),
                            quad.object.as_ref(),
                        )?;
                    }
                    writer
                        .serialize_triple(oxrdf::TripleRef::new(
                            &quad.subject,
                            &quad.predicate,
                            &quad.object,
                        ))
                        .map_err(|e| failed(&e))?;
                }
                Ok(())
            })?;
            let body = if request.method == "HEAD" {
                Vec::new()
            } else {
                writer.finish().map_err(|e| failed(&e))?
            };
            Ok(Response {
                status: 200,
                content_type: mime.into(),
                body,
                location: None,
            })
        }
        "PUT" | "POST" => {
            may_write(request, settings, writing)?;
            let kind = request.content_type.unwrap_or("");
            let address = graph
                .clone()
                .unwrap_or_else(|| "urn:bridge:default".to_owned());
            let refused = |e: UpdateError| match e {
                UpdateError::Refused(message) | UpdateError::Failed(message) => {
                    text(400, format!("document refused: {message}"))
                }
            };
            let rows: Vec<Row> = if kind
                .trim_start()
                .to_ascii_lowercase()
                .starts_with("multipart/form-data")
            {
                // a multipart upload: each part is a document, and all go into the target graph
                let mut rows = Vec::new();
                for (number, part) in update::multipart(request.body, kind)
                    .map_err(refused)?
                    .iter()
                    .enumerate()
                {
                    // the blank nodes of two documents stay distinct
                    let mark = format!("{}p{number}x", writing.mark);
                    rows.extend(
                        update::parse_document(
                            part.content,
                            part.kind.as_deref(),
                            &address,
                            &graph,
                            &mark,
                        )
                        .map_err(refused)?,
                    );
                }
                rows
            } else {
                update::parse_document(request.body, Some(kind), &address, &graph, writing.mark)
                    .map_err(refused)?
            };
            let mut changes = Vec::new();
            // A `PUT` always replaces, even a graph that did not exist at read time: another `PUT` may have
            // created it since (through `/greycat/store`, outside the lock: without this, four documents uploaded together
            // into a new graph would add up). Clearing a missing graph does nothing in GreyCat.
            if request.method == "PUT" {
                changes.push(Change::Clear(graph.clone()));
            }
            if let (Some(name), false) = (&graph, exists) {
                changes.push(Change::Create(name.clone()));
            }
            if !rows.is_empty() {
                changes.push(Change::Add(graph.clone(), rows));
            }
            write(source, &changes)?;
            Ok(text(if exists { 204 } else { 201 }, ""))
        }
        "DELETE" => {
            may_write(request, settings, writing)?;
            if !exists {
                return Err(text(404, "this graph does not exist"));
            }
            write(source, &[Change::Drop(graph)])?;
            Ok(text(204, ""))
        }
        _ => Err(text(
            405,
            "unsupported method: GET, HEAD, PUT, POST or DELETE",
        )),
    }
}

fn evaluate(
    request: &Request<'_>,
    source: &dyn Source,
    settings: &Settings,
    writing: &Writing<'_>,
) -> Result<Response, Response> {
    let parameters = parameters(request)?;
    if parameters.count > 1 {
        return Err(text(400, "more than one query or update in the same call"));
    }
    // an identity given for a remote instance is only valid for a query that calls it (see also `store`)
    if parameters.query.is_none() {
        crate::federation::uncalled(&writing.identified, &[])?;
    }
    if let Some(update_text) = &parameters.update {
        return run_update(request, source, settings, writing, &parameters, update_text);
    }
    let Some(query_text) = parameters.query.clone() else {
        // a GET without a query asks the endpoint to describe itself
        if request.method == "GET" {
            return describe(request, source, settings);
        }
        return Err(text(400, "query or update parameter missing"));
    };
    if settings.engine_in_source {
        // the GreyCat engine parses by itself: the bridge only bounds the text size
        short_enough(&query_text, settings)?;
        // a federated query: each SERVICE block is replaced by its solutions, read from the remote instance.
        // Any other query goes out unchanged, with no parsing beyond the search for the word SERVICE.
        let rewritten = crate::federation::rewritten(
            &query_text,
            settings,
            writing.remote.as_ref(),
            request.accept,
            &writing.identified,
        )?;
        let from_sources = rewritten.is_some();
        return facade(
            request,
            source,
            settings,
            &parameters,
            rewritten.as_deref().unwrap_or(&query_text),
            from_sources,
        );
    }
    let query = read_query(&query_text, settings)?;
    // the response format is chosen before any evaluation, so before any remote call
    format_refused(&query, request.accept)?;
    // A block inside a block would go out unchanged, and an instance that follows SERVICE (an ordinary engine) would
    // call this bridge back without the mark. Refused before any call, and before the identity check: a
    // line for the instance of the inner block would be reported there as having no block.
    if writing.remote.is_some()
        && crate::federation::has_word(&query_text)
        && crate::shape::Shape::of_query(&query).services_nested > 0
    {
        return Err(text(400, crate::federation::NESTED));
    }
    crate::federation::uncalled(&writing.identified, &crate::federation::services_of(&query))?;
    let remote_failed =
        std::sync::Arc::new(std::sync::Mutex::new(None::<crate::federation::Failure>));
    let mut silent = Vec::new();
    // With federation off, a block that is not SILENT is a refused query (400); a
    // SILENT block stays silent, as GreyCat does in the GreyCat-native architecture
    if writing.remote.is_none()
        && crate::federation::has_word(&query_text)
        && crate::federation::services_of(&query)
            .iter()
            .any(|(_, silent)| !silent)
    {
        return Err(text(400, crate::federation::OFF));
    }
    if writing.remote.is_some() && crate::federation::has_word(&query_text) {
        let shape = crate::shape::Shape::of_query(&query);
        silent = crate::federation::silent_only(&query);
        // the queried instance is named by its address, never by a variable bound during evaluation
        if shape.services_by_variable > 0 {
            return Err(text(400, crate::federation::BY_VARIABLE));
        }
        // The Oxigraph engine evaluates EXISTS once per solution, and counts an error there as a solution found:
        // a refused or failed instance would give "true" silently, for every solution after the refusal.
        if shape.services_tested > 0 {
            return Err(text(400, crate::federation::TESTED));
        }
        // the standard evaluates the block outside the graph, the Oxigraph engine would send it wrapped in GRAPH
        if shape.services_in_graph > 0 {
            return Err(text(400, crate::federation::IN_GRAPH));
        }
        if shape.foreign_functions > 0 {
            return Err(text(400, crate::federation::FUNCTION));
        }
        crate::federation::relative_in_block(&query_text, settings)?;
    }
    let mut evaluator = QueryEvaluator::new();
    if let Some(cancel) = &writing.cancel {
        evaluator = evaluator.with_cancellation_token(cancel.clone());
    }
    if let Some(remote) = &writing.remote {
        evaluator = evaluator.with_default_service_handler(Federation {
            remote: std::sync::Arc::clone(remote),
            silent,
            failed: std::sync::Arc::clone(&remote_failed),
        });
    }
    // Fail fast: a word search that does not answer (GreyCat failed, right refused) makes the query fail.
    // The engine knows only the value of a function or its absence: without this, the failure would be an
    // unbound variable, so a value counted as lacking the words, and an incomplete response returned with 200.
    let words_failed = std::sync::Arc::new(std::sync::Mutex::new(None::<String>));
    if let Some(words) = &writing.words {
        let words = std::sync::Arc::clone(words);
        let noted = std::sync::Arc::clone(&words_failed);
        evaluator = evaluator.with_custom_function(
            oxrdf::NamedNode::new_unchecked(WORDS_FUNCTION),
            move |arguments| match arguments {
                [oxrdf::Term::Literal(value), oxrdf::Term::Literal(question)] => {
                    match words(&value.to_string(), &question.to_string()) {
                        Ok(held) => Some(oxrdf::Literal::from(held).into()),
                        Err(why) => {
                            crate::ops::locked(&noted, "word search failure").get_or_insert(why);
                            None
                        }
                    }
                }
                // (an argument that is not a literal: an evaluation error, as the standard requires)
                _ => None,
            },
        );
    }
    let words_failure = || {
        crate::ops::locked(&words_failed, "word search failure")
            .take()
            .map(|why| failed_as("the query failed: word search", &why))
    };
    let mut prepared = evaluator.prepare(&query);
    if !parameters.default_graphs.is_empty() || !parameters.named_graphs.is_empty() {
        let defaults = parameters
            .default_graphs
            .iter()
            .map(|g| graph(g).map(GraphName::from))
            .collect::<Result<Vec<_>, _>>()?;
        let named = parameters
            .named_graphs
            .iter()
            .map(|g| graph(g).map(NamedOrBlankNode::from))
            .collect::<Result<Vec<_>, _>>()?;
        prepared.dataset_mut().set_default_graph(defaults);
        prepared.dataset_mut().set_available_named_graphs(named);
    } else if settings.default_graph_is_union && prepared.dataset_mut().is_default_dataset() {
        prepared.dataset_mut().set_default_graph_as_union();
    }
    // Evaluation starts. In a federated query, nothing that follows counts against the client, and a failure is reported
    // by its code alone: that of a SERVICE block (400 bridge refusal, 429 ceiling, 502 instance, 504 duration), otherwise
    // `federation::failed_in_calculation`. A value returned by a source therefore does not cause a 406 (XML) or a 403
    // (word search refused), which would count against a holder.
    let federated = writing.remote.is_some() && !crate::federation::services_of(&query).is_empty();
    if federated {
        crate::isolate::federated_calculation();
    }
    let in_calculation = |refused: Response| {
        if federated {
            crate::federation::failed_in_calculation(&String::from_utf8_lossy(&refused.body))
        } else {
            refused
        }
    };
    let failed = |e: &dyn std::fmt::Display| match crate::ops::locked(
        &remote_failed,
        "SERVICE block failure",
    )
    .take()
    {
        Some(failed) => failed.response(),
        None if federated => crate::federation::failed_in_calculation(e),
        None => words_failure().unwrap_or_else(|| failure(e)),
    };
    // The Oxigraph engine checks the stop signal only when it reads from the source. Between two
    // results, it is checked here: a query that produces its results without reading anything stops too.
    let written = std::rc::Rc::new(std::cell::Cell::new(0usize));
    let sized = || Sized {
        bytes: Vec::new(),
        written: std::rc::Rc::clone(&written),
    };
    let stopped = || -> Result<(), Response> {
        let written = written.get();
        if writing
            .cancel
            .as_ref()
            .is_some_and(spareval::CancellationToken::is_cancelled)
        {
            return Err(failure(&crate::source::TOO_LONG));
        }
        if writing.answer_max > 0 && written as u64 > writing.answer_max {
            return Err(text(
                500,
                format!(
                    "{}: the response exceeds {} bytes. Add LIMIT, or ask for less.",
                    crate::source::TOO_MUCH,
                    writing.answer_max
                ),
            ));
        }
        Ok(())
    };
    let results = prepared
        .execute(Bridge { source })
        .map_err(|e| failed(&e))?;
    let answered = match results {
        QueryResults::Graph(triples) => {
            let Some((mime, format)) = pick(request.accept, &GRAPH_FORMATS) else {
                return Err(text(406, "unsupported response format"));
            };
            let xml = format == RdfFormat::RdfXml;
            let mut writer = RdfSerializer::from_format(format).for_writer(sized());
            for triple in triples {
                let triple = triple.map_err(|e| failed(&e))?;
                if xml {
                    triple_not_xml(
                        triple.subject.as_ref().into(),
                        triple.predicate.as_ref().into(),
                        triple.object.as_ref(),
                    )
                    .map_err(in_calculation)?;
                }
                writer.serialize_triple(&triple).map_err(|e| failed(&e))?;
                stopped()?;
            }
            Response {
                status: 200,
                content_type: mime.into(),
                body: writer.finish().map_err(|e| failed(&e))?.bytes,
                location: None,
            }
        }
        QueryResults::Boolean(value) => {
            let Some((mime, format)) = pick(request.accept, &RESULT_FORMATS) else {
                return Err(text(406, "unsupported response format"));
            };
            let body = QueryResultsSerializer::from_format(format)
                .serialize_boolean_to_writer(Vec::new(), value)
                .map_err(|e| failed(&e))?;
            Response {
                status: 200,
                content_type: mime.into(),
                body,
                location: None,
            }
        }
        QueryResults::Solutions(solutions) => {
            let Some((mime, format)) = pick(request.accept, &RESULT_FORMATS) else {
                return Err(text(406, "unsupported response format"));
            };
            let mut writer = QueryResultsSerializer::from_format(format)
                .serialize_solutions_to_writer(sized(), solutions.variables().to_vec())
                .map_err(|e| failed(&e))?;
            let xml = format == QueryResultsFormat::Xml;
            for solution in solutions {
                let solution = solution.map_err(|e| failed(&e))?;
                if xml
                    && let Some(refused) = solution
                        .iter()
                        .find_map(|(_, value)| not_xml(value.as_ref()))
                {
                    return Err(in_calculation(refused));
                }
                writer.serialize(&solution).map_err(|e| failed(&e))?;
                stopped()?;
            }
            Response {
                status: 200,
                content_type: mime.into(),
                body: writer.finish().map_err(|e| failed(&e))?.bytes,
                location: None,
            }
        }
    };
    // a failed SERVICE block makes the query fail, whether or not the engine returned its error
    let remote = crate::ops::locked(&remote_failed, "SERVICE block failure").take();
    if let Some(failed) = remote {
        return Err(failed.response());
    }
    // a word search that did not answer makes the query fail, whether or not the engine returned its error
    match words_failure() {
        Some(failed) => Err(in_calculation(failed)),
        None => Ok(answered),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::source::Memory;

    /// A `LOAD` whose fetch cannot start because the request has reached its maximum duration is answered 504, as
    /// every request stopped at its deadline, not 502 as a failure of the document's server. Any other failure of the
    /// document stays 502, even when the document's text mentions a deadline.
    #[test]
    fn a_load_started_after_the_deadline_is_a_504() {
        let past = std::time::Instant::now() - std::time::Duration::from_secs(1);
        let late = crate::source::under_deadline(Some(past), || {
            crate::source::time_left(std::time::Duration::from_secs(1))
        })
        .unwrap_err()
        .0;
        assert_eq!(
            load_failure_status(&format!("{}: {late}", update::LOAD_FAILED)),
            504
        );
        for other in [
            "http://example.org/x: too slow".to_owned(),
            format!("syntax error near \"{}\"", crate::source::TOO_LONG),
        ] {
            assert_eq!(
                load_failure_status(&format!("{}: {other}", update::LOAD_FAILED)),
                502,
                "{other}"
            );
        }
    }

    fn no_load(_: &str) -> Result<Loaded, String> {
        Err("no network in tests".into())
    }

    const NO_WRITING: Writing<'static> = Writing {
        remote: None,
        identified: Vec::new(),
        words: None,
        load: &no_load,
        mark: "t",
        cancel: None,
        answer_max: 0,
        granted: None,
    };

    fn sample() -> Memory {
        Memory::new(&[
            (
                None,
                "<http://example.org/nantes>",
                "<http://example.org/label>",
                "\"Nantes\"@fr",
            ),
            (
                None,
                "<http://example.org/nantes>",
                "<http://example.org/country>",
                "<http://example.org/france>",
            ),
            (
                None,
                "<http://example.org/paris>",
                "<http://example.org/country>",
                "<http://example.org/france>",
            ),
            (
                Some("http://example.org/g"),
                "<http://example.org/lyon>",
                "<http://example.org/country>",
                "<http://example.org/france>",
            ),
            (
                Some("http://example.org/g"),
                "<http://example.org/lyon>",
                "<http://example.org/population>",
                "\"522000\"^^<http://www.w3.org/2001/XMLSchema#integer>",
            ),
        ])
    }

    fn get(url: &str, accept: Option<&'static str>) -> Response {
        let request = Request {
            method: "GET",
            url,
            content_type: None,
            accept,
            authorization: None,
            body: b"",
        };
        answer(&request, &sample(), &Settings::default(), &NO_WRITING)
    }

    fn query(text: &str) -> String {
        format!(
            "/sparql?query={}",
            form_urlencoded::byte_serialize(text.as_bytes()).collect::<String>()
        )
    }

    fn body(response: &Response) -> String {
        String::from_utf8(response.body.clone()).unwrap()
    }

    #[test]
    fn a_select_by_get_is_answered_in_json_by_default() {
        let response = get(
            &query(
                "SELECT ?s WHERE { ?s <http://example.org/country> <http://example.org/france> } ORDER BY ?s",
            ),
            None,
        );
        assert_eq!(
            (response.status, response.content_type.as_str()),
            (200, "application/sparql-results+json")
        );
        let json: serde_json::Value = serde_json::from_slice(&response.body).unwrap();
        let found: Vec<&str> = json["results"]["bindings"]
            .as_array()
            .unwrap()
            .iter()
            .map(|b| b["s"]["value"].as_str().unwrap())
            .collect();
        assert_eq!(
            found,
            vec!["http://example.org/nantes", "http://example.org/paris"]
        );
    }

    #[test]
    fn the_answer_follows_the_accept_header() {
        let select =
            query("SELECT ?o WHERE { <http://example.org/nantes> <http://example.org/label> ?o }");
        assert_eq!(body(&get(&select, Some("text/csv"))), "o\r\nNantes\r\n");
        assert_eq!(
            body(&get(&select, Some("text/tab-separated-values"))),
            "?o\n\"Nantes\"@fr\n"
        );
        assert!(
            body(&get(&select, Some("application/sparql-results+xml")))
                .contains("<literal xml:lang=\"fr\">Nantes</literal>")
        );
        assert_eq!(
            get(&select, Some("text/html, */*;q=0.1")).content_type,
            "application/sparql-results+json"
        );
        assert_eq!(get(&select, Some("image/png")).status, 406);
    }

    #[test]
    fn ask_and_construct_are_answered() {
        let ask = get(
            &query(
                "ASK { <http://example.org/paris> <http://example.org/country> <http://example.org/france> }",
            ),
            None,
        );
        assert_eq!(
            serde_json::from_slice::<serde_json::Value>(&ask.body).unwrap()["boolean"],
            true
        );
        let construct = get(
            &query(
                "CONSTRUCT { ?s <http://example.org/in> <http://example.org/france> } WHERE { ?s <http://example.org/label> ?l }",
            ),
            None,
        );
        assert_eq!(construct.content_type, "application/n-triples");
        assert_eq!(
            body(&construct),
            "<http://example.org/nantes> <http://example.org/in> <http://example.org/france> .\n"
        );
    }

    #[test]
    fn named_graphs_are_read_with_graph_and_the_protocol_parameters() {
        let named = get(
            &query("SELECT ?g ?s WHERE { GRAPH ?g { ?s <http://example.org/country> ?o } }"),
            Some("text/csv"),
        );
        assert_eq!(
            body(&named),
            "g,s\r\nhttp://example.org/g,http://example.org/lyon\r\n"
        );
        // the default graph does not contain the named graphs
        let default = get(
            &query("SELECT (COUNT(*) AS ?n) WHERE { ?s <http://example.org/country> ?o }"),
            Some("text/csv"),
        );
        assert_eq!(body(&default), "n\r\n2\r\n");
        // default-graph-uri: the query reads this graph as the default graph
        let url = format!(
            "{}&default-graph-uri=http%3A%2F%2Fexample.org%2Fg",
            query("SELECT (COUNT(*) AS ?n) WHERE { ?s ?p ?o }")
        );
        assert_eq!(body(&get(&url, Some("text/csv"))), "n\r\n2\r\n");
    }

    #[test]
    fn the_default_graph_can_be_the_union_of_all_graphs() {
        let url = query("SELECT (COUNT(*) AS ?n) WHERE { ?s <http://example.org/country> ?o }");
        let request = Request {
            method: "GET",
            url: &url,
            content_type: None,
            accept: Some("text/csv"),
            authorization: None,
            body: b"",
        };
        let settings = Settings {
            default_graph_is_union: true,
            ..Settings::default()
        };
        assert_eq!(
            body(&answer(&request, &sample(), &settings, &NO_WRITING)),
            "n\r\n3\r\n"
        );
    }

    #[test]
    fn a_query_can_be_posted_as_a_form_or_as_its_text() {
        let text = "SELECT ?s WHERE { ?s <http://example.org/label> ?l }";
        let form = format!(
            "query={}",
            form_urlencoded::byte_serialize(text.as_bytes()).collect::<String>()
        );
        let mut request = Request {
            method: "POST",
            url: "/sparql",
            content_type: Some("application/x-www-form-urlencoded; charset=UTF-8"),
            accept: Some("text/csv"),
            authorization: None,
            body: form.as_bytes(),
        };
        assert_eq!(
            body(&answer(
                &request,
                &sample(),
                &Settings::default(),
                &NO_WRITING
            )),
            "s\r\nhttp://example.org/nantes\r\n"
        );
        request.content_type = Some("application/sparql-query");
        request.body = text.as_bytes();
        assert_eq!(
            body(&answer(
                &request,
                &sample(),
                &Settings::default(),
                &NO_WRITING
            )),
            "s\r\nhttp://example.org/nantes\r\n"
        );
        request.content_type = Some("text/plain");
        assert_eq!(
            answer(&request, &sample(), &Settings::default(), &NO_WRITING).status,
            415
        );
    }

    #[test]
    fn errors_have_the_status_the_protocol_asks_for() {
        assert_eq!(get(&query("SELECT WHERE"), None).status, 400);
        let empty_post = Request {
            method: "POST",
            url: "/sparql",
            content_type: Some("application/x-www-form-urlencoded"),
            accept: None,
            authorization: None,
            body: b"",
        };
        assert_eq!(
            answer(&empty_post, &sample(), &Settings::default(), &NO_WRITING).status,
            400
        );
        assert_eq!(get("/other", None).status, 404);
        assert_eq!(
            get("/sparql?query=ASK%20%7B%7D&update=CLEAR%20ALL", None).status,
            400
        );
        let request = Request {
            method: "DELETE",
            url: "/sparql",
            content_type: None,
            accept: None,
            authorization: None,
            body: b"",
        };
        assert_eq!(
            answer(&request, &sample(), &Settings::default(), &NO_WRITING).status,
            405
        );
    }

    #[test]
    fn a_password_is_asked_for_when_one_is_set() {
        let url = query("ASK {}");
        let settings = Settings {
            authorization: Some("Basic abc".into()),
            ..Settings::default()
        };
        let mut request = Request {
            method: "GET",
            url: &url,
            content_type: None,
            accept: None,
            authorization: None,
            body: b"",
        };
        assert_eq!(
            answer(&request, &sample(), &settings, &NO_WRITING).status,
            401
        );
        request.authorization = Some("Basic xyz");
        assert_eq!(
            answer(&request, &sample(), &settings, &NO_WRITING).status,
            401
        );
        request.authorization = Some("Basic abc");
        assert_eq!(
            answer(&request, &sample(), &settings, &NO_WRITING).status,
            200
        );
    }

    #[test]
    fn a_join_starts_from_the_precise_pattern_and_asks_the_source_for_the_rest() {
        // 200 cities, each with two labels: the query must not read them all
        let mut rows = Vec::new();
        for i in 0..200 {
            rows.push((
                None,
                format!("<http://example.org/v{i}>"),
                "<http://example.org/label>".to_owned(),
                format!("\"ville {i}\"@fr"),
            ));
            rows.push((
                None,
                format!("<http://example.org/v{i}>"),
                "<http://example.org/label>".to_owned(),
                format!("\"city {i}\"@en"),
            ));
        }
        let borrowed: Vec<(Option<&str>, &str, &str, &str)> = rows
            .iter()
            .map(|(g, s, p, o)| (*g, s.as_str(), p.as_str(), o.as_str()))
            .collect();
        let memory = Memory::new(&borrowed);
        let counted = crate::source::Counted::new(&memory, false, crate::source::Limits::default());
        let url = query(
            "SELECT ?en WHERE { ?v <http://example.org/label> \"ville 7\"@fr ; <http://example.org/label> ?en . FILTER(lang(?en) = \"en\") }",
        );
        let request = Request {
            method: "GET",
            url: &url,
            content_type: None,
            accept: Some("text/csv"),
            authorization: None,
            body: b"",
        };
        let response = answer(&request, &counted, &Settings::default(), &NO_WRITING);
        assert_eq!(body(&response), "en\r\ncity 7\r\n");
        let (calls, read) = counted.totals();
        // one triple to find the city, two for its labels
        assert_eq!((calls, read), (2, 3));
    }

    fn post<'a>(
        url: &'a str,
        content_type: &'a str,
        body: &'a [u8],
        authorization: Option<&'a str>,
    ) -> Request<'a> {
        Request {
            method: "POST",
            url,
            content_type: Some(content_type),
            accept: Some("text/csv"),
            authorization,
            body,
        }
    }

    fn writable() -> Settings {
        Settings {
            writable: true,
            ..Settings::default()
        }
    }

    #[test]
    fn an_update_is_posted_as_its_text_or_as_a_form() {
        let memory = sample();
        let insert = post(
            "/sparql",
            "application/sparql-update",
            b"INSERT DATA { <http://example.org/brest> <http://example.org/country> <http://example.org/france> }",
            None,
        );
        assert_eq!(
            answer(&insert, &memory, &writable(), &NO_WRITING).status,
            200
        );
        assert!(
            memory
                .dump()
                .contains(&"- <http://example.org/brest> <http://example.org/country> <http://example.org/france>".to_owned())
        );
        let form = format!(
            "update={}",
            form_urlencoded::byte_serialize(b"DELETE WHERE { <http://example.org/brest> ?p ?o }")
                .collect::<String>()
        );
        let delete = post(
            "/sparql",
            "application/x-www-form-urlencoded",
            form.as_bytes(),
            None,
        );
        assert_eq!(
            answer(&delete, &memory, &writable(), &NO_WRITING).status,
            200
        );
        assert_eq!(memory.dump().len(), 5);
    }

    #[test]
    fn an_update_is_refused_when_writing_is_closed_malformed_or_impossible() {
        let memory = sample();
        let insert = post(
            "/sparql",
            "application/sparql-update",
            b"INSERT DATA { <http://example.org/x> <http://example.org/p> 1 }",
            None,
        );
        assert_eq!(
            answer(&insert, &memory, &Settings::default(), &NO_WRITING).status,
            403
        );
        let malformed = post(
            "/sparql",
            "application/sparql-update",
            b"INSERT WHERE",
            None,
        );
        assert_eq!(
            answer(&malformed, &memory, &writable(), &NO_WRITING).status,
            400
        );
        let impossible = post(
            "/sparql",
            "application/sparql-update",
            b"DROP GRAPH <http://example.org/absent>",
            None,
        );
        assert_eq!(
            answer(&impossible, &memory, &writable(), &NO_WRITING).status,
            400
        );
        let mut by_get = insert;
        by_get.method = "GET";
        by_get.url = "/sparql?update=CLEAR%20ALL";
        assert_eq!(
            answer(&by_get, &memory, &writable(), &NO_WRITING).status,
            405
        );
        assert_eq!(memory.dump().len(), 5);
        let mut refusing = Memory::default();
        refusing.refuse_writes = true;
        let insert = post(
            "/sparql",
            "application/sparql-update",
            b"INSERT DATA { <http://example.org/x> <http://example.org/p> 1 }",
            None,
        );
        assert_eq!(
            answer(&insert, &refusing, &writable(), &NO_WRITING).status,
            500
        );
    }

    #[test]
    fn the_reader_account_reads_and_only_the_writer_account_writes() {
        let memory = sample();
        let settings = Settings {
            authorization: Some("Basic read".into()),
            writable: true,
            write_authorization: Some("Basic write".into()),
            ..Settings::default()
        };
        let text = b"INSERT DATA { <http://example.org/x> <http://example.org/p> 1 }";
        assert_eq!(
            answer(
                &post("/sparql", "application/sparql-update", text, None),
                &memory,
                &settings,
                &NO_WRITING
            )
            .status,
            401
        );
        assert_eq!(
            answer(
                &post(
                    "/sparql",
                    "application/sparql-update",
                    text,
                    Some("Basic read")
                ),
                &memory,
                &settings,
                &NO_WRITING
            )
            .status,
            403
        );
        assert_eq!(
            answer(
                &post(
                    "/sparql",
                    "application/sparql-update",
                    text,
                    Some("Basic write")
                ),
                &memory,
                &settings,
                &NO_WRITING
            )
            .status,
            200
        );
        // the write account reads too
        assert_eq!(
            answer(
                &post(
                    "/sparql",
                    "application/sparql-query",
                    b"ASK {}",
                    Some("Basic write")
                ),
                &memory,
                &settings,
                &NO_WRITING
            )
            .status,
            200
        );
    }

    fn store_request<'a>(
        method: &'a str,
        url: &'a str,
        content_type: Option<&'a str>,
        body: &'a [u8],
    ) -> Request<'a> {
        Request {
            method,
            url,
            content_type,
            accept: Some("application/n-triples"),
            authorization: None,
            body,
        }
    }

    #[test]
    fn a_whole_graph_is_read_replaced_extended_and_deleted() {
        let memory = sample();
        let named = "/store?graph=http%3A%2F%2Fexample.org%2Fg";
        let read = answer(
            &store_request("GET", named, None, b""),
            &memory,
            &writable(),
            &NO_WRITING,
        );
        assert_eq!(read.status, 200);
        assert_eq!(body(&read).lines().count(), 2);
        assert_eq!(
            body(&answer(
                &store_request("GET", "/store?default", None, b""),
                &memory,
                &writable(),
                &NO_WRITING
            ))
            .lines()
            .count(),
            3
        );
        assert_eq!(
            answer(
                &store_request("HEAD", named, None, b""),
                &memory,
                &writable(),
                &NO_WRITING
            )
            .body
            .len(),
            0
        );
        // PUT replaces
        let put = store_request(
            "PUT",
            named,
            Some("text/turtle"),
            b"<http://example.org/a> <http://example.org/p> 1 , 2 .",
        );
        assert_eq!(answer(&put, &memory, &writable(), &NO_WRITING).status, 204);
        assert_eq!(
            memory
                .dump()
                .iter()
                .filter(|l| l.starts_with("http://example.org/g"))
                .count(),
            2
        );
        // POST adds
        let add = store_request(
            "POST",
            named,
            Some("application/n-triples"),
            b"<http://example.org/a> <http://example.org/p> <http://example.org/b> .\n",
        );
        assert_eq!(answer(&add, &memory, &writable(), &NO_WRITING).status, 204);
        assert_eq!(
            memory
                .dump()
                .iter()
                .filter(|l| l.starts_with("http://example.org/g"))
                .count(),
            3
        );
        // a new graph is created
        let new = store_request(
            "PUT",
            "/store?graph=http%3A%2F%2Fexample.org%2Fnew",
            Some("text/turtle"),
            b"",
        );
        assert_eq!(answer(&new, &memory, &writable(), &NO_WRITING).status, 201);
        assert_eq!(
            memory.graphs().unwrap(),
            vec!["http://example.org/g", "http://example.org/new"]
        );
        // DELETE deletes
        assert_eq!(
            answer(
                &store_request("DELETE", named, None, b""),
                &memory,
                &writable(),
                &NO_WRITING
            )
            .status,
            204
        );
        assert_eq!(
            answer(
                &store_request("DELETE", named, None, b""),
                &memory,
                &writable(),
                &NO_WRITING
            )
            .status,
            404
        );
        assert_eq!(
            answer(
                &store_request("GET", named, None, b""),
                &memory,
                &writable(),
                &NO_WRITING
            )
            .status,
            404
        );
        assert_eq!(memory.dump().len(), 3);
    }

    #[test]
    fn a_graph_is_named_by_the_address_of_the_request_itself() {
        let memory = sample();
        let settings = Settings {
            writable: true,
            base_iri: Some("http://bridge.test/sparql".into()),
            ..Settings::default()
        };
        let put = store_request(
            "PUT",
            "/store/cities/west",
            Some("text/turtle"),
            b"<http://example.org/brest> <http://example.org/p> 1 .",
        );
        assert_eq!(answer(&put, &memory, &settings, &NO_WRITING).status, 201);
        assert!(
            memory
                .graphs()
                .unwrap()
                .contains(&"http://bridge.test/store/cities/west".to_owned())
        );
        let read = answer(
            &store_request("GET", "/store/cities/west", None, b""),
            &memory,
            &settings,
            &NO_WRITING,
        );
        assert_eq!((read.status, body(&read).lines().count()), (200, 1));
        assert_eq!(
            answer(
                &store_request("DELETE", "/store/cities/west", None, b""),
                &memory,
                &settings,
                &NO_WRITING
            )
            .status,
            204
        );
        assert_eq!(
            answer(
                &store_request("GET", "/store/cities/west", None, b""),
                &memory,
                &settings,
                &NO_WRITING
            )
            .status,
            404
        );
        // without an address known to the bridge, direct naming is refused
        assert_eq!(
            answer(
                &store_request("GET", "/store/x", None, b""),
                &memory,
                &writable(),
                &NO_WRITING
            )
            .status,
            400
        );
    }

    /// Sent to GreyCat unparsed, the `/store/…` path would let GreyCat decode its `\u` escapes, and
    /// `PUT /store/secret` would write into `…/store/secret` under a token that closes this graph. The path is parsed
    /// like the `graph` parameter, by `store` and by the token: an unreadable IRI is refused (400), nothing is
    /// written, and the token sees it as unreadable.
    #[test]
    fn a_graph_named_by_the_path_is_read_like_any_other_graph_address() {
        use crate::tokens::Grant;
        let memory = sample();
        let settings = Settings {
            writable: true,
            base_iri: Some("http://bridge.test/sparql".into()),
            ..Settings::default()
        };
        let document: &[u8] =
            b"<http://example.org/x> <http://example.org/y> \"written despite closed\" .\n";
        assert_eq!(
            answer(
                &store_request(
                    "PUT",
                    "/store/secret",
                    Some("application/n-triples"),
                    b"<http://example.org/s> <http://example.org/p> \"1\" .\n"
                ),
                &memory,
                &settings,
                &NO_WRITING
            )
            .status,
            201
        );
        let closed = Grant {
            write: true,
            closed_graphs: vec!["http://bridge.test/store/secret".into()],
            ..Grant::default()
        };
        let restricted = crate::source::Restricted::new(&memory, &closed);
        let writing = Writing {
            granted: Some(true),
            ..NO_WRITING
        };
        let state = memory.dump();
        // the closed graph, named as is: refused by the token
        assert_eq!(
            answer(
                &store_request(
                    "PUT",
                    "/store/secret",
                    Some("application/n-triples"),
                    document
                ),
                &restricted,
                &settings,
                &writing
            )
            .status,
            403
        );
        for path in [
            "/store/secre\\u0074",
            "/store/secre\\U00000074",
            "/store/a\\b",
            "/store/a\"b",
            "/store/a{b}",
            "/store/a|b",
            "/store/a^b",
            "/store/a`b",
            "/store/%zz",
        ] {
            for method in ["PUT", "POST", "DELETE", "GET"] {
                let request = store_request(method, path, Some("application/n-triples"), document);
                let refused = answer(&request, &restricted, &settings, &writing);
                assert_eq!(refused.status, 400, "{method} {path}: {}", body(&refused));
                assert!(
                    body(&refused).contains("invalid graph IRI"),
                    "{method} {path}"
                );
                assert_eq!(memory.dump(), state, "{method} {path}");
                let seen = context(
                    &request,
                    &settings,
                    &memory,
                    "oxigraph",
                    "203.0.113.7",
                    1000,
                );
                assert_eq!(
                    (seen.target, seen.unreadable),
                    (None, true),
                    "{method} {path}"
                );
            }
        }
        // the token parses the graph parameter the same way
        let seen = context(
            &store_request(
                "PUT",
                "/store?graph=http%3A%2F%2Fbridge.test%2Fstore%2Fsecre%5Cu0074",
                Some("text/turtle"),
                b"",
            ),
            &settings,
            &memory,
            "oxigraph",
            "c",
            1000,
        );
        assert_eq!((seen.target, seen.unreadable), (None, true));
        // an allowed IRI goes through, and the token sees the one that is written
        let seen = context(
            &store_request("PUT", "/store/a%20b", Some("text/turtle"), b""),
            &settings,
            &memory,
            "oxigraph",
            "c",
            1000,
        );
        assert_eq!(
            (seen.target.as_deref(), seen.unreadable),
            (Some("http://bridge.test/store/a%20b"), false)
        );
        // GreyCat-native architecture: the protocol graphs are parsed before going to GreyCat
        let facade_settings = Settings {
            engine_in_source: true,
            ..settings.clone()
        };
        for url in [
            "/sparql?query=ASK%7B%7D&default-graph-uri=http%3A%2F%2Fexample.org%2Fa%5Cu0074",
            "/sparql?query=ASK%7B%7D&named-graph-uri=http%3A%2F%2Fexample.org%2F%25zz",
        ] {
            let request = Request {
                method: "GET",
                url,
                content_type: None,
                accept: None,
                authorization: None,
                body: b"",
            };
            assert_eq!(
                answer(&request, &memory, &facade_settings, &NO_WRITING).status,
                400,
                "{url}"
            );
        }
        let update = post(
            "/sparql?using-graph-uri=http%3A%2F%2Fexample.org%2Fa%5Cu0074",
            "application/sparql-update",
            b"DELETE { ?s ?p ?o } WHERE { ?s ?p ?o }",
            None,
        );
        assert_eq!(
            answer(&update, &memory, &facade_settings, &NO_WRITING).status,
            400
        );
        assert_eq!(memory.dump(), state);
    }

    #[test]
    fn the_whole_dataset_is_read_and_extended_in_nquads_and_trig() {
        let memory = sample();
        let mut read = store_request("GET", "/store", None, b"");
        read.accept = Some("application/n-quads");
        let all = answer(&read, &memory, &writable(), &NO_WRITING);
        assert_eq!(
            (all.status, all.content_type.as_str()),
            (200, "application/n-quads")
        );
        // three triples from the default graph, two from the named graph, which carry its name
        assert_eq!(body(&all).lines().count(), 5);
        assert_eq!(
            body(&all)
                .lines()
                .filter(|l| l.ends_with("<http://example.org/g> ."))
                .count(),
            2
        );
        read.accept = Some("application/trig");
        let trig = answer(&read, &memory, &writable(), &NO_WRITING);
        assert!(body(&trig).contains("<http://example.org/g> {"));
        // what is written reads back: the same dataset, added to an empty source
        let copy = Memory::new(&[]);
        let add = store_request("POST", "/store", Some("application/trig"), &trig.body);
        assert_eq!(answer(&add, &copy, &writable(), &NO_WRITING).status, 204);
        assert_eq!(copy.dump().len(), 5);
        assert_eq!(copy.graphs().unwrap(), vec!["http://example.org/g"]);
        let quads = store_request(
            "POST",
            "/store",
            Some("application/n-quads"),
            b"<http://example.org/a> <http://example.org/p> \"1\" <http://example.org/h> .\n<http://example.org/a> <http://example.org/p> \"2\" .\n",
        );
        assert_eq!(answer(&quads, &copy, &writable(), &NO_WRITING).status, 204);
        assert_eq!(
            copy.graphs().unwrap(),
            vec!["http://example.org/g", "http://example.org/h"]
        );
        assert_eq!(copy.dump().len(), 7);
        // a single-graph document, without a named target graph: the bridge creates a graph and returns its IRI
        let turtle = store_request(
            "POST",
            "/store",
            Some("text/turtle"),
            b"<http://example.org/a> <http://example.org/p> 3 .",
        );
        assert_eq!(answer(&turtle, &copy, &writable(), &NO_WRITING).status, 400);
        let settings = Settings {
            writable: true,
            base_iri: Some("http://bridge.test/sparql".into()),
            ..Settings::default()
        };
        let created = answer(&turtle, &copy, &settings, &NO_WRITING);
        assert_eq!(
            (created.status, created.location.as_deref()),
            (201, Some("http://bridge.test/store/gt"))
        );
        assert!(
            copy.graphs()
                .unwrap()
                .contains(&"http://bridge.test/store/gt".to_owned())
        );
        let read = answer(
            &store_request("GET", "/store/gt", None, b""),
            &copy,
            &settings,
            &NO_WRITING,
        );
        assert_eq!((read.status, body(&read).lines().count()), (200, 1));
        assert_eq!(
            answer(&quads, &copy, &Settings::default(), &NO_WRITING).status,
            403
        );
        assert_eq!(
            answer(
                &store_request("DELETE", "/store", None, b""),
                &copy,
                &writable(),
                &NO_WRITING
            )
            .status,
            405
        );
    }

    #[test]
    fn several_documents_are_posted_at_once_as_a_multipart_body() {
        let memory = sample();
        let body = b"--f\r\nContent-Disposition: form-data; name=\"a\"; filename=\"a.ttl\"\r\nContent-Type: text/turtle\r\n\r\n<http://example.org/a> <http://example.org/p> 1 . _:n <http://example.org/p> 2 .\r\n--f\r\nContent-Disposition: form-data; name=\"b\"; filename=\"b.nt\"\r\n\r\n_:n <http://example.org/p> \"3\" .\r\n--f--\r\n";
        let post = store_request(
            "POST",
            "/store?graph=http%3A%2F%2Fexample.org%2Fnew",
            Some("multipart/form-data; boundary=f"),
            body,
        );
        assert_eq!(answer(&post, &memory, &writable(), &NO_WRITING).status, 201);
        let stored: Vec<String> = memory
            .dump()
            .into_iter()
            .filter(|l| l.starts_with("http://example.org/new"))
            .collect();
        assert_eq!(stored.len(), 3);
        // the same blank node label in two documents names two nodes
        assert_eq!(
            stored
                .iter()
                .filter(|l| l.contains("_:"))
                .map(|l| l.split(' ').nth(1).unwrap_or(""))
                .collect::<std::collections::BTreeSet<_>>()
                .len(),
            2
        );
        // a body that cannot be split, or an unreadable part: nothing is written
        let broken = store_request(
            "POST",
            "/store?graph=http%3A%2F%2Fexample.org%2Fnew",
            Some("multipart/form-data; boundary=f"),
            b"no boundary",
        );
        assert_eq!(
            answer(&broken, &memory, &writable(), &NO_WRITING).status,
            400
        );
        let bad_part = store_request(
            "POST",
            "/store?graph=http%3A%2F%2Fexample.org%2Fnew",
            Some("multipart/form-data; boundary=f"),
            b"--f\r\nContent-Type: text/turtle\r\n\r\nnot turtle\r\n--f--",
        );
        assert_eq!(
            answer(&bad_part, &memory, &writable(), &NO_WRITING).status,
            400
        );
        assert_eq!(
            memory
                .dump()
                .iter()
                .filter(|l| l.starts_with("http://example.org/new"))
                .count(),
            3
        );
    }

    #[test]
    fn the_graph_store_refuses_what_it_cannot_do() {
        let memory = sample();
        assert_eq!(
            answer(
                &store_request("GET", "/store", None, b""),
                &memory,
                &writable(),
                &NO_WRITING
            )
            .status,
            400
        );
        let closed = store_request("PUT", "/store?default", Some("text/turtle"), b"");
        assert_eq!(
            answer(&closed, &memory, &Settings::default(), &NO_WRITING).status,
            403
        );
        let unreadable = store_request(
            "PUT",
            "/store?default",
            Some("text/turtle"),
            b"this is not turtle",
        );
        assert_eq!(
            answer(&unreadable, &memory, &writable(), &NO_WRITING).status,
            400
        );
        let unknown = store_request("PUT", "/store?default", Some("image/png"), b"");
        assert_eq!(
            answer(&unknown, &memory, &writable(), &NO_WRITING).status,
            400
        );
        assert_eq!(
            answer(
                &store_request("PATCH", "/store?default", None, b""),
                &memory,
                &writable(),
                &NO_WRITING
            )
            .status,
            405
        );
        assert_eq!(memory.dump().len(), 5);
    }

    #[test]
    fn the_protocol_can_choose_the_dataset_of_an_update() {
        let memory = sample();
        let text = b"INSERT { GRAPH <http://example.org/out> { ?s <http://example.org/seen> ?o } } WHERE { ?s <http://example.org/country> ?o }";
        // without a parameter: the default graph, two cities
        assert_eq!(
            answer(
                &post("/sparql", "application/sparql-update", text, None),
                &memory,
                &writable(),
                &NO_WRITING
            )
            .status,
            200
        );
        assert_eq!(
            memory
                .dump()
                .iter()
                .filter(|l| l.starts_with("http://example.org/out"))
                .count(),
            2
        );
        // using-graph-uri: the named graph serves as the default graph, one more city
        let url = "/sparql?using-graph-uri=http%3A%2F%2Fexample.org%2Fg";
        assert_eq!(
            answer(
                &post(url, "application/sparql-update", text, None),
                &memory,
                &writable(),
                &NO_WRITING
            )
            .status,
            200
        );
        assert_eq!(
            memory
                .dump()
                .iter()
                .filter(|l| l.starts_with("http://example.org/out"))
                .count(),
            3
        );
        // the protocol and the update do not both choose
        let with = b"WITH <http://example.org/g> DELETE { ?s ?p ?o } WHERE { ?s ?p ?o }";
        assert_eq!(
            answer(
                &post(url, "application/sparql-update", with, None),
                &memory,
                &writable(),
                &NO_WRITING
            )
            .status,
            400
        );
        assert!(names_its_dataset(
            "delete { ?s ?p ?o } using <http://example.org/g> where { ?s ?p ?o }"
        ));
        assert!(!names_its_dataset(
            "INSERT DATA { <http://example.org/using> <http://example.org/with> \"USING WITH\" } # WITH"
        ));
    }

    #[test]
    fn relative_addresses_are_resolved_against_the_endpoint() {
        let memory = sample();
        let settings = Settings {
            writable: true,
            base_iri: Some("http://bridge.example/sparql".into()),
            ..Settings::default()
        };
        let insert = post(
            "/sparql",
            "application/sparql-update",
            b"INSERT DATA { <http://example.org/s> <http://example.org/p> <test> }",
            None,
        );
        assert_eq!(answer(&insert, &memory, &settings, &NO_WRITING).status, 200);
        assert!(
            memory.dump().contains(
                &"- <http://example.org/s> <http://example.org/p> <http://bridge.example/test>"
                    .to_owned()
            )
        );
        // without a base IRI, a relative IRI is refused
        assert_eq!(
            answer(&insert, &memory, &writable(), &NO_WRITING).status,
            400
        );
    }

    #[test]
    fn the_endpoint_describes_itself() {
        let memory = sample();
        let settings = Settings {
            writable: true,
            base_iri: Some("http://bridge.example/sparql".into()),
            ..Settings::default()
        };
        let request = Request {
            method: "GET",
            url: "/sparql",
            content_type: None,
            accept: Some("application/n-triples"),
            authorization: None,
            body: b"",
        };
        let response = answer(&request, &memory, &settings, &NO_WRITING);
        assert_eq!(
            (response.status, response.content_type.as_str()),
            (200, "application/n-triples")
        );
        let described = body(&response);
        let sd = "http://www.w3.org/ns/sparql-service-description#";
        assert!(described.contains(&format!("<{sd}endpoint> <http://bridge.example/sparql>")));
        assert!(described.contains(&format!("<{sd}supportedLanguage> <{sd}SPARQL11Update>")));
        assert!(described.contains(&format!("<{sd}name> <http://example.org/g>")));
        assert!(described.contains("<http://www.w3.org/ns/formats/SPARQL_Results_JSON>"));
        // read-only, it does not announce writing; by default, it describes itself in Turtle
        let read_only = answer(
            &Request {
                accept: None,
                ..request
            },
            &memory,
            &Settings::default(),
            &NO_WRITING,
        );
        assert_eq!(read_only.content_type, "text/turtle");
        assert!(!body(&read_only).contains("SPARQL11Update"));
    }

    #[test]
    fn a_federated_query_asks_the_other_endpoint_and_joins_what_it_answers() {
        let memory = sample();
        let asked = std::sync::Arc::new(std::sync::Mutex::new(Vec::<(String, String)>::new()));
        let seen = std::sync::Arc::clone(&asked);
        let remote: Remote = std::sync::Arc::new(move |endpoint: &str, query: &str| {
            seen.lock()
                .unwrap()
                .push((endpoint.to_owned(), query.to_owned()));
            // (a variable outside the block, returned in addition by the instance, is not kept)
            Ok(std::sync::Arc::new(br#"{"head":{"vars":["city","mayor","outside"]},"results":{"bindings":[
                {"city":{"type":"uri","value":"http://example.org/nantes"},"mayor":{"type":"literal","value":"A"},"outside":{"type":"literal","value":"H"}},
                {"city":{"type":"uri","value":"http://example.org/brest"},"mayor":{"type":"literal","value":"B"}}]}}"#.to_vec()))
        });
        let writing = Writing {
            remote: Some(remote),
            identified: Vec::new(),
            words: None,
            load: &no_load,
            mark: "t",
            cancel: None,
            answer_max: 0,
            granted: None,
        };
        let url = query(
            "SELECT ?city ?mayor WHERE { ?city <http://example.org/country> <http://example.org/france> SERVICE <http://elsewhere/sparql> { ?city <http://example.org/mayor> ?mayor } }",
        );
        let request = Request {
            method: "GET",
            url: &url,
            content_type: None,
            accept: Some("text/csv"),
            authorization: None,
            body: b"",
        };
        // only Nantes is both here and there
        assert_eq!(
            body(&answer(&request, &memory, &Settings::default(), &writing)),
            "city,mayor\r\nhttp://example.org/nantes,A\r\n"
        );
        assert_eq!(
            body(&answer(
                &Request {
                    url: &query(
                        "SELECT ?city ?mayor ?outside WHERE { SERVICE <http://elsewhere/sparql> { ?city <http://example.org/mayor> ?mayor } }"
                    ),
                    ..request
                },
                &memory,
                &Settings::default(),
                &writing
            )),
            "city,mayor,outside\r\nhttp://example.org/nantes,A,\r\nhttp://example.org/brest,B,\r\n"
        );
        let asked = asked.lock().unwrap();
        assert_eq!(asked[0].0, "http://elsewhere/sparql");
        assert!(asked[0].1.contains("SELECT") && asked[0].1.contains("<http://example.org/mayor>"));
        // without outbound access, a federated query is refused (400), unless it is SILENT
        let refused = answer(&request, &memory, &Settings::default(), &NO_WRITING);
        assert!(
            refused.status == 400 && body(&refused).contains("BRIDGE_FEDERATION"),
            "{}",
            body(&refused)
        );
        let silent = query(
            "SELECT * WHERE { SERVICE SILENT <http://elsewhere/sparql> { ?city <http://example.org/mayor> ?mayor } }",
        );
        assert_eq!(
            answer(
                &Request {
                    url: &silent,
                    ..request
                },
                &memory,
                &Settings::default(),
                &NO_WRITING
            )
            .status,
            200
        );
    }

    /// In the embedded Oxigraph architecture, a value returned by a source that XML cannot carry does not cause a 406,
    /// which would count against a token holder. In a federated query, it is a failure during evaluation:
    /// 502, with a fixed text, without the value. A remote call failure keeps its own code (here 429, the ceiling). The
    /// same value, read here without a SERVICE block, remains a format refusal.
    #[test]
    fn a_failure_while_computing_a_federated_query_is_told_by_its_code_only() {
        let remote: Remote = std::sync::Arc::new(|_: &str, _: &str| {
            Ok(std::sync::Arc::new(br#"{"head":{"vars":["y"]},"results":{"bindings":[{"y":{"type":"literal","value":"caf\u00e9 a\u0001b"}}]}}"#.to_vec()))
        });
        let writing = Writing {
            remote: Some(remote),
            identified: Vec::new(),
            words: None,
            load: &no_load,
            mark: "t",
            cancel: None,
            answer_max: 0,
            granted: None,
        };
        let federated = query("SELECT * WHERE { SERVICE <http://elsewhere/sparql> { ?x ?p ?y } }");
        let request = Request {
            method: "GET",
            url: &federated,
            content_type: None,
            accept: Some("application/sparql-results+xml"),
            authorization: None,
            body: b"",
        };
        let answered = answer(&request, &Memory::default(), &Settings::default(), &writing);
        assert!(
            answered.status == 502 && body(&answered) == crate::federation::FAILED_IN_CALCULATION,
            "{} {}",
            answered.status,
            body(&answered)
        );
        let csv = answer(
            &Request {
                accept: Some("text/csv"),
                ..request
            },
            &Memory::default(),
            &Settings::default(),
            &writing,
        );
        assert_eq!(csv.status, 200, "{}", body(&csv));
        let capped: Remote = std::sync::Arc::new(|_: &str, _: &str| {
            Err(crate::federation::Failure {
                why: "ceiling".into(),
                status: 429,
                stops: true,
            })
        });
        let writing = Writing {
            remote: Some(capped),
            ..writing
        };
        assert_eq!(
            answer(&request, &Memory::default(), &Settings::default(), &writing).status,
            429
        );
        let memory = Memory::new(&[(
            None,
            "<http://example.org/s>",
            "<http://example.org/p>",
            "\"a\\u0001b\"",
        )]);
        let alone = query("SELECT ?o WHERE { ?s ?p ?o }");
        assert_eq!(
            answer(
                &Request {
                    url: &alone,
                    ..request
                },
                &memory,
                &Settings::default(),
                &writing
            )
            .status,
            406
        );
    }

    /// In the GreyCat-native architecture, a 4xx GreyCat refusal of a text rewritten with the
    /// solutions of a SERVICE block is a failure of the instances (502), whatever its status: it never counts
    /// against the client. The same refusal of a text sent unchanged remains a refusal of the query.
    /// The status is not read from the message, which quotes the source value: otherwise, a value carrying the
    /// `source::DENIED` or `source::TOO_LONG` text would cause a 403, with the whole message.
    #[test]
    fn a_refusal_of_greycat_on_a_rewritten_text_is_a_failure_of_the_instances() {
        let remote: Remote = std::sync::Arc::new(|_: &str, _: &str| {
            Ok(std::sync::Arc::new(br#"{"head":{"vars":["x","p"]},"results":{"bindings":[{"x":{"type":"uri","value":"urn:x"},"p":{"type":"uri","value":"urn:p"}}]}}"#.to_vec()))
        });
        let writing = Writing {
            remote: Some(remote),
            identified: Vec::new(),
            words: None,
            load: &no_load,
            mark: "t",
            cancel: None,
            answer_max: 0,
            granted: None,
        };
        let settings = Settings {
            engine_in_source: true,
            ..Settings::default()
        };
        let federated =
            query("SELECT * WHERE { SERVICE <http://elsewhere/sparql> { ?x ?p ?y } ?s ?p ?o }");
        let plain = query("SELECT * WHERE { ?s ?p ?o }");
        let refusals = [
            (
                "sparql_api::query_as : HTTP 400 execution: permission denied: word search is not allowed to a token that hides predicates",
                403,
            ),
            (
                "sparql_api::query_as : HTTP 400 expected SELECT or ASK at 0",
                400,
            ),
            // the same words without GreyCat's status: not a refusal GreyCat made of the request, a failure, 502
            ("expected SELECT or ASK at 0", 502),
            (crate::source::NO_FORMAT, 406),
            (
                "sparql_api::query_as : HTTP 400 format: the value \"permission denied deadline exceeded\\u0001\" contains the character U+0001, which XML 1.0 cannot carry",
                406,
            ),
            (
                "sparql_api::query_as : HTTP 400 format: the value \"permission denied GreyCat does not answer the bridge\\u0001\"",
                406,
            ),
            // these words further on in what GreyCat says: neither 403 nor 504
            (
                "sparql_api::query_as : HTTP 400 parse: unexpected \"permission denied\" at 1:8",
                400,
            ),
            (
                "sparql_api::query_as : HTTP 400 execution: regex \"deadline exceeded\" is invalid",
                500,
            ),
        ];
        for (said, alone) in refusals {
            let mut memory = Memory::default();
            memory.engine_answer = Some(Err(said.into()));
            let request = Request {
                method: "GET",
                url: &federated,
                content_type: None,
                accept: Some("text/csv"),
                authorization: None,
                body: b"",
            };
            let answered = answer(&request, &memory, &settings, &writing);
            assert!(
                answered.status == 502
                    && body(&answered) == crate::federation::FAILED_IN_CALCULATION,
                "{said}: {} {}",
                answered.status,
                body(&answered)
            );
            let answered = answer(
                &Request {
                    url: &plain,
                    ..request
                },
                &memory,
                &settings,
                &writing,
            );
            assert_eq!(answered.status, alone, "{said}: {}", body(&answered));
        }
    }

    #[test]
    /// If the token judged the request as parsed by the bridge, a text two parsers read differently would let GreyCat
    /// run a request the token never judged: a comment that one parser ends at a carriage return and the other does
    /// not would hide a `DROP`. In the GreyCat-native architecture, GreyCat describes the request to the bridge, and
    /// the text goes out as the client wrote it: the same text is judged then run, by the same parser.
    fn with_a_token_greycat_runs_the_request_the_token_judged() {
        use crate::source::Described;
        let hidden_drop = "INSERT DATA { GRAPH <urn:g:alice> { <urn:a> <urn:b> 'c' } } #\r; INSERT DATA { GRAPH <urn:g:alice> { <urn:a> <urn:b> \'\'\'\n; DROP GRAPH <urn:g:victim> #\'\'\' } }";
        let hidden_select =
            "# \r ASK { FILTER(\'\'\'\n SELECT ?s ?o { GRAPH ?g { ?s ?p ?o } } #\'\'\') }";
        let settings = Settings {
            engine_in_source: true,
            writable: true,
            base_iri: Some("http://bridge.test/sparql".into()),
            ..Settings::default()
        };
        let update = post(
            "/sparql",
            "application/sparql-update",
            hidden_drop.as_bytes(),
            None,
        );
        let query = post(
            "/sparql",
            "application/sparql-query",
            hidden_select.as_bytes(),
            None,
        );
        // a description that differs from the bridge's parsing, as given by a parser that ends a comment only at a
        // line feed (GreyCat ends it at a carriage return too: `described_test.gcl`)
        let mut memory = Memory::default();
        memory.engine_answer = Some(Ok(r#"{"head":{},"boolean":true}"#.into()));
        memory.engine_described = Some(Ok(Described {
            updates: vec!["insert".into(), "drop".into()],
            targets: vec!["urn:g:victim".into(), "urn:g:alice".into()],
            ..Described::default()
        }));
        // the bridge sees only two INSERTs: its own parsing is not what the token is told
        let by_the_bridge = facts(hidden_drop, true, &settings).unwrap();
        assert_eq!(by_the_bridge.updates, ["insert", "insert"]);
        let said = context(&update, &settings, &memory, "greycat", "203.0.113.7", 1000);
        assert_eq!(said.operation, "write");
        assert_eq!(said.updates, ["drop", "insert"]);
        assert_eq!(said.more_targets, ["urn:g:alice", "urn:g:victim"]);
        assert!(!said.unreadable);
        // the token that forbids dropping a graph refuses this update, and so does the one that limits graphs
        let (private, public) = crate::tokens::new_keys();
        let tokens = crate::tokens::Tokens::new(&public, "").unwrap();
        let writer = crate::tokens::issue(
            &private,
            &crate::tokens::Issue {
                user: "alice".into(),
                right: "write".into(),
                ..crate::tokens::Issue::default()
            },
        )
        .unwrap();
        let no_drop = crate::tokens::attenuate(
            &public,
            &writer,
            &crate::tokens::Narrowing {
                rules: vec![r#"reject if update("drop")"#.into()],
                ..crate::tokens::Narrowing::default()
            },
        )
        .unwrap();
        assert!(matches!(
            tokens.check(&no_drop, &said),
            Err(crate::tokens::Refusal::Forbidden(_))
        ));
        // with the bridge's parsing, the same token would let it through
        let by_spargebra = context(
            &update,
            &Settings {
                engine_in_source: false,
                ..settings.clone()
            },
            &memory,
            "oxigraph",
            "203.0.113.7",
            1000,
        );
        assert_eq!(by_spargebra.updates, ["insert"]);
        assert!(tokens.check(&no_drop, &by_spargebra).is_ok());
        // the described text is the one sent for execution, byte for byte, carriage return included
        let judged = Writing {
            granted: Some(true),
            ..NO_WRITING
        };
        assert_eq!(answer(&update, &memory, &settings, &judged).status, 200);
        let sent = memory
            .engine_asked
            .lock()
            .unwrap()
            .last()
            .unwrap()
            .0
            .clone();
        let described = memory
            .engine_described_asked
            .lock()
            .unwrap()
            .first()
            .unwrap()
            .clone();
        assert_eq!(
            sent,
            format!("BASE <http://bridge.test/sparql>\n{hidden_drop}")
        );
        assert_eq!(described, (sent.clone(), true));
        assert!(sent.contains('\r'));
        // for a read: GreyCat says it will run a SELECT, and that is what the token judges
        memory.engine_described = Some(Ok(Described {
            form: Some("select".into()),
            ..Described::default()
        }));
        let seen = context(&query, &settings, &memory, "greycat", "203.0.113.7", 1000);
        assert_eq!(seen.form.as_deref(), Some("select"));
        assert_eq!(
            facts(hidden_select, false, &settings)
                .unwrap()
                .form
                .as_deref(),
            Some("ask")
        );
        let reader = Writing {
            granted: Some(false),
            ..NO_WRITING
        };
        assert_eq!(answer(&query, &memory, &settings, &reader).status, 200);
        assert_eq!(
            memory.engine_asked.lock().unwrap().last().unwrap().0,
            format!("BASE <http://bridge.test/sparql>\n{hidden_select}")
        );
        assert_eq!(
            *memory
                .engine_described_asked
                .lock()
                .unwrap()
                .last()
                .unwrap(),
            (
                format!("BASE <http://bridge.test/sparql>\n{hidden_select}"),
                false
            )
        );
        // without a token, the query goes out the same way
        assert_eq!(answer(&query, &memory, &settings, &NO_WRITING).status, 200);
        assert_eq!(
            memory.engine_asked.lock().unwrap().last().unwrap().0,
            format!("BASE <http://bridge.test/sparql>\n{hidden_select}")
        );
    }

    /// In the GreyCat-native architecture, everything the bridge tells the token about a request comes from the source.
    #[test]
    fn in_the_greycat_native_architecture_the_source_describes_the_request_to_the_token() {
        use crate::source::Described;
        let settings = Settings {
            engine_in_source: true,
            writable: true,
            ..Settings::default()
        };
        let said = |memory: &Memory, request: &Request<'_>| {
            context(request, &settings, memory, "greycat", "203.0.113.7", 1000)
        };
        let update = post(
            "/sparql",
            "application/sparql-update",
            b"INSERT DATA { <http://example.org/x> <http://example.org/p> 1 }",
            None,
        );
        let query = post(
            "/sparql",
            "application/sparql-query",
            b"SELECT * { ?s ?p ?o }",
            None,
        );
        // each fact of the summary reaches the context: form, kinds sorted without duplicates, graphs, words, SERVICE
        let mut memory = Memory::default();
        memory.engine_described = Some(Ok(Described {
            form: None,
            updates: vec!["insert".into(), "drop".into(), "insert".into()],
            targets: vec![
                "?".into(),
                "http://example.org/g".into(),
                "default".into(),
                "*".into(),
                "http://example.org/g".into(),
            ],
            words: true,
            service: true,
        }));
        let told = said(&memory, &update);
        assert_eq!(told.updates, ["drop", "insert"]);
        assert_eq!(
            told.more_targets,
            ["*", "?", "default", "http://example.org/g"]
        );
        assert_eq!(told.features, ["words", "service"]);
        assert_eq!(
            (
                told.operation.as_str(),
                told.form.as_deref(),
                told.unreadable
            ),
            ("write", None, false)
        );
        memory.engine_described = Some(Ok(Described {
            form: Some("construct".into()),
            ..Described::default()
        }));
        let told = said(&memory, &query);
        assert_eq!(
            (
                told.operation.as_str(),
                told.form.as_deref(),
                told.features.len()
            ),
            ("read", Some("construct"), 0)
        );
        // a text that the engine cannot parse, or a source that describes nothing: unreadable, refused with a token
        memory.engine_described = Some(Err("expected SELECT".into()));
        assert!(said(&memory, &query).unreadable);
        struct Mute;
        impl Source for Mute {
            fn page(
                &self,
                _: &crate::source::Pattern,
                _: Option<&str>,
                _: u64,
            ) -> Result<crate::source::Page, SourceError> {
                Ok((Vec::new(), None))
            }
            fn loose_graphs(&self) -> Result<Vec<Option<String>>, SourceError> {
                Ok(Vec::new())
            }

            fn graphs(&self) -> Result<Vec<String>, SourceError> {
                Ok(Vec::new())
            }
        }
        assert!(context_of(&Mute, &query, &settings).unreadable);
        // an incomplete summary is not a summary
        assert!(Described::read(r#"{"form":"select","updates":[],"targets":[],"reads":[],"words":false,"service":false}"#).is_ok());
        assert_eq!(Described::read(r#"{"form":null,"updates":["drop"],"targets":["*"],"reads":[],"words":true,"service":false}"#).unwrap(),
            Described { form: None, updates: vec!["drop".into()], targets: vec!["*".into()], words: true, service: false });
        for broken in [
            r#"{"form":"select"}"#,
            r#"{"form":1,"updates":[],"targets":[],"words":false,"service":false}"#,
            r#"{"updates":[],"targets":[],"words":false,"service":false}"#,
            r#"{"form":null,"updates":[1],"targets":[],"words":false,"service":false}"#,
            r#"{"form":null,"updates":[],"targets":[],"words":"no","service":false}"#,
            "not JSON",
            "",
        ] {
            assert!(Described::read(broken).is_err(), "{broken}");
        }
        // in the embedded Oxigraph architecture, the source is not consulted: the bridge parses by itself
        let embedded = Settings {
            engine_in_source: false,
            ..settings.clone()
        };
        let asked_before = memory.engine_described_asked.lock().unwrap().len();
        assert_eq!(
            context(&query, &embedded, &memory, "oxigraph", "203.0.113.7", 1000)
                .form
                .as_deref(),
            Some("select")
        );
        assert_eq!(
            memory.engine_described_asked.lock().unwrap().len(),
            asked_before
        );
        // /store does not go through the engine: nothing is asked either
        let stored = post(
            "/store?graph=http://example.org/g",
            "text/turtle",
            b"<http://example.org/x> <http://example.org/p> 1 .",
            None,
        );
        assert_eq!(
            said(&memory, &stored).target.as_deref(),
            Some("http://example.org/g")
        );
        assert_eq!(
            memory.engine_described_asked.lock().unwrap().len(),
            asked_before
        );
    }

    fn context_of(
        source: &dyn Source,
        request: &Request<'_>,
        settings: &Settings,
    ) -> crate::tokens::Context {
        context(request, settings, source, "greycat", "203.0.113.7", 1000)
    }

    /// A GreyCat refusal does not give the client its call stack (module, function, line).
    #[test]
    fn a_refusal_of_greycat_is_told_without_its_stack() {
        let refused = r#"{"message":"relative IRI","stack":[{"module":"sparql_api","function":"query_as","line":244,"column":12}]}"#;
        assert_eq!(crate::greycat::refusal_of(refused), "relative IRI");
        assert_eq!(crate::greycat::refusal_of("not JSON"), "not JSON");
        assert_eq!(
            refusal(
                &SourceError(format!(
                    "sparql_api::query_as : HTTP 400 {}",
                    crate::greycat::refusal_of(r#"{"message":"execution: aborted","stack":[]}"#)
                )),
                false
            ),
            500
        );
        assert_eq!(
            refusal(
                &SourceError(format!(
                    "sparql_api::query_as : HTTP 400 {}",
                    crate::greycat::refusal_of(refused)
                )),
                false
            ),
            400
        );
    }

    #[test]
    fn as_a_facade_the_bridge_passes_the_query_and_the_wanted_format_on_and_gives_the_answer_back_as_it_is()
     {
        let mut memory = Memory::default();
        memory.engine_answer = Some(Ok(r#"{"head":{"vars":["s"]},"results":{"bindings":[{"s":{"type":"uri","value":"http://example.org/nantes"}}]}}"#.into()));
        let settings = Settings {
            engine_in_source: true,
            default_graph_is_union: true,
            ..Settings::default()
        };
        let url = query("SELECT ?s { ?s ?p ?o }");
        let mut request = Request {
            method: "GET",
            url: &url,
            content_type: None,
            accept: None,
            authorization: None,
            body: b"",
        };
        let json = answer(&request, &memory, &settings, &NO_WRITING);
        assert_eq!(
            (json.status, json.content_type.as_str()),
            (200, "application/sparql-results+json")
        );
        assert!(body(&json).contains("http://example.org/nantes"));
        // the wanted format goes with the query: the source engine writes, the bridge converts nothing
        assert_eq!(
            memory.engine_format.lock().unwrap().as_str(),
            "application/sparql-results+json"
        );
        request.accept = Some("text/csv;q=0.9, image/png");
        let csv = answer(&request, &memory, &settings, &NO_WRITING);
        assert_eq!((csv.status, csv.content_type.as_str()), (200, "text/csv"));
        assert_eq!(memory.engine_format.lock().unwrap().as_str(), "text/csv");
        assert_eq!(body(&csv), body(&json));
        // the query is passed unchanged, with the default graph setting
        assert_eq!(
            memory.engine_asked.lock().unwrap()[0],
            ("SELECT ?s { ?s ?p ?o }".to_owned(), true)
        );
        // a graph comes back in N-Triples, or in the requested format
        memory.engine_answer = Some(Ok(
            "<http://example.org/a> <http://example.org/p> \"x\" .\n".into(),
        ));
        request.accept = Some("application/n-triples");
        let graph = answer(&request, &memory, &settings, &NO_WRITING);
        assert_eq!(
            (graph.content_type.as_str(), body(&graph).as_str()),
            (
                "application/n-triples",
                "<http://example.org/a> <http://example.org/p> \"x\" .\n"
            )
        );
        request.accept = Some("text/turtle");
        let turtle = answer(&request, &memory, &settings, &NO_WRITING);
        assert_eq!(
            (
                turtle.content_type.as_str(),
                memory.engine_format.lock().unwrap().as_str()
            ),
            ("text/turtle", "text/turtle")
        );
        // the client accepts no graph format: 406, said by the engine
        request.accept = Some("text/csv");
        assert_eq!(
            answer(&request, &memory, &settings, &NO_WRITING).status,
            406
        );
        // a response without a content type is not returned
        request.accept = None;
        // an update goes out unchanged too
        let writing_settings = Settings {
            engine_in_source: true,
            writable: true,
            ..Settings::default()
        };
        let insert = post(
            "/sparql",
            "application/sparql-update",
            b"INSERT DATA { <http://example.org/x> <http://example.org/p> 1 }",
            None,
        );
        assert_eq!(
            answer(&insert, &memory, &writing_settings, &NO_WRITING).status,
            200
        );
        assert_eq!(
            memory.engine_asked.lock().unwrap().last().unwrap().0,
            "INSERT DATA { <http://example.org/x> <http://example.org/p> 1 }"
        );
        // what the engine refuses comes back as 400, with its message (GreyCat's status as `greycat::call_raw` writes it)
        memory.engine_answer = Some(Err(
            "sparql_api::query_as : HTTP 400 expected SELECT or ASK at 0".into(),
        ));
        let refused = answer(&request, &memory, &settings, &NO_WRITING);
        assert_eq!(refused.status, 400);
        assert!(body(&refused).contains("expected SELECT or ASK"));
        // what it parsed but could not do comes back as 500
        memory.engine_answer = Some(Err("execution: SERVICE is not supported".into()));
        assert_eq!(
            answer(&request, &memory, &settings, &NO_WRITING).status,
            500
        );
        // the protocol dataset goes with the query
        memory.engine_answer = Some(Ok(r#"{"head":{},"boolean":true}"#.into()));
        let chosen = format!(
            "{}&default-graph-uri=http%3A%2F%2Fexample.org%2Fg&named-graph-uri=http%3A%2F%2Fexample.org%2Fh",
            query("ASK {}")
        );
        request.url = &chosen;
        assert_eq!(
            answer(&request, &memory, &settings, &NO_WRITING).status,
            200
        );
        assert_eq!(
            *memory.engine_dataset.lock().unwrap(),
            (
                vec!["http://example.org/g".to_owned()],
                vec!["http://example.org/h".to_owned()]
            )
        );
    }

    #[test]
    fn the_words_function_asks_the_source_whether_a_value_holds_the_words() {
        // the response comes from GreyCat; here a stand-in looks for the text as is
        let words: WordsCheck =
            std::sync::Arc::new(|value, question| Ok(value.contains(question.trim_matches('"'))));
        let writing = Writing {
            remote: None,
            identified: Vec::new(),
            words: Some(words),
            load: &no_load,
            mark: "t",
            cancel: None,
            answer_max: 0,
            granted: None,
        };
        let run = |text: &str| {
            let url = query(text);
            let request = Request {
                method: "GET",
                url: &url,
                content_type: None,
                accept: Some("text/csv"),
                authorization: None,
                body: b"",
            };
            body(&answer(&request, &sample(), &Settings::default(), &writing))
        };
        assert_eq!(
            run("SELECT (<urn:greycat:contains>(\"farming sector\"@en, \"farming\") AS ?b) {}"),
            "b\r\ntrue\r\n"
        );
        assert_eq!(
            run("SELECT (<urn:greycat:contains>(\"sector\"@en, \"farming\") AS ?b) {}"),
            "b\r\nfalse\r\n"
        );
        // an argument that is not a literal: error, so an unbound variable
        assert_eq!(
            run("SELECT (<urn:greycat:contains>(<http://example.org/x>, \"farming\") AS ?b) {}"),
            "b\r\n\r\n"
        );
    }

    /// Fail fast: a word search that does not answer does not turn the value into one lacking the words, which
    /// would return 200 with missing rows. The query fails, with the status of the cause.
    #[test]
    fn a_words_search_that_fails_fails_the_query() {
        let run = |said: &'static str| {
            let words: WordsCheck = std::sync::Arc::new(move |_, _| Err(said.to_owned()));
            let writing = Writing {
                remote: None,
                identified: Vec::new(),
                words: Some(words),
                load: &no_load,
                mark: "t",
                cancel: None,
                answer_max: 0,
                granted: None,
            };
            let url = query(
                "SELECT ?b { BIND(<urn:greycat:contains>(\"farming sector\"@en, \"farming\") AS ?b) FILTER(BOUND(?b)) }",
            );
            let request = Request {
                method: "GET",
                url: &url,
                content_type: None,
                accept: Some("text/csv"),
                authorization: None,
                body: b"",
            };
            let response = answer(&request, &sample(), &Settings::default(), &writing);
            (response.status, body(&response))
        };
        let (status, said) = run("sparql_api::words_hold : GreyCat out of reach");
        assert_eq!(status, 500, "{said}");
        assert!(
            said.contains("word search") && said.contains("GreyCat out of reach"),
            "{said}"
        );
        let (status, said) = run(crate::source::DENIED);
        assert_eq!(status, 403, "{said}");
    }

    #[test]
    fn a_query_that_goes_over_its_limits_is_stopped_with_the_right_status() {
        use crate::source::{Counted, Limits};
        let memory = sample();
        let url = query("SELECT * { ?s ?p ?o . ?o ?q ?r }");
        let request = Request {
            method: "GET",
            url: &url,
            content_type: None,
            accept: None,
            authorization: None,
            body: b"",
        };
        let run = |limits: Limits| {
            let counted = Counted::new(&memory, false, limits);
            let response = answer(&request, &counted, &Settings::default(), &NO_WRITING);
            (response.status, body(&response), counted.totals().0)
        };
        // without a limit, the query goes through
        assert_eq!(run(Limits::default()).0, 200);
        // the maximum duration has already passed: 504, and nothing is asked of the source
        let (status, message, calls) = run(Limits {
            deadline: Some(std::time::Instant::now()),
            ..Limits::default()
        });
        assert_eq!((status, calls), (504, 0));
        assert!(message.contains("deadline exceeded"));
        // a call ceiling: the query stops at the ceiling, 500
        let (status, message, calls) = run(Limits {
            calls_max: 1,
            ..Limits::default()
        });
        assert_eq!((status, calls), (500, 1));
        assert!(message.contains("bridge limit exceeded: 1 calls"));
        // a ceiling on triples read
        let (status, message, _) = run(Limits {
            rows_max: 1,
            ..Limits::default()
        });
        assert_eq!(status, 500);
        assert!(message.contains("triples read, the ceiling is 1"));
    }

    #[test]
    fn a_response_over_the_ceiling_is_replaced_by_an_error() {
        let small = capped(get(&query("SELECT * { ?s ?p ?o }"), None), 1 << 20);
        assert_eq!(small.status, 200);
        let big = capped(get(&query("SELECT * { ?s ?p ?o }"), None), 10);
        assert_eq!(big.status, 500);
        assert!(body(&big).contains(&format!("{}: the response is", crate::source::TOO_MUCH)));
    }

    #[test]
    fn health_says_whether_the_source_answers() {
        assert_eq!(health(&sample()).0.status, 200);
        struct Down;
        impl Source for Down {
            fn page(
                &self,
                _: &Pattern,
                _: Option<&str>,
                _: u64,
            ) -> Result<crate::source::Page, SourceError> {
                Err(SourceError("unreachable".into()))
            }
            fn loose_graphs(&self) -> Result<Vec<Option<String>>, SourceError> {
                Ok(Vec::new())
            }

            fn graphs(&self) -> Result<Vec<String>, SourceError> {
                Err(SourceError("unreachable".into()))
            }
        }
        let (down, reason) = health(&Down);
        assert_eq!(down.status, 503);
        // the response, readable without an account, does not repeat the reason; the reason goes to the log
        assert_eq!(body(&down), "GreyCat does not answer the bridge\n");
        assert_eq!(reason.as_deref(), Some("unreachable"));
    }

    /// A write that GreyCat refuses because it conflicted with another is replayed a small number of times. A closed graph,
    /// or any other error, is not. And never beyond the request deadline.
    #[test]
    fn a_conflicting_write_is_replayed_a_few_times_and_nothing_else_is() {
        let conflicting = || {
            SourceError("load_api::apply : HTTP 400 {\"message\":\"fusion error, concurrent modification of the same key\"}".into())
        };
        let held = || {
            SourceError("load_api::apply : HTTP 400 {\"message\":\"graph <urn:g> is held by a bulk load (sorted set 7): it is closed to writes until the load ends\"}".into())
        };
        let tried = std::cell::Cell::new(0u32);
        let fast = std::time::Duration::from_millis(1);
        // in conflict twice, then applied: the client knows nothing about it
        let done = replayed(fast, || {
            tried.set(tried.get() + 1);
            if tried.get() <= 2 {
                Err(conflicting())
            } else {
                Ok(())
            }
        });
        assert!(done.is_ok() && tried.get() == 3);
        // replays are counted, for `/metrics`: two here, none for a write that goes through at the first attempt
        let replays = std::sync::atomic::AtomicU64::new(0);
        tried.set(0);
        let counted = replayed_counting(
            fast,
            || {
                tried.set(tried.get() + 1);
                if tried.get() <= 2 {
                    Err(conflicting())
                } else {
                    Ok(())
                }
            },
            &replays,
        );
        assert!(counted.is_ok() && replays.load(std::sync::atomic::Ordering::Relaxed) == 2);
        assert!(
            replayed_counting(fast, || Ok(()), &replays).is_ok()
                && replays.load(std::sync::atomic::Ordering::Relaxed) == 2
        );
        // always in conflict: four replays, then the refusal is returned
        tried.set(0);
        let refused = replayed(fast, || {
            tried.set(tried.get() + 1);
            Err(conflicting())
        });
        assert!(
            tried.get() == REPLAYS + 1
                && write_held_off(&refused.unwrap_err().0).is_some_and(|(status, _)| status == 409)
        );
        // a held graph, an outage, a refusal of the request: never replayed
        for error in [
            held(),
            SourceError(format!(
                "{} {}",
                crate::source::UNREACHABLE,
                crate::greycat::IN_THE_LOG
            )),
            SourceError("sparql_api::update : HTTP 400 {\"message\":\"expected INSERT\"}".into()),
        ] {
            tried.set(0);
            let kept = error.0.clone();
            let refused = replayed(fast, || {
                tried.set(tried.get() + 1);
                Err(SourceError(kept.clone()))
            });
            assert!(tried.get() == 1 && refused.unwrap_err().0 == error.0);
        }
        // the request deadline is closer than the wait: no replay
        tried.set(0);
        let late = crate::source::under_deadline(
            Some(std::time::Instant::now() + std::time::Duration::from_millis(100)),
            || {
                replayed(std::time::Duration::from_secs(5), || {
                    tried.set(tried.get() + 1);
                    Err(conflicting())
                })
            },
        );
        assert!(tried.get() == 1 && late.is_err());
    }

    #[test]
    fn a_failure_of_the_engine_of_the_source_has_its_own_status() {
        let status = |message: &str| refusal(&SourceError(message.into()), true);
        // a read never receives the status of a write refusal, whatever GreyCat says
        let read = |message: &str| refusal(&SourceError(message.into()), false);
        assert_eq!(
            read(
                "sparql_api::query_as : HTTP 400 graph urn:g is held by a bulk load (sorted set 7): it is closed to writes until the load ends"
            ),
            400
        );
        assert_eq!(
            read("sparql_api::query_as : HTTP 500 fusion error, concurrent modification"),
            502
        );
        let reading = failed_as(
            "the read failed",
            &"sparql_api::scan : HTTP 500 fusion error, concurrent modification",
        );
        assert!(
            reading.status == 500
                && !String::from_utf8_lossy(&reading.body).contains("nothing was written")
        );
        // a write stopped at the deadline may have gone through, and the response warns of it
        let late = failed_writing(
            "the update failed",
            &format!(
                "{}: GreyCat did not answer in time",
                crate::source::TOO_LONG
            ),
        );
        assert!(
            late.status == 504
                && String::from_utf8_lossy(&late.body).contains("GreyCat may still apply it")
        );
        // a write that GreyCat did not answer may have gone through too, and the response warns of it
        let cut = failed_writing(
            "the write failed",
            &format!(
                "{} {}",
                crate::source::UNREACHABLE,
                crate::greycat::IN_THE_LOG
            ),
        );
        assert!(cut.status == 502 && String::from_utf8_lossy(&cut.body).ends_with(MAY_HAVE_GONE));
        // an exhausted GreyCat cache is an exhausted resource (503), not a refusal (400)
        assert_eq!(
            read("sparql_api::query_as : HTTP 400 {\"message\":\"worker ran out of cache space\"}"),
            503
        );
        // the GreyCat message (function, cache size) does not go to the client
        let full = failed_writing(
            "the write failed",
            &"load_api::apply : HTTP 400 worker ran out of cache space, please increase cache or decrease worker count (used 15374432 target 14222222)",
        );
        let said = String::from_utf8_lossy(&full.body);
        assert!(
            full.status == 503
                && said.contains(CACHE_FULL)
                && !said.contains("15374432")
                && !said.contains("load_api")
                && !said.contains("worker"),
            "{said}"
        );
        // a write that never left is reported as unsent, without "may have gone through"
        let unsent = failed_writing(
            "the write failed",
            &format!(
                "{} {}; {}",
                crate::source::UNREACHABLE,
                crate::greycat::IN_THE_LOG,
                crate::greycat::NOT_SENT
            ),
        );
        assert!(
            unsent.status == 502
                && String::from_utf8_lossy(&unsent.body).ends_with(crate::greycat::NOT_SENT)
                && !String::from_utf8_lossy(&unsent.body).contains("may have gone through")
        );
        let reading = failed_as("the read failed", &crate::source::UNREACHABLE);
        assert!(
            reading.status == 502
                && !String::from_utf8_lossy(&reading.body).contains("may have gone through")
        );
        // a conflicting write is a 409 to replay, a held graph a 503, under every message GreyCat gives them,
        // and without its raw message
        assert_eq!(
            status(
                "sparql_api::update : HTTP 400 {\"message\":\"incompatible fusion, field=graph::Graph::guard, a=1 b=2\"}"
            ),
            409
        );
        assert_eq!(
            status(
                "load_api::apply : HTTP 400 fusion error, concurrent modification of the same key in core::nodeIndex"
            ),
            409
        );
        assert_eq!(
            status(
                "sparql_api::update_within : HTTP 400 execution: graph urn:g is held by a bulk load (sorted set 7): it is closed to writes until the load ends"
            ),
            503
        );
        // these words quoted by a parse error are not a write refusal
        assert_eq!(
            status(
                "sparql_api::query_as : HTTP 400 parse: unexpected \"is held by a bulk load\" at 1:20"
            ),
            400
        );
        assert_eq!(
            status(
                "sparql_api::update : HTTP 400 parse: unexpected \"fusion error\" in graph x is held by a bulk load (sorted set 7)"
            ),
            400
        );
        assert!(write_held_off("sparql_api::update : HTTP 400 {\"message\":\"graph <urn:g> is held by a bulk load (sorted set 7): it is closed to writes until the load ends\"}").is_some());
        // a literal beyond the word bound, through both architectures and through an upload
        let words = "load_api::apply_within : HTTP 400 literal with too many words: more than 65536 distinct words, the ceiling of the word index (TRIPLESTORE_WORDS_PER_LITERAL_MAX): nothing was written. Split the text into several literals";
        let refused = failed_writing("the write failed", &words);
        let said = String::from_utf8(refused.body.clone()).unwrap();
        assert!(
            refused.status == 413
                && said.contains("(65536)")
                && said.contains("TRIPLESTORE_WORDS_PER_LITERAL_MAX")
                && said.contains("Nothing was written")
                && !said.contains("load_api")
                && !said.contains(MAY_HAVE_GONE),
            "{said}"
        );
        let engine = SourceError("sparql_api::update_within : HTTP 400 {\"message\":\"literal with too many words: more than 12 distinct words\"}".into());
        assert_eq!(refusal(&engine, true), 413);
        assert!(
            write_held_off(&engine.0)
                .is_some_and(|(status, told)| status == 413 && told.contains("(12)"))
        );
        // a text quoting these words in the middle of another error is not this refusal
        assert!(write_held_off("sparql_api::update : HTTP 400 parse: unexpected \"literal with too many words: more than 1\" at 1:2").is_none());
        // a LOAD sent to the GreyCat engine: 501, a fixed text, without the function name or the GreyCat status
        let load = SourceError("sparql_api::update_within : HTTP 400 {\"message\":\"execution: LOAD is not supported by this engine: GreyCat cannot fetch <http://example.org/x>\"}".into());
        assert_eq!(refusal(&load, true), 501);
        assert!(
            write_held_off(&load.0).is_some_and(|(status, told)| status == 501
                && told.contains("/greycat/store")
                && !told.contains("sparql_api")
                && !told.contains("HTTP 400")
                && !told.contains("e/x"))
        );
        assert!(write_held_off("sparql_api::update : HTTP 400 parse: unexpected \"LOAD is not supported by this engine\" at 1:2").is_none());
        // a passed write deadline is recognised by its start only, in both forms returned by the
        // bridge HTTP client
        assert!(stopped_by_greycat_deadline(
            "load_api::apply_within : HTTP 400 write deadline passed: the write ran past the time left"
        ));
        assert!(stopped_by_greycat_deadline(
            "load_api::apply_within : HTTP 400 {\"message\":\"write deadline passed: the write ran past\"}"
        ));
        assert!(!stopped_by_greycat_deadline(
            "load_api::apply_within : HTTP 400 parse: unexpected \"write deadline passed: \" at 1:20"
        ));
        assert!(!stopped_by_greycat_deadline(&format!(
            "sparql_api::update : HTTP 400 execution: {}: the query ran longer than TRIPLESTORE_QUERY_TIMEOUT_SECONDS",
            crate::source::TOO_LONG
        )));
        let conflicting = failed_writing(
            "the write failed",
            &"load_api::apply : HTTP 400 incompatible fusion, field=graph::Graph::guard",
        );
        assert_eq!(conflicting.status, 409);
        assert!(
            String::from_utf8_lossy(&conflicting.body).contains(CONFLICTING)
                && !String::from_utf8_lossy(&conflicting.body).contains("guard")
        );
        let held = failed_writing(
            "the write failed",
            &"load_api::apply : HTTP 400 graph urn:g is held by a bulk load (sorted set 7): it is closed to writes until the load ends",
        );
        assert_eq!(held.status, 503);
        assert!(String::from_utf8_lossy(&held.body).contains(HELD));
        // what the engine cannot parse
        assert_eq!(
            status("sparql_api::query : HTTP 400 {\"message\":\"expected SELECT\"}"),
            400
        );
        // what it parsed but could not do
        assert_eq!(
            status(
                "sparql_api::query : HTTP 400 {\"message\":\"execution: SERVICE is not supported\"}"
            ),
            500
        );
        // a bridge limit
        assert_eq!(
            status(&format!(
                "{}: the request is stopped after 3 calls to GreyCat and 0 triples read",
                crate::source::TOO_LONG
            )),
            504
        );
        assert_eq!(
            status(&format!(
                "{}: 9 calls to GreyCat, the ceiling is 9",
                crate::source::TOO_MUCH
            )),
            500
        );
        // GreyCat did not answer, or answered with a server error
        assert_eq!(
            status("sparql_api::query : Network Error: timed out reading response"),
            502
        );
        assert_eq!(status("sparql_api::query : HTTP 500 internal"), 502);
    }

    /// "permission denied" (403) and "deadline exceeded" (504) are recognised at the start of what the bridge or
    /// GreyCat says, after GreyCat's `execution: `, never further on. These are common English words: a native
    /// GreyCat message, or one from a library, that carries them elsewhere keeps the status of what it is.
    #[test]
    fn the_denied_and_deadline_words_elsewhere_in_a_message_give_neither_403_nor_504() {
        use crate::source::{DENIED, TOO_LONG};
        let recognised = [
            // the bridge's own refusals
            (format!("{DENIED}: this token does not allow word search"), 403),
            (format!("{TOO_LONG}: the request has reached its maximum duration"), 504),
            (format!("{TOO_LONG}: GreyCat did not answer in time"), 504),
            // GreyCat's, in both forms the bridge's HTTP client returns
            ("sparql_api::query_as : HTTP 400 execution: permission denied: this token does not allow word search".to_owned(), 403),
            ("sparql_api::update_within : HTTP 400 {\"message\":\"execution: permission denied: this token does not write into <urn:g>\"}".to_owned(), 403),
            ("sparql_api::query_as : HTTP 400 execution: deadline exceeded: the query ran longer than TRIPLESTORE_QUERY_TIMEOUT_SECONDS".to_owned(), 504),
            ("sparql_api::query_as : HTTP 400 {\"message\":\"execution: deadline exceeded: the query ran longer than TRIPLESTORE_QUERY_TIMEOUT_SECONDS\"}".to_owned(), 504),
            // GreyCat's own deadline (GREYCAT_REQUEST_TTL), as `GreyCat::call_raw` writes its error
            ("sparql_api::query_as : HTTP 503 timeout".to_owned(), 504),
            ("sparql_api::update_counted : HTTP 503 timeout".to_owned(), 504),
            // the same, during a read of an update in the embedded architecture, which adds that nothing left
            (format!("sparql_api::scan : HTTP 503 timeout; {}", crate::greycat::NOT_SENT), 504),
        ];
        for (message, expected) in &recognised {
            for writing in [false, true] {
                assert_eq!(
                    refusal(&SourceError(message.clone()), writing),
                    *expected,
                    "{message}"
                );
            }
            assert_eq!(
                failed_as("the query failed", message).status,
                *expected,
                "{message}"
            );
        }
        // the same words further on: a quoted value, a parse error, a system error read by GreyCat, a library message
        let elsewhere = [
            (
                "sparql_api::query_as : HTTP 400 parse: unexpected \"x : HTTP 503 timeout\" : HTTP 503 timeout",
                400,
                500,
            ),
            (
                "sparql_api::query_as : HTTP 400 parse: unexpected \"permission denied\" at 1:8",
                400,
                500,
            ),
            (
                "sparql_api::query_as : HTTP 400 parse: unexpected \"deadline exceeded\" at 1:8",
                400,
                500,
            ),
            (
                "sparql_api::query_as : HTTP 400 execution: regex \"permission denied|deadline exceeded\" is invalid",
                500,
                500,
            ),
            (
                "sparql_api::scan : HTTP 500 io error: permission denied (os error 13)",
                502,
                500,
            ),
            (
                "sparql_api::scan : HTTP 500 task failed: deadline exceeded while waiting for a worker",
                502,
                500,
            ),
            (
                "sparql_api::query : Network Error: deadline exceeded while reading the response",
                502,
                500,
            ),
            (
                "the source returned an unreadable term: \"permission denied\" (deadline exceeded)",
                502,
                500,
            ),
        ];
        for (message, status, failed) in elsewhere {
            for writing in [false, true] {
                assert_eq!(
                    refusal(&SourceError(message.into()), writing),
                    status,
                    "{message}"
                );
            }
            let response = failed_as("the query failed", &message);
            assert_eq!(response.status, failed, "{message}");
            assert!(
                !String::from_utf8_lossy(&response.body)
                    .contains("the query reached its maximum duration"),
                "{message}"
            );
            let written = failed_writing("the write failed", &message);
            assert!(
                written.status != 403 && written.status != 504,
                "{message}: {}",
                written.status
            );
        }
    }

    /// Every refusal proper to the source, as the bridge writes it, keeps its status: 400 for a refusal of the
    /// request, 502 for a GreyCat failure or an unexpected response, and the status of each marker (403, 500, 503,
    /// 504). Only GreyCat's refusal of the request (" : HTTP 4") and what the source cannot do (`SourceError::cannot`)
    /// are 400: a failure of GreyCat or of the bridge is 502 whatever the form of its message. A message added to the
    /// source is added here.
    #[test]
    fn every_refusal_proper_to_the_source_keeps_its_status() {
        use crate::source::{
            ACCOUNT_REFUSED, DENIED, NO_FORMAT, NO_ROOM, TOO_LONG, TOO_MUCH, UNREACHABLE,
        };
        let in_the_log = crate::greycat::IN_THE_LOG;
        let not_sent = crate::greycat::NOT_SENT;
        let iri_most = 8;
        let long_iri =
            crate::source::Change::Create(format!("http://example.org/{}", "a".repeat(iri_most)));
        let too_long_iri =
            crate::source::too_long(&[long_iri], iri_most).expect("an IRI over the ceiling");
        let classes: Vec<(String, u16)> = vec![
            // a failure of GreyCat or of the bridge, written without any ": ": never the client's fault, 502
            ("unexpected list of revoked tokens".into(), 502),
            ("unexpected session token returned by GreyCat".into(), 502),
            ("unusable GreyCat session".into(), 502),
            ("the bridge has no GreyCat account to write with".into(), 502),
            ("unexpected list of graphs".into(), 502),
            ("unexpected query summary".into(), 502),
            ("unexpected response from the word search".into(), 502),
            ("update unusable".into(), 502),
            ("the source answered for 1 triples out of 2 asked".into(), 502),
            ("incomplete existence response".into(), 502),
            // what the source cannot do (`SourceError::cannot`): a refusal of the request
            ("this source does not evaluate queries".into(), 400),
            ("this source does not apply updates".into(), 400),
            ("this source does not describe queries".into(), 400),
            ("this source holds no list of revoked tokens".into(), 400),
            ("this source has no word search".into(), 400),
            ("this source cannot be written".into(), 400),
            // an IRI or a language tag over its ceiling, refused before any send
            (too_long_iri, 400),
            // a response the bridge cannot read, a call it cannot write: a GreyCat failure, never the client's
            ("the source returned an unreadable term: x (unexpected end)".into(), 502),
            ("cannot write the arguments: key must be a string".into(), 502),
            ("unexpected response from sparql_api::triples_held: null".into(), 502),
            ("unexpected graph name returned by GreyCat: 1".into(), 502),
            ("unexpected list of revoked tokens: identifier number 1 is not a string".into(), 502),
            ("unexpected response from GreyCat: null".into(), 502),
            ("unexpected permissions: null".into(), 502),
            ("unexpected query summary: form".into(), 502),
            ("invalid cursor: x".into(), 502),
            (format!("{NO_FORMAT}no format accepted"), 502),
            ("sparql_api::query_as: GreyCat refuses the bridge's account".into(), 502),
            (format!("internal bridge error: {}", crate::greycat::UNCOUNTED), 502),
            ("internal bridge error: a triple was added without the source saying whether it exists".into(), 502),
            // GreyCat does not answer, or refuses the bridge's account
            (format!("{UNREACHABLE} {in_the_log}"), 502),
            (format!("{UNREACHABLE} {in_the_log}; {not_sent}"), 502),
            (format!("{ACCOUNT_REFUSED} for writes: the write account is not set up in GreyCat yet (GET /ready on GreyCat answers 404 until it is), or its password no longer matches (GREYCAT_WRITE_PASSWORD). The detail is in the bridge's log"), 502),
            // the markers
            (format!("{DENIED}: this token does not allow word search"), 403),
            (format!("{TOO_LONG}: GreyCat did not answer in time"), 504),
            (format!("{TOO_LONG}: the request has reached its maximum duration"), 504),
            (format!("{TOO_LONG}: the request is stopped after 3 calls to GreyCat and 4 triples read"), 504),
            (format!("{NO_ROOM}: come back in a moment, or ask for less (BRIDGE_PENDING_MEMORY_MAX_MIB)"), 503),
            (format!("{TOO_MUCH}: GreyCat's response exceeds 8 bytes (BRIDGE_RESPONSE_MAX_MIB). Add LIMIT, or ask for less."), 500),
            (format!("{TOO_MUCH}: {}", crate::mem::TOO_BIG), 500),
            (format!("{TOO_MUCH}: the request reads too much for this endpoint. Add LIMIT, or ask for less."), 500),
            (format!("{TOO_MUCH}: 9 calls to GreyCat, the ceiling is 9"), 500),
        ];
        for (message, expected) in &classes {
            for writing in [false, true] {
                assert_eq!(
                    refusal(&SourceError(message.clone()), writing),
                    *expected,
                    "{message} (writing: {writing})"
                );
            }
        }
    }

    #[test]
    fn several_accounts_can_read_and_some_of_them_write() {
        let (readers, writers) = accounts("alice:read:a secret of more than thirty-two chars\nbob:write:pass:word:longer-than-thirty-two-chars;carol:read:x-longer-than-thirty-two-characters").unwrap();
        assert_eq!((readers.len(), writers.len()), (2, 1));
        let settings = Settings {
            writable: true,
            more_readers: readers,
            more_writers: writers,
            ..Settings::default()
        };
        let basic = |pair: &str| {
            use base64::Engine;
            format!(
                "Basic {}",
                base64::engine::general_purpose::STANDARD.encode(pair)
            )
        };
        let (alice, bob, mallory) = (
            basic("alice:a secret of more than thirty-two chars"),
            basic("bob:pass:word:longer-than-thirty-two-chars"),
            basic("alice:other"),
        );
        let memory = sample();
        let ask = |who: Option<&str>| {
            answer(
                &post("/sparql", "application/sparql-query", b"ASK {}", who),
                &memory,
                &settings,
                &NO_WRITING,
            )
            .status
        };
        let insert = |who: Option<&str>| {
            answer(
                &post(
                    "/sparql",
                    "application/sparql-update",
                    b"INSERT DATA { <http://example.org/x> <http://example.org/p> 1 }",
                    who,
                ),
                &memory,
                &settings,
                &NO_WRITING,
            )
            .status
        };
        // without an account or with a wrong password: refused
        assert_eq!((ask(None), ask(Some(&mallory))), (401, 401));
        // a reader reads and does not write; a writer does both
        assert_eq!((ask(Some(&alice)), insert(Some(&alice))), (200, 403));
        assert_eq!((ask(Some(&bob)), insert(Some(&bob))), (200, 200));
        // a badly written list is refused with the reason, without the password
        assert_eq!(
            accounts("alice:secret").unwrap_err(),
            "account 1: the form is name:right:password"
        );
        assert_eq!(
            accounts("alice:admin:secret-longer-than-thirty-two-characters").unwrap_err(),
            "account alice: the right \"admin\" is neither read nor write"
        );
        // a short or monotonous password stops start-up, without being shown
        // (the password wording comes from `config::account_password`)
        let short = accounts("alice:read:secret-longer-than-thirty-two-characters;bob:read:k7")
            .unwrap_err();
        assert!(
            short.starts_with("account 2 (bob)")
                && short.contains("the password has 2 characters, at least 32 are required")
                && !short.contains("k7"),
            "{short}"
        );
        let monotonous = accounts(&format!("bob:write:{}", "ab".repeat(20))).unwrap_err();
        assert!(
            monotonous.starts_with("account 1 (bob)")
                && monotonous.contains("the password has only 2 distinct characters")
                && !monotonous.contains("abab"),
            "{monotonous}"
        );
        assert!(accounts("").unwrap().0.is_empty());
        // the comparison does not stop at the first difference
        assert!(same("abc", "abc") && !same("abc", "abd") && !same("abc", "ab") && !same("", "a"));
    }

    fn seen(
        method: &'static str,
        url: &str,
        content_type: Option<&'static str>,
        body: &'static [u8],
    ) -> crate::tokens::Context {
        let settings = Settings {
            base_iri: Some("http://bridge.test/sparql".into()),
            ..Settings::default()
        };
        let request = Request {
            method,
            url,
            content_type,
            accept: None,
            authorization: None,
            body,
        };
        context(
            &request,
            &settings,
            &Memory::default(),
            "oxigraph",
            "203.0.113.7",
            1000,
        )
    }

    /// A prefix does not hide the word search function from the rule `reject if function("words")`.
    #[test]
    fn the_words_function_is_seen_behind_a_prefix() {
        let plain = seen(
            "GET",
            &query("ASK { ?s ?p ?o FILTER(<urn:greycat:contains>(?o, \"nantes\")) }"),
            None,
            b"",
        );
        assert_eq!(plain.features, ["words"]);
        let prefixed = seen(
            "GET",
            &query("PREFIX g: <urn:greycat:> ASK { ?s ?p ?o FILTER(g:contains(?o, \"nantes\")) }"),
            None,
            b"",
        );
        assert_eq!(prefixed.features, ["words"]);
        let predicate = seen(
            "GET",
            &query("PREFIX g: <urn:grey> PREFIX h: <urn:greycat:wo> ASK { ?s h:rds \"nantes\" }"),
            None,
            b"",
        );
        assert_eq!(predicate.features, ["words"]);
        let update = seen(
            "POST",
            "/sparql",
            Some("application/sparql-update"),
            b"PREFIX g: <urn:greycat:> INSERT { ?s <http://example.org/p> 1 } WHERE { ?s g:words \"nantes\" }",
        );
        assert_eq!(update.features, ["words"]);
        assert!(
            seen("GET", &query("ASK { ?s ?p ?o }"), None, b"")
                .features
                .is_empty()
        );
    }

    /// The token sees the graphs named in the body of an upload, and those of an update.
    #[test]
    fn the_bridge_tells_a_token_every_graph_a_request_writes() {
        let quads = seen("POST", "/store", Some("application/n-quads"), b"<http://example.org/a> <http://example.org/p> <http://example.org/b> <http://example.org/hr> .\n<http://example.org/a> <http://example.org/p> <http://example.org/c> .\n");
        assert_eq!(quads.more_targets, ["default", "http://example.org/hr"]);
        assert!(!quads.unreadable);
        let update = seen("POST", "/sparql", Some("application/sparql-update"), b"INSERT DATA { GRAPH <http://example.org/hr> { <http://example.org/a> <http://example.org/p> 1 } } ; CLEAR GRAPH <http://example.org/g>");
        assert_eq!(
            update.more_targets,
            ["http://example.org/g", "http://example.org/hr"]
        );
        assert_eq!(
            seen(
                "POST",
                "/sparql",
                Some("application/sparql-update"),
                b"DROP ALL"
            )
            .more_targets,
            ["*"]
        );
        let moved = seen(
            "POST",
            "/sparql",
            Some("application/sparql-update"),
            b"INSERT { GRAPH ?g { ?s <http://example.org/p> 1 } } WHERE { GRAPH ?g { ?s ?p ?o } }",
        );
        assert_eq!(moved.more_targets, ["?"]);
        assert_eq!(
            seen(
                "POST",
                "/sparql",
                Some("application/sparql-update"),
                b"LOAD <http://example.org/doc> INTO GRAPH <http://example.org/g>"
            )
            .more_targets,
            ["http://example.org/g"]
        );
        // a single-graph document uploaded without a named target graph creates a new graph, reported as "?"
        assert_eq!(
            seen(
                "POST",
                "/store",
                Some("text/turtle"),
                b"<http://example.org/a> <http://example.org/p> 1 ."
            )
            .more_targets,
            ["?"]
        );
        assert!(
            seen("PUT", "/store?default", Some("text/turtle"), b"")
                .more_targets
                .is_empty()
        );
        // a graph named in the address: it is the target, and the body is not parsed twice
        assert!(
            seen(
                "POST",
                "/store?graph=http%3A%2F%2Fexample.org%2Fg",
                Some("text/turtle"),
                b""
            )
            .more_targets
            .is_empty()
        );
    }

    /// In front of `/store` too, the bridge tells the token the update kind.
    #[test]
    fn the_bridge_tells_a_token_what_a_graph_store_request_does() {
        let kinds = |method: &'static str| {
            seen(
                method,
                "/store?graph=http%3A%2F%2Fexample.org%2Fg",
                Some("text/turtle"),
                b"",
            )
            .updates
        };
        assert_eq!(
            (kinds("PUT"), kinds("DELETE"), kinds("POST")),
            (
                vec!["clear".to_owned(), "insert".to_owned()],
                vec!["drop".to_owned()],
                vec!["insert".to_owned()]
            )
        );
        assert!(kinds("GET").is_empty() && kinds("HEAD").is_empty() && kinds("PATCH").is_empty());
        assert_eq!(
            seen(
                "POST",
                "/store",
                Some("application/n-quads"),
                b"<http://example.org/a> <http://example.org/p> 1 <http://example.org/g> .\n"
            )
            .updates,
            ["insert"]
        );
    }

    /// Before each replay, the request token is judged again. If it is no longer valid, nothing is replayed.
    #[test]
    fn a_conflicting_write_is_replayed_only_while_its_token_holds() {
        let conflicting = || {
            SourceError("load_api::apply : HTTP 400 {\"message\":\"fusion error, concurrent modification of the same key\"}".into())
        };
        let tried = std::cell::Cell::new(0u32);
        let write = || {
            tried.set(tried.get() + 1);
            if tried.get() <= 2 {
                Err(conflicting())
            } else {
                Ok(())
            }
        };
        let fast = std::time::Duration::from_millis(1);
        assert!(
            under_token(Some(Box::new(|| true)), || replayed(fast, write)).is_ok()
                && tried.get() == 3
        );
        tried.set(0);
        let refused = under_token(Some(Box::new(|| false)), || replayed(fast, write));
        assert!(
            tried.get() == 1
                && write_held_off(&refused.unwrap_err().0).is_some_and(|(status, _)| status == 409)
        );
        // outside the token request, nothing is kept: replaying resumes
        tried.set(0);
        assert!(replayed(fast, write).is_ok() && tried.get() == 3);
    }

    /// A request that the bridge cannot parse does not get through unseen by the token rules.
    #[test]
    fn a_request_the_bridge_cannot_read_is_flagged_for_the_token() {
        assert!(seen("GET", &query("SELECT * WHERE"), None, b"").unreadable);
        assert!(
            seen(
                "POST",
                "/sparql",
                Some("application/sparql-update"),
                b"INSERT WHERE"
            )
            .unreadable
        );
        assert!(
            seen(
                "POST",
                "/store",
                Some("application/n-quads"),
                b"<http://example.org/a> <http://example.org/p> ."
            )
            .unreadable
        );
        assert!(!seen("GET", &query("SELECT * { ?s ?p ?o }"), None, b"").unreadable);
        // the service description, without a query, is readable
        assert!(!seen("GET", "/sparql", None, b"").unreadable);
    }

    /// The triple counter sits above the rights filter. Below it, a holder would set its limit to 1 and
    /// read from the status whether a hidden triple exists.
    #[test]
    fn the_limits_of_a_token_count_only_what_its_holder_may_see() {
        use crate::source::{Counted, Limits, Restricted};
        use crate::tokens::Grant;
        let memory = sample();
        let grant = Grant {
            hidden_predicates: vec!["<http://example.org/population>".into()],
            ..Grant::default()
        };
        let one_row = Limits {
            deadline: None,
            calls_max: 0,
            rows_max: 1,
        };
        let request =
            csv("SELECT ?p { GRAPH <http://example.org/g> { <http://example.org/lyon> ?p ?o } }");
        let writing = Writing {
            granted: Some(false),
            ..NO_WRITING
        };
        // as the bridge stacks them: the token limits above the filter. A single visible triple: the query goes through.
        let restricted = Restricted::new(&memory, &grant);
        let above = Counted::new(&restricted, false, one_row);
        assert_eq!(
            answer(&request, &above, &Settings::default(), &writing).status,
            200
        );
        assert_eq!(above.totals().1, 1);
        // the reverse stacking also counts the hidden triple: the count exceeds the limit, and betrays its existence
        let below = Counted::new(&memory, false, Limits::default());
        let leaking = Restricted::new(&below, &grant);
        assert_eq!(
            answer(&request, &leaking, &Settings::default(), &writing).status,
            200
        );
        assert_eq!(below.totals().1, 2);
    }

    /// What counts under the rights filter tells the holder nothing.
    #[test]
    fn what_is_counted_under_the_rights_of_a_token_tells_its_holder_nothing() {
        use crate::source::{Counted, Limits, Restricted};
        use crate::tokens::Grant;
        // 25,000 triples in a closed graph, a single visible triple: the token call limit sees only one call
        let subjects: Vec<String> = (0..25_000)
            .map(|i| format!("<http://example.org/s{i}>"))
            .collect();
        let mut data: Vec<(Option<&str>, &str, &str, &str)> = subjects
            .iter()
            .map(|s| {
                (
                    Some("http://example.org/hr"),
                    s.as_str(),
                    "<http://example.org/p>",
                    "1",
                )
            })
            .collect();
        data.push((
            None,
            "<http://example.org/a>",
            "<http://example.org/p>",
            "1",
        ));
        let memory = Memory::new(&data);
        let grant = Grant {
            closed_graphs: vec!["http://example.org/hr".into()],
            ..Grant::default()
        };
        let restricted = Restricted::new(&memory, &grant);
        let of_token = Counted::new(
            &restricted,
            false,
            Limits {
                deadline: None,
                calls_max: 2,
                rows_max: 0,
            },
        );
        let request = csv("SELECT * { GRAPH ?g { ?s ?p ?o } }");
        assert_eq!(
            answer(&request, &of_token, &Settings::default(), &NO_WRITING).status,
            200
        );
        // the bridge ceiling, under the filter, also counts the hidden triple: its message gives no figure
        let people = Memory::new(&[
            (
                None,
                "<http://example.org/alice>",
                "<http://example.org/name>",
                "\"Alice\"",
            ),
            (
                None,
                "<http://example.org/alice>",
                "<http://example.org/salary>",
                "\"50000\"",
            ),
        ]);
        let hiding = Grant {
            hidden_predicates: vec!["<http://example.org/salary>".into()],
            ..Grant::default()
        };
        let of_bridge = Counted::new(
            &people,
            false,
            Limits {
                deadline: None,
                calls_max: 0,
                rows_max: 1,
            },
        )
        .quiet();
        let filtered = Restricted::new(&of_bridge, &hiding);
        let refused = answer(
            &csv("SELECT ?p { <http://example.org/alice> ?p ?o }"),
            &filtered,
            &Settings::default(),
            &NO_WRITING,
        );
        assert_eq!(refused.status, 500);
        assert!(
            !body(&refused).contains('2') && !body(&refused).contains("triples read"),
            "{}",
            body(&refused)
        );
        // without an attenuated token, the message keeps its figures: they help whoever has the right to see everything
        let loud = Counted::new(
            &people,
            false,
            Limits {
                deadline: None,
                calls_max: 0,
                rows_max: 1,
            },
        );
        assert!(
            body(&answer(
                &csv("SELECT ?p { <http://example.org/alice> ?p ?o }"),
                &loud,
                &Settings::default(),
                &NO_WRITING
            ))
            .contains("2 triples read")
        );
    }

    /// A predicate computed during the query does not reach the word search against the token rule.
    #[test]
    fn a_token_that_forbids_the_words_search_is_kept_at_the_source() {
        let memory = Memory::new(&[
            (
                None,
                "<http://example.org/nantes>",
                "<urn:greycat:words>",
                "\"nantes\"",
            ),
            (
                None,
                "<http://example.org/nantes>",
                "<http://example.org/p>",
                "1",
            ),
        ]);
        let guarded = crate::source::NoWords { inner: &memory };
        for text in [
            r#"SELECT ?s { BIND(IRI(CONCAT("urn:greycat:", "words")) AS ?p) LATERAL { ?s ?p "nantes" } }"#,
            r#"SELECT ?s { ?s <urn:greycat:words> "nantes" }"#,
            r#"SELECT ?s { VALUES ?p { <urn:greycat:words> } ?s ?p "nantes" }"#,
        ] {
            assert_eq!(
                answer(&csv(text), &guarded, &Settings::default(), &NO_WRITING).status,
                403,
                "{text}"
            );
        }
        // the rest goes through
        assert_eq!(
            answer(
                &csv("SELECT ?s { ?s <http://example.org/p> 1 }"),
                &guarded,
                &Settings::default(),
                &NO_WRITING
            )
            .status,
            200
        );
    }

    /// A whole graph is not built in memory before being measured.
    #[test]
    fn a_whole_graph_stops_at_the_ceiling_while_it_is_read() {
        let subjects: Vec<String> = (0..2000)
            .map(|i| format!("<http://example.org/s{i}>"))
            .collect();
        let rows: Vec<(Option<&str>, &str, &str, &str)> = subjects
            .iter()
            .map(|s| {
                (
                    None,
                    s.as_str(),
                    "<http://example.org/p>",
                    "\"a fairly long value!!!\"",
                )
            })
            .collect();
        let memory = Memory::new(&rows);
        let writing = Writing {
            answer_max: 1000,
            ..NO_WRITING
        };
        let whole = Request {
            method: "GET",
            url: "/store?default",
            content_type: None,
            accept: Some("application/n-triples"),
            authorization: None,
            body: b"",
        };
        let refused = answer(&whole, &memory, &Settings::default(), &writing);
        assert_eq!(refused.status, 500);
        assert!(body(&refused).contains(crate::source::TOO_MUCH));
        let dataset = Request {
            accept: Some("application/n-quads"),
            url: "/store",
            ..whole
        };
        assert_eq!(
            answer(&dataset, &memory, &Settings::default(), &writing).status,
            500
        );
        // under the ceiling, the graph is readable
        assert_eq!(
            answer(
                &Request {
                    url: "/store?default",
                    accept: Some("application/n-triples"),
                    ..dataset
                },
                &memory,
                &Settings::default(),
                &Writing {
                    answer_max: 10_000_000,
                    ..NO_WRITING
                }
            )
            .status,
            200
        );
    }

    /// `LOAD` does not fetch the document before the token rights are checked.
    #[test]
    fn a_load_into_a_graph_the_token_cannot_write_fetches_nothing() {
        use crate::tokens::Grant;
        let memory = sample();
        let fetched = std::cell::Cell::new(0);
        let load = |_: &str| -> Result<Loaded, String> {
            fetched.set(fetched.get() + 1);
            Ok((
                b"<http://example.org/a> <http://example.org/p> <http://example.org/b> .".to_vec(),
                Some("application/n-triples".into()),
            ))
        };
        let grant = Grant {
            write: true,
            write_graphs: Some(vec!["http://example.org/g".into()]),
            ..Grant::default()
        };
        let restricted = crate::source::Restricted::new(&memory, &grant);
        let writing = Writing {
            load: &load,
            granted: Some(true),
            ..NO_WRITING
        };
        let ask = |text: &'static [u8]| {
            let request = Request {
                method: "POST",
                url: "/sparql",
                content_type: Some("application/sparql-update"),
                accept: None,
                authorization: None,
                body: text,
            };
            answer(&request, &restricted, &writable(), &writing).status
        };
        assert_eq!(
            ask(b"LOAD <http://elsewhere.test/doc.nt> INTO GRAPH <http://example.org/hr>"),
            403
        );
        assert_eq!(ask(b"LOAD <http://elsewhere.test/doc.nt>"), 403);
        assert_eq!(fetched.get(), 0);
        assert_eq!(
            ask(b"LOAD <http://elsewhere.test/doc.nt> INTO GRAPH <http://example.org/g>"),
            200
        );
        assert_eq!(fetched.get(), 1);
    }

    #[test]
    fn the_bridge_tells_a_token_what_the_request_is() {
        let select = seen("GET", &query("SELECT * { ?s ?p ?o }"), None, b"");
        assert_eq!(
            (
                select.operation.as_str(),
                select.point.as_str(),
                select.form.as_deref()
            ),
            ("read", "sparql", Some("select"))
        );
        assert_eq!(
            (
                select.architecture.as_str(),
                select.method.as_str(),
                select.client.as_str(),
                select.now
            ),
            ("oxigraph", "GET", "203.0.113.7", 1000)
        );
        assert!(select.updates.is_empty() && select.features.is_empty() && select.target.is_none());
        for (text, form) in [
            ("ASK {}", "ask"),
            ("CONSTRUCT { ?s ?p ?o } WHERE { ?s ?p ?o }", "construct"),
            ("DESCRIBE <http://example.org/x>", "describe"),
        ] {
            assert_eq!(
                seen("GET", &query(text), None, b"").form.as_deref(),
                Some(form)
            );
        }
        // a request that the bridge cannot parse has no form
        assert_eq!(seen("GET", &query("SELEC"), None, b"").form, None);
        // the operations of an update, each one once
        let update = seen("POST", "/sparql", Some("application/sparql-update"), b"INSERT DATA { <http://example.org/a> <http://example.org/p> 1 } ; DELETE { ?s ?p ?o } INSERT { ?s <http://example.org/q> ?o } WHERE { ?s ?p ?o } ; DROP GRAPH <http://example.org/g> ; LOAD <http://example.org/d>");
        assert_eq!(update.operation, "write");
        assert_eq!(update.updates, ["delete", "drop", "insert", "load"]);
        assert_eq!(update.form, None);
        // the word search and the federated query
        let words = seen(
            "GET",
            &query("SELECT ?s { ?s <urn:greycat:words> \"x\" }"),
            None,
            b"",
        );
        assert_eq!(words.features, ["words"]);
        assert_eq!(
            seen(
                "GET",
                &query("SELECT * { SERVICE <http://example.org/x> { ?s ?p ?o } }"),
                None,
                b""
            )
            .features,
            ["service"]
        );
        // the whole graph: the method says whether it writes, and the target graph is named
        let read = seen(
            "GET",
            "/store?graph=http%3A%2F%2Fexample.org%2Fg",
            None,
            b"",
        );
        assert_eq!(
            (
                read.operation.as_str(),
                read.point.as_str(),
                read.target.as_deref()
            ),
            ("read", "store", Some("http://example.org/g"))
        );
        let put = seen("PUT", "/store?default", Some("text/turtle"), b"");
        assert_eq!(
            (put.operation.as_str(), put.target.as_deref()),
            ("write", Some("default"))
        );
        assert_eq!(
            seen("DELETE", "/store/cities", None, b"").target.as_deref(),
            Some("http://bridge.test/store/cities")
        );
        assert_eq!(
            seen("POST", "/store", Some("application/trig"), b"").target,
            None
        );
    }

    /// The data of `sample`, seen through the rights of a token.
    fn through(grant: &crate::tokens::Grant, request: &Request<'_>, memory: &Memory) -> Response {
        let restricted = crate::source::Restricted::new(memory, grant);
        let writing = Writing {
            granted: Some(grant.write),
            ..NO_WRITING
        };
        answer(request, &restricted, &writable(), &writing)
    }

    /// In a graph with a loose key, `<HTTP://EXAMPLE.ORG/salary>` names for GreyCat the same
    /// resource as `<http://example.org/salary>`. A token that hides predicates and may read such a graph is refused in the
    /// embedded Oxigraph architecture, for any request: read, write, delete. Closed in the token, the graph is no problem.
    #[test]
    fn a_token_that_hides_predicates_and_reads_a_graph_with_a_loose_key_is_refused() {
        use crate::tokens::Grant;
        let mut memory = Memory::new(&[
            (
                Some("http://example.org/hr"),
                "<http://example.org/alice>",
                "<HTTP://EXAMPLE.ORG/salary>",
                "\"50000\"",
            ),
            (
                Some("http://example.org/hr"),
                "<http://example.org/alice>",
                "<http://example.org/name>",
                "\"Alice\"",
            ),
            (
                Some("http://example.org/public"),
                "<http://example.org/brest>",
                "<http://example.org/name>",
                "\"Brest\"",
            ),
        ]);
        memory.loose = vec![Some("http://example.org/hr".into())];
        let before = memory.dump();
        let hiding = Grant {
            write: true,
            hidden_predicates: vec!["<http://example.org/salary>".into()],
            ..Grant::default()
        };
        let update = |text: &'static [u8]| Request {
            method: "POST",
            url: "/sparql",
            content_type: Some("application/sparql-update"),
            accept: None,
            authorization: None,
            body: text,
        };
        let denied = |response: &Response| {
            response.status == 403
                && String::from_utf8_lossy(&response.body).contains("whose key is loose")
        };
        // the data stored under another spelling is not readable, and no query goes through while the graph is readable
        for request in [
            csv("SELECT ?p ?o { GRAPH <http://example.org/hr> { ?s ?p ?o } }"),
            csv("SELECT ?o { GRAPH <http://example.org/public> { ?s ?p ?o } }"),
        ] {
            let response = through(
                &Grant {
                    write: false,
                    ..hiding.clone()
                },
                &request,
                &memory,
            );
            assert!(
                denied(&response),
                "{}",
                String::from_utf8_lossy(&response.body)
            );
            assert!(!String::from_utf8_lossy(&response.body).contains("50000"));
        }
        // neither writing nor deleting through another spelling of the hidden predicate
        assert!(denied(&through(&hiding, &update(b"INSERT DATA { GRAPH <http://example.org/hr> { <http://example.org/bob> <HTTP://EXAMPLE.ORG/salary> \"999999\" } }"), &memory)));
        assert!(denied(&through(&hiding, &update(b"DELETE DATA { GRAPH <http://example.org/hr> { <http://example.org/alice> <HTTP://EXAMPLE.ORG/salary> \"50000\" } }"), &memory)));
        assert_eq!(memory.dump(), before);
        // the graph with a loose key closed in the token: the rest is readable and writable, the hidden predicate stays hidden
        let closing = Grant {
            closed_graphs: vec!["http://example.org/hr".into()],
            ..hiding.clone()
        };
        let read = through(
            &Grant {
                write: false,
                ..closing.clone()
            },
            &csv("SELECT ?o { GRAPH ?g { ?s ?p ?o } }"),
            &memory,
        );
        assert_eq!(read.status, 200);
        assert!(
            String::from_utf8_lossy(&read.body).contains("Brest")
                && !String::from_utf8_lossy(&read.body).contains("Alice")
        );
        assert_eq!(through(&closing, &update(b"INSERT DATA { GRAPH <http://example.org/public> { <http://example.org/nantes> <http://example.org/name> \"Nantes\" } }"), &memory).status, 200);
        // a token that hides nothing is not concerned
        assert_eq!(
            through(
                &Grant {
                    write: false,
                    ..Grant::default()
                },
                &csv("SELECT ?o { GRAPH <http://example.org/hr> { ?s ?p ?o } }"),
                &memory
            )
            .status,
            200
        );
    }

    fn csv(text: &str) -> Request<'static> {
        let url: &'static str = Box::leak(query(text).into_boxed_str());
        Request {
            method: "GET",
            url,
            content_type: None,
            accept: Some("text/csv"),
            authorization: None,
            body: b"",
        }
    }

    #[test]
    fn a_token_reads_only_the_graphs_it_opens_whatever_the_query() {
        use crate::tokens::Grant;
        let memory = sample();
        let only_g = Grant {
            read_graphs: Some(vec!["http://example.org/g".into()]),
            ..Grant::default()
        };
        // without a right on the default graph, it is empty for this token
        assert_eq!(
            body(&through(
                &only_g,
                &csv("SELECT (COUNT(*) AS ?n) { ?s ?p ?o }"),
                &memory
            )),
            "n\r\n0\r\n"
        );
        assert_eq!(
            body(&through(
                &only_g,
                &csv("SELECT (COUNT(*) AS ?n) { GRAPH ?g { ?s ?p ?o } }"),
                &memory
            )),
            "n\r\n2\r\n"
        );
        // naming the forbidden graph, with GRAPH or FROM, gives nothing
        let default_only = Grant {
            read_graphs: Some(vec!["default".into()]),
            ..Grant::default()
        };
        assert_eq!(
            body(&through(
                &default_only,
                &csv("SELECT (COUNT(*) AS ?n) { ?s ?p ?o }"),
                &memory
            )),
            "n\r\n3\r\n"
        );
        assert_eq!(
            body(&through(
                &default_only,
                &csv("SELECT (COUNT(*) AS ?n) { GRAPH <http://example.org/g> { ?s ?p ?o } }"),
                &memory
            )),
            "n\r\n0\r\n"
        );
        assert_eq!(
            body(&through(
                &default_only,
                &csv("SELECT (COUNT(*) AS ?n) FROM <http://example.org/g> { ?s ?p ?o }"),
                &memory
            )),
            "n\r\n0\r\n"
        );
        assert_eq!(
            body(&through(
                &default_only,
                &csv("SELECT ?g { GRAPH ?g { ?s ?p ?o } }"),
                &memory
            )),
            "g\r\n"
        );
        // a graph closed by the holder
        let closed = Grant {
            closed_graphs: vec!["http://example.org/g".into()],
            ..Grant::default()
        };
        assert_eq!(
            body(&through(
                &closed,
                &csv("SELECT (COUNT(*) AS ?n) { GRAPH ?g { ?s ?p ?o } }"),
                &memory
            )),
            "n\r\n0\r\n"
        );
        // the graph list, the service description and the whole dataset follow
        let listed = through(
            &default_only,
            &store_request(
                "GET",
                "/store?graph=http%3A%2F%2Fexample.org%2Fg",
                None,
                b"",
            ),
            &memory,
        );
        assert_eq!(listed.status, 404);
        let mut whole = store_request("GET", "/store", None, b"");
        whole.accept = Some("application/n-quads");
        assert_eq!(body(&through(&only_g, &whole, &memory)).lines().count(), 2);
    }

    #[test]
    fn a_hidden_predicate_cannot_be_read_counted_or_used_to_filter() {
        use crate::tokens::Grant;
        let memory = sample();
        let no_population = Grant {
            hidden_predicates: vec!["<http://example.org/population>".into()],
            ..Grant::default()
        };
        let all = "SELECT (COUNT(*) AS ?n) { GRAPH <http://example.org/g> { ?s ?p ?o } }";
        assert_eq!(
            body(&through(&Grant::default(), &csv(all), &memory)),
            "n\r\n2\r\n"
        );
        assert_eq!(
            body(&through(&no_population, &csv(all), &memory)),
            "n\r\n1\r\n"
        );
        // neither read directly, nor guessed with a filter on its value
        assert_eq!(
            body(&through(
                &no_population,
                &csv("SELECT ?v { GRAPH ?g { ?s <http://example.org/population> ?v } }"),
                &memory
            )),
            "v\r\n"
        );
        let guess = "ASK { GRAPH ?g { <http://example.org/lyon> ?p ?v FILTER(?v > 500000) } }";
        assert!(body(&through(&Grant::default(), &csv(guess), &memory)).contains("true"));
        assert!(body(&through(&no_population, &csv(guess), &memory)).contains("false"));
        // a list of visible predicates: everything else is hidden
        let only_label = Grant {
            only_predicates: Some(vec!["<http://example.org/label>".into()]),
            ..Grant::default()
        };
        assert_eq!(
            body(&through(
                &only_label,
                &csv("SELECT ?p { ?s ?p ?o }"),
                &memory
            )),
            "p\r\nhttp://example.org/label\r\n"
        );
        // the word search would reveal that a word exists in a hidden value: it returns nothing
        assert_eq!(
            body(&through(
                &no_population,
                &csv("SELECT ?s { ?s <urn:greycat:words> \"x\" }"),
                &memory
            )),
            "s\r\n"
        );
    }

    #[test]
    fn a_token_writes_only_where_and_what_it_may_and_a_refusal_writes_nothing() {
        use crate::tokens::Grant;
        let update = |text: &'static [u8]| post("/sparql", "application/sparql-update", text, None);
        let writer = Grant {
            write: true,
            write_graphs: Some(vec!["http://example.org/draft".into()]),
            ..Grant::default()
        };
        let memory = sample();
        let before = memory.dump();
        // in the allowed graph: written
        let allowed = through(
            &writer,
            &update(b"INSERT DATA { GRAPH <http://example.org/draft> { <http://example.org/a> <http://example.org/p> 1 } }"),
            &memory,
        );
        assert_eq!(allowed.status, 200);
        assert_eq!(memory.dump().len(), before.len() + 1);
        // elsewhere: refused, and nothing is written, not even the allowed part of the request
        let state = memory.dump();
        for text in [
            &b"INSERT DATA { <http://example.org/a> <http://example.org/p> 1 }"[..],
            b"INSERT DATA { GRAPH <http://example.org/g> { <http://example.org/a> <http://example.org/p> 1 } }",
            b"INSERT DATA { GRAPH <http://example.org/draft> { <http://example.org/b> <http://example.org/p> 2 } GRAPH <http://example.org/g> { <http://example.org/b> <http://example.org/p> 2 } }",
            b"DELETE WHERE { GRAPH <http://example.org/g> { ?s ?p ?o } }",
            b"DROP GRAPH <http://example.org/g>",
            b"CLEAR DEFAULT",
            b"MOVE GRAPH <http://example.org/draft> TO GRAPH <http://example.org/g>",
        ] {
            let text: &'static [u8] = Box::leak(text.to_vec().into_boxed_slice());
            let refused = through(&writer, &update(text), &memory);
            assert_eq!(refused.status, 403, "{}", String::from_utf8_lossy(text));
            assert!(body(&refused).contains("permission denied"));
            assert_eq!(memory.dump(), state, "{}", String::from_utf8_lossy(text));
        }
        // on /store too
        let put = store_request(
            "PUT",
            "/store?graph=http%3A%2F%2Fexample.org%2Fg",
            Some("text/turtle"),
            b"<http://example.org/a> <http://example.org/p> 1 .",
        );
        assert_eq!(through(&writer, &put, &memory).status, 403);
        assert_eq!(memory.dump(), state);
        // a token that does not allow writing is refused before any evaluation
        let reader = Grant::default();
        let refused = through(
            &reader,
            &update(b"INSERT DATA { GRAPH <http://example.org/draft> { <http://example.org/c> <http://example.org/p> 3 } }"),
            &memory,
        );
        assert_eq!(
            (refused.status, body(&refused).as_str()),
            (403, "this token does not allow writing")
        );
        // a hidden predicate is not writable, and a token that does not see everything does not clear a graph
        let partial = Grant {
            write: true,
            hidden_predicates: vec!["<http://example.org/salary>".into()],
            ..Grant::default()
        };
        assert_eq!(
            through(
                &partial,
                &update(b"INSERT DATA { <http://example.org/a> <http://example.org/salary> 1 }"),
                &memory
            )
            .status,
            403
        );
        assert_eq!(
            through(
                &partial,
                &update(b"CLEAR GRAPH <http://example.org/g>"),
                &memory
            )
            .status,
            403
        );
        assert_eq!(
            through(
                &partial,
                &update(b"INSERT DATA { <http://example.org/a> <http://example.org/name> \"a\" }"),
                &memory
            )
            .status,
            200
        );
        assert_eq!(memory.dump().len(), state.len() + 1);
    }

    #[test]
    fn a_token_that_narrows_the_data_is_refused_by_the_engine_of_greycat() {
        use crate::tokens::Grant;
        let mut memory = sample();
        memory.engine_answer = Some(Ok(r#"{"head":{},"boolean":true}"#.into()));
        let settings = Settings {
            engine_in_source: true,
            writable: true,
            ..Settings::default()
        };
        let narrowed = Grant {
            read_graphs: Some(vec!["http://example.org/g".into()]),
            ..Grant::default()
        };
        let restricted = crate::source::Restricted::new(&memory, &narrowed);
        let writing = Writing {
            granted: Some(false),
            ..NO_WRITING
        };
        let refused = answer(&csv("ASK {}"), &restricted, &settings, &writing);
        assert_eq!(refused.status, 403);
        assert!(body(&refused).contains("use /sparql"));
        // when the token rights are passed to the source, the source applies them, and the query goes through
        let rights = crate::source::Rights {
            readable: Some(vec!["http://example.org/g".into()]),
            ..crate::source::Rights::default()
        };
        let passed = crate::source::under_rights(Some(rights), || {
            answer(&csv("ASK {}"), &restricted, &settings, &writing)
        });
        assert_eq!(passed.status, 200);
        // A write follows the same rule. Without rights passed on, it is refused. With them, it
        // goes to GreyCat, which applies them to what it reads and to what it writes.
        let update = Request {
            method: "POST",
            url: "/sparql",
            content_type: Some("application/sparql-update"),
            accept: None,
            authorization: None,
            body: b"INSERT DATA { <http://example.org/a> <http://example.org/p> 1 }",
        };
        let granted = Writing {
            granted: Some(true),
            ..NO_WRITING
        };
        let asked_before = memory.engine_asked.lock().unwrap().len();
        let unguarded = answer(&update, &restricted, &settings, &granted);
        assert_eq!(unguarded.status, 403);
        assert_eq!(memory.engine_asked.lock().unwrap().len(), asked_before);
        let written = crate::source::under_rights(Some(crate::source::Rights::default()), || {
            answer(&update, &restricted, &settings, &granted)
        });
        assert_eq!(written.status, 200);
        assert_eq!(memory.engine_asked.lock().unwrap().len(), asked_before + 1);
        // the rights in force are those the source sees when applying, and none outside the request
        let token = crate::source::Rights {
            writable: Some(vec!["http://example.org/g".into()]),
            rows: 1,
            no_words: true,
            ..crate::source::Rights::default()
        };
        let with_limits = crate::source::under_rights(Some(token.clone()), || {
            answer(&update, &memory, &settings, &granted)
        });
        assert_eq!(with_limits.status, 200);
        assert_eq!(
            memory
                .engine_update_rights
                .lock()
                .unwrap()
                .last()
                .unwrap()
                .as_ref(),
            Some(&token)
        );
        assert_eq!(answer(&update, &memory, &settings, &granted).status, 200);
        assert_eq!(
            memory
                .engine_update_rights
                .lock()
                .unwrap()
                .last()
                .unwrap()
                .as_ref(),
            None
        );
        // a GreyCat right refusal is a 403, neither a 400 nor a 500
        let mut refusing = sample();
        refusing.engine_answer = Some(Err(r#"sparql_api::update_within : HTTP 400 execution: permission denied: this token does not write into <http://example.org/h>"#.into()));
        let refused_by_greycat =
            crate::source::under_rights(Some(crate::source::Rights::default()), || {
                answer(&update, &refusing, &settings, &granted)
            });
        assert_eq!(refused_by_greycat.status, 403);
        // outside the request, no right is passed on any more
        assert!(crate::source::rights().is_none());
        // without data restriction, the GreyCat engine answers: the bridge does not wrap the source
        assert_eq!(
            answer(&csv("ASK {}"), &memory, &settings, &writing).status,
            200
        );
    }

    /// The worker stack holds the deepest nesting that the largest admitted
    /// text (`TEXT_MAX_KIB_HELD`) can write, in every form, braces never closed included. This
    /// holds for the optimised build, the one that is served: the debug build takes several times more
    /// stack per level, so this test does not run there.
    #[cfg(not(debug_assertions))]
    #[test]
    fn the_stack_holds_the_deepest_text_the_bridge_admits() {
        let most = (crate::config::TEXT_MAX_KIB_HELD << 10) as usize;
        let fill = |head: &str, unit: &str| {
            format!("{head}{}", unit.repeat((most - head.len()) / unit.len()))
        };
        for text in [
            fill("SELECT * WHERE {", "{"),
            fill("SELECT * WHERE { FILTER(", "("),
            fill("SELECT * WHERE { ?s ", "("),
            fill("ASK { ?s ?p (", "("),
            fill("SELECT * WHERE { ?s ?p ", "[?p"),
            format!(
                "SELECT * WHERE {{{}{}}}",
                "{".repeat(most / 2 - 10),
                "}".repeat(most / 2 - 10)
            ),
        ] {
            assert!(text.len() <= most);
            let settings = Settings {
                text_max: most,
                ..Settings::default()
            };
            // an overflow would stop the whole test process
            let read = std::thread::Builder::new()
                .stack_size(crate::WORKER_STACK)
                .spawn(move || read_query(&text, &settings).is_ok())
                .unwrap()
                .join();
            assert!(read.is_ok());
        }
    }

    /// An account declared for reading never writes, even when no write account is set.
    #[test]
    fn an_account_declared_for_reading_never_writes_even_without_any_writer() {
        let (readers, _) = accounts("alice:read:pw-longer-than-thirty-two-characters").unwrap();
        let settings = Settings {
            writable: true,
            more_readers: readers,
            ..Settings::default()
        };
        let memory = sample();
        let before = memory.dump();
        let insert = post(
            "/sparql",
            "application/sparql-update",
            b"INSERT DATA { <http://example.org/x> <http://example.org/p> 1 }",
            Some("Basic YWxpY2U6cHctbG9uZ2VyLXRoYW4tdGhpcnR5LXR3by1jaGFyYWN0ZXJz"),
        );
        assert_eq!(answer(&insert, &memory, &settings, &NO_WRITING).status, 403);
        let mut put = store_request(
            "PUT",
            "/store?default",
            Some("text/turtle"),
            b"<http://example.org/a> <http://example.org/p> 1 .",
        );
        put.authorization = Some("Basic YWxpY2U6cHctbG9uZ2VyLXRoYW4tdGhpcnR5LXR3by1jaGFyYWN0ZXJz");
        assert_eq!(answer(&put, &memory, &settings, &NO_WRITING).status, 403);
        assert_eq!(memory.dump(), before);
    }

    /// A request names one graph only: with two `graph` parameters, the log would name the first one and the bridge
    /// would write into the last one.
    #[test]
    fn a_request_names_one_graph_only() {
        let memory = sample();
        let before = memory.dump();
        for url in [
            "/store?graph=http%3A%2F%2Fexample.org%2Fa&graph=http%3A%2F%2Fexample.org%2Fb",
            "/store?default&graph=http%3A%2F%2Fexample.org%2Fb",
            "/store/x?graph=http%3A%2F%2Fexample.org%2Fb",
        ] {
            let put = store_request(
                "PUT",
                url,
                Some("text/turtle"),
                b"<http://example.org/a> <http://example.org/p> 1 .",
            );
            let settings = Settings {
                writable: true,
                base_iri: Some("http://bridge.test/sparql".into()),
                ..Settings::default()
            };
            assert_eq!(
                answer(&put, &memory, &settings, &NO_WRITING).status,
                400,
                "{url}"
            );
        }
        assert_eq!(memory.dump(), before);
    }

    #[test]
    fn the_path_says_which_engine_answers() {
        assert_eq!(
            route("/sparql?query=ASK%20%7B%7D"),
            (false, "/sparql?query=ASK%20%7B%7D")
        );
        assert_eq!(
            route("/greycat/sparql?query=ASK%20%7B%7D"),
            (true, "/sparql?query=ASK%20%7B%7D")
        );
        assert_eq!(route("/greycat/store?default"), (true, "/store?default"));
        assert_eq!(route("/greycatx/sparql"), (false, "/greycatx/sparql"));
    }

    #[test]
    fn two_queries_in_one_call_are_refused() {
        assert_eq!(
            get("/sparql?query=ASK%20%7B%7D&query=ASK%20%7B%7D", None).status,
            400
        );
        let memory = sample();
        let twice = post(
            "/sparql?update=CLEAR%20ALL",
            "application/sparql-update",
            b"CLEAR ALL",
            None,
        );
        assert_eq!(
            answer(&twice, &memory, &writable(), &NO_WRITING).status,
            400
        );
        assert_eq!(memory.dump().len(), 5);
    }

    #[test]
    fn a_source_that_fails_gives_a_500() {
        struct Broken;
        impl Source for Broken {
            fn page(
                &self,
                _: &crate::source::Pattern,
                _: Option<&str>,
                _: u64,
            ) -> Result<crate::source::Page, crate::source::SourceError> {
                Err(crate::source::SourceError("outage".into()))
            }
            fn loose_graphs(&self) -> Result<Vec<Option<String>>, crate::source::SourceError> {
                Ok(Vec::new())
            }

            fn graphs(&self) -> Result<Vec<String>, crate::source::SourceError> {
                Ok(Vec::new())
            }
        }
        let url = query("SELECT * WHERE { ?s ?p ?o }");
        let request = Request {
            method: "GET",
            url: &url,
            content_type: None,
            accept: None,
            authorization: None,
            body: b"",
        };
        let response = answer(&request, &Broken, &Settings::default(), &NO_WRITING);
        assert_eq!(response.status, 500);
        assert!(body(&response).contains("outage"));
        // an update whose read fails has written nothing, and does not say "may have gone through"
        let unreachable = format!(
            "{} {}",
            crate::source::UNREACHABLE,
            crate::greycat::IN_THE_LOG
        );
        struct Away(String);
        impl Source for Away {
            fn page(
                &self,
                _: &crate::source::Pattern,
                _: Option<&str>,
                _: u64,
            ) -> Result<crate::source::Page, crate::source::SourceError> {
                Err(crate::source::SourceError(self.0.clone()))
            }
            fn graphs(&self) -> Result<Vec<String>, crate::source::SourceError> {
                Ok(Vec::new())
            }
            fn loose_graphs(&self) -> Result<Vec<Option<String>>, crate::source::SourceError> {
                Ok(Vec::new())
            }
        }
        let update = post(
            "/sparql",
            "application/sparql-update",
            b"DELETE WHERE { ?s ?p ?o }",
            None,
        );
        let refused = answer(&update, &Away(unreachable), &writable(), &NO_WRITING);
        assert_eq!(refused.status, 502, "{}", body(&refused));
        assert!(
            body(&refused).ends_with(crate::greycat::NOT_SENT)
                && !body(&refused).contains("may have gone through"),
            "{}",
            body(&refused)
        );
    }

    /// A value carrying a character that XML 1.0 forbids is refused in XML (406,
    /// with the reason and the writable formats), by every XML format and in both architectures. The other
    /// formats return it.
    #[test]
    fn a_value_xml_cannot_hold_is_refused_in_xml_only() {
        for (value, code) in [
            ("\"a\\u0001b\"", "U+0001"),
            ("\"\\uFFFE\"", "U+FFFE"),
            ("\"\\u001F\"@fr", "U+001F"),
            ("\"a\\u000Bb\"^^<http://example.org/t>", "U+000B"),
        ] {
            let memory = Memory::new(&[
                (
                    Some("http://example.org/g"),
                    "<http://example.org/s>",
                    "<http://example.org/p>",
                    value,
                ),
                (
                    Some("http://example.org/g"),
                    "<http://example.org/s>",
                    "<http://example.org/q>",
                    "\"t\\tn\\nr\\r\"",
                ),
            ]);
            let ask = |url: &str, accept: &'static str| {
                let request = Request {
                    method: "GET",
                    url,
                    content_type: None,
                    accept: Some(accept),
                    authorization: None,
                    body: b"",
                };
                answer(&request, &memory, &Settings::default(), &NO_WRITING)
            };
            let select = query("SELECT ?o WHERE { GRAPH ?g { ?s ?p ?o } }");
            let construct = query("CONSTRUCT { ?s ?p ?o } WHERE { GRAPH ?g { ?s ?p ?o } }");
            let store = "/store?graph=http%3A%2F%2Fexample.org%2Fg";
            for (url, accept) in [
                (select.as_str(), "application/sparql-results+xml"),
                (construct.as_str(), "application/rdf+xml"),
                (store, "application/rdf+xml"),
            ] {
                let refused = ask(url, accept);
                assert_eq!(refused.status, 406, "{url} {accept}: {}", body(&refused));
                assert!(
                    body(&refused).contains(code)
                        && body(&refused).contains("XML 1.0")
                        && body(&refused).contains("text/turtle"),
                    "{}",
                    body(&refused)
                );
            }
            for (url, accept) in [
                (select.as_str(), "application/sparql-results+json"),
                (select.as_str(), "text/tab-separated-values"),
                (construct.as_str(), "application/n-triples"),
                (store, "text/turtle"),
            ] {
                assert_eq!(ask(url, accept).status, 200, "{url} {accept}");
            }
        }
        // a tab, a line feed and a carriage return are writable in XML, as is a non-ASCII letter: nothing is refused
        let memory = Memory::new(&[(
            None,
            "<http://example.org/s>",
            "<http://example.org/p>",
            "\"t\\tn\\nr\\r é\"",
        )]);
        let url = query("SELECT ?o WHERE { ?s ?p ?o }");
        let request = Request {
            method: "GET",
            url: &url,
            content_type: None,
            accept: Some("application/sparql-results+xml"),
            authorization: None,
            body: b"",
        };
        assert_eq!(
            answer(&request, &memory, &Settings::default(), &NO_WRITING).status,
            200
        );
        // GreyCat-native architecture: the refusal of the GreyCat engine (`SpWriter::not_xml`) comes back as 406,
        // and says why
        let mut memory = sample();
        memory.engine_answer = Some(Err("sparql_api::query_as : HTTP 400 format: the value \"a\\u0001b\" contains the character U+0001, which XML 1.0 cannot carry. Ask for another format: application/sparql-results+json".into()));
        let url = query("SELECT ?o WHERE { ?s ?p ?o }");
        let request = Request {
            method: "GET",
            url: &url,
            content_type: None,
            accept: Some("application/sparql-results+xml"),
            authorization: None,
            body: b"",
        };
        let settings = Settings {
            engine_in_source: true,
            ..Settings::default()
        };
        let refused = answer(&request, &memory, &settings, &NO_WRITING);
        assert_eq!(refused.status, 406);
        assert!(
            body(&refused).starts_with("format: the value") && body(&refused).contains("U+0001"),
            "{}",
            body(&refused)
        );
        // a client that accepts no format: the usual refusal
        memory.engine_answer = Some(Err(format!(
            "{}no format accepted",
            crate::source::NO_FORMAT
        )));
        assert_eq!(
            body(&answer(&request, &memory, &settings, &NO_WRITING)),
            "unsupported response format"
        );
    }

    /// An IRI, a graph name or a blank node label longer than `BRIDGE_IRI_MAX_BYTES` (4096 bytes by
    /// default) is refused by every write path: 400, the fixed text, nothing written. At the exact bound, the write
    /// goes through.
    #[test]
    fn an_iri_over_the_ceiling_is_refused_through_every_entry_point_and_nothing_is_written() {
        let most = crate::source::iri_max();
        assert_eq!(most, 4096);
        let iri = |size: usize| format!("http://example.org/{}", "a".repeat(size - 19));
        let (long, bound) = (iri(most + 1), iri(most));
        let encoded =
            |text: &str| form_urlencoded::byte_serialize(text.as_bytes()).collect::<String>();
        let leaked = |text: String| -> &'static str { Box::leak(text.into_boxed_str()) };
        let loaded = |_: &str| -> Result<Loaded, String> {
            Ok((
                b"<http://example.org/a> <http://example.org/p> <http://example.org/b> .".to_vec(),
                Some("application/n-triples".into()),
            ))
        };
        let writing = Writing {
            load: &loaded,
            ..NO_WRITING
        };
        let updates = |g: &str| {
            vec![
                format!("INSERT DATA {{ <{g}> <http://example.org/p> 1 }}"),
                format!("INSERT DATA {{ <http://example.org/s> <{g}> 1 }}"),
                format!("INSERT DATA {{ <http://example.org/s> <http://example.org/p> <{g}> }}"),
                format!(
                    "INSERT DATA {{ <http://example.org/s> <http://example.org/p> \"1\"^^<{g}> }}"
                ),
                format!(
                    "INSERT DATA {{ GRAPH <{g}> {{ <http://example.org/s> <http://example.org/p> 1 }} }}"
                ),
                format!(
                    "WITH <{g}> INSERT {{ <http://example.org/s> <http://example.org/p> 1 }} WHERE {{}}"
                ),
                format!(
                    "INSERT {{ ?s <http://example.org/p> 1 }} WHERE {{ BIND(IRI(\"{g}\") AS ?s) }}"
                ),
                format!("CREATE GRAPH <{g}>"),
                format!("COPY <http://example.org/g> TO <{g}>"),
                format!("MOVE <http://example.org/g> TO <{g}>"),
                format!("ADD <http://example.org/g> TO <{g}>"),
                format!("LOAD <http://elsewhere.test/doc.nt> INTO GRAPH <{g}>"),
            ]
        };
        for text in updates(&long) {
            let memory = sample();
            let before = memory.dump();
            let refused = answer(
                &post(
                    "/sparql",
                    "application/sparql-update",
                    leaked(text.clone()).as_bytes(),
                    None,
                ),
                &memory,
                &writable(),
                &writing,
            );
            assert_eq!(refused.status, 400, "{text}: {}", body(&refused));
            assert!(
                body(&refused).contains(IRI_REFUSED) && !body(&refused).contains("aaaa"),
                "{text}: {}",
                body(&refused)
            );
            assert_eq!(memory.dump(), before, "{text}");
            assert_eq!(
                memory.graphs().unwrap(),
                vec!["http://example.org/g"],
                "{text}"
            );
        }
        for text in updates(&bound) {
            let memory = sample();
            let written = answer(
                &post(
                    "/sparql",
                    "application/sparql-update",
                    leaked(text.clone()).as_bytes(),
                    None,
                ),
                &memory,
                &writable(),
                &writing,
            );
            assert_eq!(written.status, 200, "{text}: {}", body(&written));
        }
        // a blank node label, counted after `_:` as it goes to GreyCat: with the operation mark,
        // `to0x` here (the request mark, `o`, the operation rank, `x`)
        let label = |size: usize| {
            format!(
                "INSERT DATA {{ _:{} <http://example.org/p> 1 }}",
                "b".repeat(size)
            )
        };
        let memory = sample();
        assert_eq!(
            answer(
                &post(
                    "/sparql",
                    "application/sparql-update",
                    leaked(label(most - 3)).as_bytes(),
                    None
                ),
                &memory,
                &writable(),
                &writing
            )
            .status,
            400
        );
        let short = answer(
            &post(
                "/sparql",
                "application/sparql-update",
                leaked(label(most - 4)).as_bytes(),
                None,
            ),
            &memory,
            &writable(),
            &writing,
        );
        assert_eq!(short.status, 200, "{}", body(&short));
        // the Graph Store protocol, in both architectures: N-Triples, Turtle, N-Quads, TriG, and the named target graph
        for engine in [false, true] {
            let settings = Settings {
                writable: true,
                engine_in_source: engine,
                ..Settings::default()
            };
            let stores = |g: &str| {
                vec![
                    (
                        "PUT",
                        format!("/store?graph={}", encoded(g)),
                        "text/turtle",
                        "<http://example.org/a> <http://example.org/p> 1 .".to_owned(),
                    ),
                    (
                        "POST",
                        format!("/store?graph={}", encoded(g)),
                        "application/n-triples",
                        "<http://example.org/a> <http://example.org/p> <http://example.org/b> .\n"
                            .to_owned(),
                    ),
                    (
                        "POST",
                        "/store?default".to_owned(),
                        "text/turtle",
                        format!("<{g}> <http://example.org/p> 1 ."),
                    ),
                    (
                        "POST",
                        "/store?default".to_owned(),
                        "application/n-triples",
                        format!("<http://example.org/a> <http://example.org/p> \"1\"^^<{g}> .\n"),
                    ),
                    (
                        "POST",
                        "/store".to_owned(),
                        "application/n-quads",
                        format!("<http://example.org/a> <http://example.org/p> \"1\" <{g}> .\n"),
                    ),
                    (
                        "POST",
                        "/store".to_owned(),
                        "application/trig",
                        format!("<{g}> {{ <http://example.org/a> <http://example.org/p> 1 . }}"),
                    ),
                ]
            };
            for (method, url, kind, document) in stores(&long) {
                let memory = sample();
                let before = memory.dump();
                let request = store_request(
                    method,
                    leaked(url.clone()),
                    Some(leaked(kind.to_owned())),
                    leaked(document).as_bytes(),
                );
                let refused = answer(&request, &memory, &settings, &NO_WRITING);
                assert_eq!(
                    refused.status,
                    400,
                    "{method} {kind} (source engine: {engine}): {}",
                    body(&refused)
                );
                assert!(body(&refused).contains(IRI_REFUSED), "{}", body(&refused));
                assert_eq!(
                    (memory.dump(), memory.graphs().unwrap()),
                    (before, vec!["http://example.org/g".to_owned()]),
                    "{method} {kind}"
                );
            }
            for (method, url, kind, document) in stores(&bound) {
                let memory = sample();
                let request = store_request(
                    method,
                    leaked(url),
                    Some(leaked(kind.to_owned())),
                    leaked(document).as_bytes(),
                );
                let written = answer(&request, &memory, &settings, &NO_WRITING);
                assert!(
                    written.status == 201 || written.status == 204,
                    "{method} {kind}: {} {}",
                    written.status,
                    body(&written)
                );
            }
        }
    }

    /// A language tag over 64 bytes (`source::LANG_MAX`) is refused by every write path: 400, the
    /// fixed text, nothing written. The RFC 5646 grammar allows as many private subtags as wanted: 600
    /// (5,404 bytes) would be stored. At 64 bytes, the write goes through.
    #[test]
    fn a_language_tag_over_64_bytes_is_refused_through_every_entry_point_and_nothing_is_written() {
        // subtags of 8 characters at most: a tag valid for the grammar
        let tag = |size: usize| format!("en-x-{}", "abcdefgh-".repeat(10))[..size].to_owned();
        let (long, bound) = (tag(65), tag(64));
        assert!(
            !long.ends_with('-') && !bound.ends_with('-'),
            "{long} {bound}"
        );
        let leaked = |text: String| -> &'static str { Box::leak(text.into_boxed_str()) };
        let updates = |t: &str| {
            vec![
                format!(
                    "INSERT DATA {{ <http://example.org/s> <http://example.org/p> \"v\"@{t} }}"
                ),
                format!(
                    "INSERT DATA {{ GRAPH <http://example.org/g> {{ <http://example.org/s> <http://example.org/p> \"v\"@{t} }} }}"
                ),
                format!(
                    "INSERT {{ <http://example.org/s> <http://example.org/p> ?v }} WHERE {{ BIND(STRLANG(\"v\", \"{t}\") AS ?v) }}"
                ),
            ]
        };
        for text in updates(&long) {
            let memory = sample();
            let before = memory.dump();
            let refused = answer(
                &post(
                    "/sparql",
                    "application/sparql-update",
                    leaked(text.clone()).as_bytes(),
                    None,
                ),
                &memory,
                &writable(),
                &NO_WRITING,
            );
            assert_eq!(refused.status, 400, "{text}: {}", body(&refused));
            assert!(
                body(&refused).contains(LANGUAGE_TOO_LONG) && !body(&refused).contains("abcdefgh"),
                "{text}: {}",
                body(&refused)
            );
            assert_eq!(memory.dump(), before, "{text}");
        }
        for text in updates(&bound) {
            let memory = sample();
            let written = answer(
                &post(
                    "/sparql",
                    "application/sparql-update",
                    leaked(text.clone()).as_bytes(),
                    None,
                ),
                &memory,
                &writable(),
                &NO_WRITING,
            );
            assert_eq!(written.status, 200, "{text}: {}", body(&written));
        }
        for engine in [false, true] {
            let settings = Settings {
                writable: true,
                engine_in_source: engine,
                ..Settings::default()
            };
            let stores = |t: &str| {
                vec![
                    (
                        "POST",
                        "/store?default".to_owned(),
                        "application/n-triples",
                        format!("<http://example.org/a> <http://example.org/p> \"1\"@{t} .\n"),
                    ),
                    (
                        "POST",
                        "/store?default".to_owned(),
                        "text/turtle",
                        format!("<http://example.org/a> <http://example.org/p> \"1\"@{t} ."),
                    ),
                    (
                        "POST",
                        "/store".to_owned(),
                        "application/n-quads",
                        format!(
                            "<http://example.org/a> <http://example.org/p> \"1\"@{t} <http://example.org/g> .\n"
                        ),
                    ),
                ]
            };
            for (method, url, kind, document) in stores(&long) {
                let memory = sample();
                let before = memory.dump();
                let request = store_request(
                    method,
                    leaked(url.clone()),
                    Some(leaked(kind.to_owned())),
                    leaked(document).as_bytes(),
                );
                let refused = answer(&request, &memory, &settings, &NO_WRITING);
                assert_eq!(
                    refused.status,
                    400,
                    "{method} {kind} (source engine: {engine}): {}",
                    body(&refused)
                );
                assert!(
                    body(&refused).contains(LANGUAGE_TOO_LONG),
                    "{}",
                    body(&refused)
                );
                assert_eq!(memory.dump(), before, "{method} {kind}");
            }
            for (method, url, kind, document) in stores(&bound) {
                let memory = sample();
                let request = store_request(
                    method,
                    leaked(url),
                    Some(leaked(kind.to_owned())),
                    leaked(document).as_bytes(),
                );
                let written = answer(&request, &memory, &settings, &NO_WRITING);
                assert!(
                    written.status == 201 || written.status == 204,
                    "{method} {kind}: {} {}",
                    written.status,
                    body(&written)
                );
            }
        }
        // the GreyCat refusal, whatever its form: 400 and the fixed text, for writes as for reads
        let said =
            "language tag too long: 5404 bytes, the ceiling is 64: refused, nothing was written";
        for message in [
            said.to_owned(),
            format!("execution: {said}"),
            format!("load_api::apply_within : HTTP 400 {said}"),
            format!("sparql_api::update : HTTP 400 {{\"message\":\"execution: {said}\"}}"),
        ] {
            assert_eq!(
                write_held_off(&message),
                Some((400, LANGUAGE_TOO_LONG.to_owned())),
                "{message}"
            );
            assert_eq!(
                refusal(&SourceError(message.clone()), true),
                400,
                "{message}"
            );
            assert_eq!(
                refusal(&SourceError(message.clone()), false),
                400,
                "{message}"
            );
        }
    }

    /// `BNODE("text")` with a text longer than the ceiling: the label made by the bridge engine exceeds the IRI
    /// ceiling, and the write is refused, 400, nothing written. GreyCat refuses the same way in the GreyCat-native
    /// architecture.
    #[test]
    fn a_long_bnode_text_is_refused_by_the_bridge() {
        let text = format!(
            "INSERT {{ ?b <http://example.org/p> 1 }} WHERE {{ BIND(BNODE(\"{}\") AS ?b) }}",
            "b".repeat(5000)
        );
        let memory = sample();
        let before = memory.dump();
        let refused = answer(
            &post(
                "/sparql",
                "application/sparql-update",
                Box::leak(text.into_boxed_str()).as_bytes(),
                None,
            ),
            &memory,
            &writable(),
            &NO_WRITING,
        );
        assert_eq!(refused.status, 400, "{}", body(&refused));
        assert!(body(&refused).contains(IRI_REFUSED), "{}", body(&refused));
        assert_eq!(memory.dump(), before);
    }

    /// A write that would create a graph beyond the GreyCat ceiling on the number of graphs is a 413, and a name that
    /// meets both hashes of another one is a 400, with the fixed text: never a 500 nor the raw GreyCat text.
    #[test]
    fn a_refusal_of_greycat_for_too_many_graphs_or_a_double_collision_has_its_status_and_fixed_text()
     {
        let many = "too many graphs: 5 graphs are stored, the ceiling is 5 (TRIPLESTORE_GRAPHS_MAX): refused, nothing was written. Remove graphs, or raise the ceiling";
        let met = "hash collision: the name of this graph has the two hashes of the names of two stored graphs (1, 2): refused, nothing was written. Give it another name";
        // the graph creation rate of the bridge accounts: 429, to replay in a minute
        let fast = "too many graph creations: the writers without the permission load have used their rate of 5000 graph creations a minute (TRIPLESTORE_GRAPH_CREATIONS_PER_MINUTE): refused, nothing was written. Try again in a minute. A write that creates more graphs than the rate never goes through: split it, or load it with the loaders";
        for (said, status, words) in [
            (many, 413, "TRIPLESTORE_GRAPHS_MAX"),
            (met, 400, "Choose another name"),
            (fast, 429, "TRIPLESTORE_GRAPH_CREATIONS_PER_MINUTE"),
        ] {
            for message in [
                said.to_owned(),
                format!("load_api::apply_within : HTTP 400 {said}"),
                format!("sparql_api::update : HTTP 400 {{\"message\":\"execution: {said}\"}}"),
            ] {
                let (got, text) = write_held_off(&message).unwrap_or_else(|| panic!("{message}"));
                assert_eq!(got, status, "{message}");
                assert!(
                    text.contains(words)
                        && text.contains("Nothing was written")
                        && !text.contains(said),
                    "{text}"
                );
                assert_eq!(
                    refusal(&SourceError(message.clone()), true),
                    status,
                    "{message}"
                );
            }
        }
        assert_eq!(
            write_held_off(
                "sparql_api::update : HTTP 400 parse: unexpected \"too many graphs: \" at 1:20"
            ),
            None
        );
    }

    /// The GreyCat refusal of an IRI that is too long, whatever its form, is a 400 with the fixed text, for writes in
    /// the GreyCat-native architecture as for reads: never a 500 nor the raw GreyCat text.
    #[test]
    fn a_refusal_of_greycat_for_a_long_iri_is_a_400_with_the_fixed_text() {
        let iri = "IRI too long: 60000 bytes, the ceiling is 4096 (TRIPLESTORE_IRI_MAX_BYTES): refused, nothing was written";
        let label = "blank node label too long: 5000 bytes, the ceiling is 4096 (TRIPLESTORE_IRI_MAX_BYTES): refused, nothing was written";
        for said in [iri, label] {
            for message in [
                said.to_owned(),
                format!("execution: {said}"),
                format!("load_api::apply_within : HTTP 400 {said}"),
                format!("sparql_api::update : HTTP 400 {{\"message\":\"execution: {said}\"}}"),
                format!("sparql_api::query_as : HTTP 400 {{\"message\":\"{said}\"}}"),
            ] {
                assert_eq!(
                    write_held_off(&message),
                    Some((400, IRI_REFUSED.to_owned())),
                    "{message}"
                );
                assert_eq!(
                    refusal(&SourceError(message.clone()), true),
                    400,
                    "{message}"
                );
                assert_eq!(
                    refusal(&SourceError(message.clone()), false),
                    400,
                    "{message}"
                );
            }
        }
        // in the middle of another message, these words mean nothing
        assert_eq!(
            write_held_off(
                "sparql_api::update : HTTP 400 parse: unexpected \"IRI too long: \" at 1:20"
            ),
            None
        );
        // in the GreyCat-native architecture, the update refused by GreyCat
        let settings = Settings {
            writable: true,
            engine_in_source: true,
            ..Settings::default()
        };
        let mut memory = sample();
        memory.engine_answer = Some(Err(format!(
            "sparql_api::update : HTTP 400 {{\"message\":\"execution: {iri}\"}}"
        )));
        let update = post(
            "/sparql",
            "application/sparql-update",
            b"INSERT DATA { <http://example.org/a> <http://example.org/p> 1 }",
            None,
        );
        let refused = answer(&update, &memory, &settings, &NO_WRITING);
        assert_eq!(refused.status, 400, "{}", body(&refused));
        assert!(body(&refused).contains(IRI_REFUSED), "{}", body(&refused));
        // and the read refused by GreyCat: 400
        let read = answer(
            &csv("ASK { <http://example.org/a> ?p ?o }"),
            &memory,
            &settings,
            &NO_WRITING,
        );
        assert_eq!(read.status, 400, "{}", body(&read));
    }

    /// A batch carrying an IRI that is too long is not sent: the send function is never called.
    #[test]
    fn a_batch_with_a_long_iri_is_never_sent() {
        let long = format!(
            "http://example.org/{}",
            "a".repeat(crate::source::iri_max())
        );
        let mut sent = false;
        let refused = crate::isolate::sending(&[Change::Create(long)], || {
            sent = true;
            Ok(())
        })
        .unwrap_err();
        assert!(!sent);
        assert!(
            refused.0.starts_with(crate::source::IRI_TOO_LONG),
            "{}",
            refused.0
        );
        assert_eq!(
            write_held_off(&refused.0),
            Some((400, IRI_REFUSED.to_owned()))
        );
    }
}
