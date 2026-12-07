//! Writing through requests: SPARQL 1.1 Update.
//!
//! A request's operations are evaluated one after another on top of an `Overlay`, which shows each of them the
//! effect of the previous ones. The source is written only at the end, in a single call: the request applies
//! entirely, or not at all.

use crate::dataset::Bridge;
use crate::overlay::Overlay;
use crate::source::{Change, Row, Source, SourceError};
use oxrdf::{GraphName, Quad};
use oxrdfio::{RdfFormat, RdfParser};
use spareval::{DeleteInsertQuad, QueryEvaluator};
use spargebra::algebra::GraphTarget;
use spargebra::{GraphUpdateOperation, Update};

/// Why an update does not go through.
#[derive(Debug, Clone)]
pub enum UpdateError {
    /// The request asks for something impossible in the current state of the data: a missing graph, a graph that
    /// already exists.
    Refused(String),
    /// The evaluation or the source failed.
    Failed(String),
}

impl From<SourceError> for UpdateError {
    fn from(e: SourceError) -> Self {
        Self::Failed(e.0)
    }
}

/// What a `LOAD` brings back: the document's content, and its type if known.
pub type Loaded = (Vec<u8>, Option<String>);

fn graph_of(name: &GraphName) -> Result<Option<String>, UpdateError> {
    match name {
        GraphName::DefaultGraph => Ok(None),
        GraphName::NamedNode(g) => Ok(Some(g.as_str().to_owned())),
        GraphName::BlankNode(_) => Err(UpdateError::Refused("a graph is named by an IRI".into())),
    }
}

/// The graph of a triple written in the request itself: it is never named by a blank node.
fn written_graph(name: &spargebra::term::GraphName) -> Option<String> {
    match name {
        spargebra::term::GraphName::DefaultGraph => None,
        spargebra::term::GraphName::NamedNode(g) => Some(g.as_str().to_owned()),
    }
}

/// A blank node label written in a request is valid for that request only: `mark` makes it unique.
fn term(text: String, mark: &str) -> String {
    match text.strip_prefix("_:") {
        Some(label) if !mark.is_empty() => format!("_:{mark}{label}"),
        _ => text,
    }
}

fn row(graph: Option<String>, s: String, p: String, o: String, mark: &str) -> Row {
    Row {
        graph,
        subject: term(s, mark),
        predicate: p,
        object: term(o, mark),
    }
}

fn row_of(quad: &Quad, mark: &str) -> Result<Row, UpdateError> {
    Ok(row(
        graph_of(&quad.graph_name)?,
        quad.subject.to_string(),
        quad.predicate.to_string(),
        quad.object.to_string(),
        mark,
    ))
}

/// The graphs targeted by a `CLEAR` or a `DROP`. `None` in the list stands for the default graph.
fn targets(
    target: &GraphTarget,
    overlay: &Overlay<'_>,
    silent: bool,
) -> Result<Vec<Option<String>>, UpdateError> {
    let names = overlay.graphs()?;
    Ok(match target {
        GraphTarget::DefaultGraph => vec![None],
        GraphTarget::NamedGraphs => names.into_iter().map(Some).collect(),
        GraphTarget::AllGraphs => std::iter::once(None)
            .chain(names.into_iter().map(Some))
            .collect(),
        GraphTarget::NamedNode(g) => {
            if names.iter().any(|n| n == g.as_str()) {
                vec![Some(g.as_str().to_owned())]
            } else if silent {
                Vec::new()
            } else {
                return Err(UpdateError::Refused(format!(
                    "graph <{}> does not exist",
                    g.as_str()
                )));
            }
        }
    })
}

/// The source graph of an operation written the way spargebra rewrites `COPY` and `ADD` (`copy_graph`, standard
/// 3.2.3 and 3.2.5): `INSERT { GRAPH <target> { ?s ?p ?o } } WHERE { GRAPH <source> { ?s ?p ?o } }`, without
/// `USING`. `Some(None)` for the default graph, `None` for any other operation.
fn copied_graph(operation: &GraphUpdateOperation) -> Option<Option<String>> {
    use spargebra::algebra::GraphPattern;
    use spargebra::term::{NamedNodePattern, QuadPattern, TermPattern, TriplePattern, Variable};
    let GraphUpdateOperation::DeleteInsert {
        insert, pattern, ..
    } = operation
    else {
        return None;
    };
    let into = insert.first()?.graph_name.clone();
    let [s, p, o] = ["s", "p", "o"].map(Variable::new_unchecked);
    let bgp = GraphPattern::Bgp {
        patterns: vec![TriplePattern {
            subject: TermPattern::Variable(s.clone()),
            predicate: NamedNodePattern::Variable(p.clone()),
            object: TermPattern::Variable(o.clone()),
        }],
    };
    let from = match pattern.as_ref() {
        GraphPattern::Graph {
            name: NamedNodePattern::NamedNode(g),
            ..
        } => Some(g.clone()),
        _ => None,
    };
    let expected = GraphUpdateOperation::DeleteInsert {
        delete: Vec::new(),
        insert: vec![QuadPattern {
            subject: TermPattern::Variable(s),
            predicate: NamedNodePattern::Variable(p),
            object: TermPattern::Variable(o),
            graph_name: into,
        }],
        using: None,
        pattern: Box::new(match &from {
            Some(g) => GraphPattern::Graph {
                name: g.clone().into(),
                inner: Box::new(bgp),
            },
            None => bgp,
        }),
    };
    (*operation == expected).then(|| from.map(|g| g.as_str().to_owned()))
}

/// The position just after a string that starts at `at` (single or double quote, once or three times).
fn string_end(b: &[u8], at: usize) -> Option<usize> {
    let quote = b[at];
    let long = b.len() >= at + 3 && b[at + 1] == quote && b[at + 2] == quote;
    let mut i = if long { at + 3 } else { at + 1 };
    while i < b.len() {
        if b[i] == b'\\' {
            i += 2;
        } else if long && b.len() >= i + 3 && b[i..i + 3] == [quote; 3] {
            return Some(i + 3);
        } else if !long && b[i] == quote {
            return Some(i + 1);
        } else if !long && (b[i] == b'\n' || b[i] == b'\r') {
            return None;
        } else {
            i += 1;
        }
    }
    None
}

/// The position of the `>` that closes an IRI opened at `at`, if the text that follows is one (`IRIREF`).
fn iri_end(b: &[u8], at: usize) -> Option<usize> {
    for (i, &c) in b.iter().enumerate().skip(at + 1) {
        match c {
            b'>' => return Some(i),
            0..=0x20 | b'<' | b'"' | b'{' | b'}' | b'|' | b'^' | b'`' => return None,
            _ => {}
        }
    }
    None
}

/// The first two words of each operation of an update, in capitals, with the prologue (`PREFIX`, `BASE`) skipped.
/// The second word is empty when an IRI follows the first. `None` for a text this scan cannot follow: the check that
/// relies on it then does not run, and nothing is refused wrongly.
/// The scan looks at the top level only: inside braces, it skips strings, comments and IRIs to find the closing
/// brace.
fn leading_words(text: &str) -> Option<Vec<(String, String)>> {
    let b = text.as_bytes();
    let (mut i, mut depth, mut expecting, mut skip, mut second) =
        (0usize, 0usize, true, 0usize, false);
    let mut out: Vec<(String, String)> = Vec::new();
    while i < b.len() {
        let c = b[i];
        if c == b'#' {
            while i < b.len() && b[i] != b'\n' && b[i] != b'\r' {
                i += 1;
            }
            continue;
        }
        if c == b'"' || c == b'\'' {
            i = string_end(b, i)?;
            second = false;
            continue;
        }
        if c == b'<' {
            match iri_end(b, i) {
                Some(end) => {
                    i = end + 1;
                    second = false;
                }
                // a comparison, inside braces only
                None if depth > 0 => i += 1,
                None => return None,
            }
            continue;
        }
        if depth == 0
            && (c.is_ascii_alphanumeric() || matches!(c, b'_' | b':' | b'-' | b'.') || c >= 0x80)
        {
            let start = i;
            while i < b.len()
                && (b[i].is_ascii_alphanumeric()
                    || matches!(b[i], b'_' | b':' | b'-' | b'.')
                    || b[i] >= 0x80)
            {
                i += 1;
            }
            let word = text[start..i].to_ascii_uppercase();
            if skip > 0 {
                skip -= 1;
            } else if expecting {
                match word.as_str() {
                    // the prefix name follows, then its IRI (skipped like any IRI)
                    "PREFIX" => skip = 1,
                    "BASE" => {}
                    _ => {
                        out.push((word, String::new()));
                        (expecting, second) = (false, true);
                    }
                }
            } else if second {
                out.last_mut()?.1 = word;
                second = false;
            }
            continue;
        }
        match c {
            b'{' => depth += 1,
            b'}' => depth = depth.checked_sub(1)?,
            b';' if depth == 0 => (expecting, second) = (true, false),
            _ => {}
        }
        i += 1;
    }
    Some(out)
}

/// The operations of an update that copy a graph for a `COPY` or an `ADD` without `SILENT`: their index in
/// `update.operations`, and the source graph (`None`: the default graph).
///
/// spargebra rewrites `COPY` and `ADD` as `INSERT … WHERE` and drops `SILENT`: without this list, a missing source
/// graph would return 200 on the embedded Oxigraph architecture and 400 on the GreyCat-native architecture. The
/// standard allows failure ("the service MAY return failure if the input graph does not exist", except with
/// `SILENT`): both architectures refuse, as for `MOVE`. The text tells which operations are `COPY` and `ADD`; an
/// `INSERT … WHERE` written as such is never refused. A text that `leading_words` cannot follow, or that does not
/// match the parsed operations: nothing.
pub fn copied_sources(text: &str, update: &Update) -> Vec<(usize, Option<String>)> {
    let Some(words) = leading_words(text) else {
        return Vec::new();
    };
    let ops = &update.operations;
    let mut found = Vec::new();
    let mut k = 0usize;
    for (first, second) in &words {
        let silent = second == "SILENT";
        // the number of spargebra operations for each written operation; 0 when source and target are the same graph
        let (copy_at, count) = match first.as_str() {
            "COPY" => (1, 2),
            "ADD" => (0, 1),
            "MOVE" => (1, 3),
            _ => (usize::MAX, 1),
        };
        if copy_at == usize::MAX {
            k += 1;
            continue;
        }
        match ops.get(k + copy_at).and_then(copied_graph) {
            Some(from) if k + count <= ops.len() => {
                if !silent && first != "MOVE" {
                    found.push((k + copy_at, from));
                }
                k += count;
            }
            // The same graph as source and target: spargebra writes nothing, and nothing then tells which parsed
            // operation comes from which written operation. Nothing is checked. (Every other written operation gives
            // exactly one: when each copy is found and the counts add up, the match is certain.)
            _ => return Vec::new(),
        }
    }
    if k == ops.len() { found } else { Vec::new() }
}

/// Parses an RDF document received through `/store`, and returns its triples for the target graph. A document this
/// compute process has already parsed (`protocol::read_ahead`) is not parsed again (see `parse`).
pub fn parse_document(
    content: &[u8],
    kind: Option<&str>,
    address: &str,
    graph: &Option<String>,
    mark: &str,
) -> Result<Vec<Row>, UpdateError> {
    crate::parse::take_document(
        crate::parse::Document::of(content, kind, address, Some(graph)),
        || read_document(content, kind, address, graph),
    )
    .map(|rows| marked(rows, mark))
}

/// The same parse, made by `protocol::read_ahead`: the document is parsed and kept, nothing is returned.
pub fn read_document_ahead(
    content: &[u8],
    kind: Option<&str>,
    address: &str,
    graph: &Option<String>,
) {
    crate::parse::read_document(
        crate::parse::Document::of(content, kind, address, Some(graph)),
        || read_document(content, kind, address, graph),
    );
}

/// The parse itself, by Oxigraph's parser, without blank node marks.
fn read_document(
    content: &[u8],
    kind: Option<&str>,
    address: &str,
    graph: &Option<String>,
) -> Result<Vec<Row>, UpdateError> {
    let by_type =
        kind.and_then(|k| RdfFormat::from_media_type(k.split(';').next().unwrap_or("").trim()));
    let by_name = address
        .rsplit('.')
        .next()
        .and_then(RdfFormat::from_extension);
    let Some(format) = by_type.or(by_name) else {
        return Err(UpdateError::Failed(format!(
            "unknown document format: {address}"
        )));
    };
    let parser = RdfParser::from_format(format)
        .with_base_iri(address)
        .map_err(|e| UpdateError::Failed(format!("invalid IRI: {e}")))?;
    let mut rows = Vec::new();
    for quad in parser.for_slice(content) {
        let quad = quad.map_err(|e| UpdateError::Failed(format!("unreadable document: {e}")))?;
        let made = row(
            graph.clone(),
            quad.subject.to_string(),
            quad.predicate.to_string(),
            quad.object.to_string(),
            "",
        );
        rows.push(made);
    }
    Ok(rows)
}

/// Triples parsed without a mark, given this request's blank node mark: as if they had been parsed with it (`term`
/// changes nothing without a mark).
fn marked(mut rows: Vec<Row>, mark: &str) -> Vec<Row> {
    if !mark.is_empty() {
        for row in &mut rows {
            row.subject = term(std::mem::take(&mut row.subject), mark);
            row.object = term(std::mem::take(&mut row.object), mark);
        }
    }
    rows
}

/// A part of a multipart upload: its content type if stated, otherwise the one its file name extension gives, and
/// its content.
/// The content is a slice of the body, in place: its parse is kept like the body's (see `parse::Document`).
#[derive(Debug, PartialEq, Eq)]
pub struct Part<'a> {
    pub kind: Option<String>,
    pub content: &'a [u8],
}

/// The first position of `needle` in `haystack` from `from`, in linear time (`memchr`'s Two-Way), whatever the shape
/// of `needle`. A sliding-window search would compare the whole boundary at each position of the body: for a
/// 60,000-byte boundary over a 41 MB body, 60,000 bytes at each of 41 million positions.
fn find(haystack: &[u8], needle: &[u8], from: usize) -> Option<usize> {
    memchr::memmem::find(haystack.get(from..)?, needle).map(|at| at + from)
}

/// The maximum length of an upload boundary: 70 characters (RFC 2046, 5.1.1).
pub const BOUNDARY_MAX: usize = 70;

/// Splits a `multipart/form-data` body into its parts (RFC 7578). `content_type` is the request's header: it gives
/// the boundary. Each part is an RDF document to add to the target graph.
/// The split is made once per request, under the stopwatch, before the write lock, then reused as is (see
/// `parse::cut_once`).
pub fn multipart<'a>(body: &'a [u8], content_type: &str) -> Result<Vec<Part<'a>>, UpdateError> {
    let cut = crate::parse::cut_once(body, content_type, || cut(body, content_type))?;
    Ok(cut
        .into_iter()
        .map(|(kind, from, to)| Part {
            kind,
            content: &body[from..to],
        })
        .collect())
}

/// The boundary of a multipart upload, read from its content type. More than `BOUNDARY_MAX` characters: refused.
pub fn boundary(content_type: &str) -> Result<&str, UpdateError> {
    let refused =
        |message: String| UpdateError::Failed(format!("unreadable multipart upload: {message}"));
    let boundary = content_type
        .split(';')
        .filter_map(|piece| piece.trim().strip_prefix("boundary="))
        .map(|value| value.trim_matches('"'))
        .next()
        .filter(|value| !value.is_empty())
        .ok_or_else(|| refused("no boundary in the content type".into()))?;
    if boundary.len() > BOUNDARY_MAX {
        return Err(refused(format!(
            "boundary of {} bytes, {BOUNDARY_MAX} at most (RFC 2046)",
            boundary.len()
        )));
    }
    Ok(boundary)
}

/// The split itself: the type and the place (start, end) of each part's content in the body. Each search starts where
/// the previous one stopped: the time is linear in the size of the body.
fn cut(body: &[u8], content_type: &str) -> crate::parse::Cut {
    let refused =
        |message: &str| UpdateError::Failed(format!("unreadable multipart upload: {message}"));
    let boundary = boundary(content_type)?;
    let delimiter = format!("--{boundary}").into_bytes();
    // between two parts, the boundary starts a line: the same characters in the middle of a document's line are
    // not a boundary
    let line_delimiter = format!("\n--{boundary}").into_bytes();
    let mut parts = Vec::new();
    let mut at = find(body, &delimiter, 0)
        .ok_or_else(|| refused("boundary missing from the body"))?
        + delimiter.len();
    loop {
        // after a boundary: "--" for the end, otherwise a part
        if body.get(at..at + 2) == Some(b"--") {
            return Ok(parts);
        }
        let next =
            find(body, &line_delimiter, at).ok_or_else(|| refused("closing boundary missing"))?;
        let part = &body[at..next + 1];
        let part = part
            .strip_prefix(b"\r\n")
            .or_else(|| part.strip_prefix(b"\n"))
            .unwrap_or(part);
        let (headers, content) = match (find(part, b"\r\n\r\n", 0), find(part, b"\n\n", 0)) {
            (Some(end), _) => (&part[..end], &part[end + 4..]),
            (None, Some(end)) => (&part[..end], &part[end + 2..]),
            (None, None) => return Err(refused("a part has no headers")),
        };
        let content = content
            .strip_suffix(b"\r\n")
            .or_else(|| content.strip_suffix(b"\n"))
            .unwrap_or(content);
        // the content's place in the body: it is a slice of it
        let from = content.as_ptr() as usize - body.as_ptr() as usize;
        let headers = String::from_utf8_lossy(headers);
        let header = |name: &str| {
            headers.lines().find_map(|line| {
                let (key, value) = line.split_once(':')?;
                key.trim()
                    .eq_ignore_ascii_case(name)
                    .then(|| value.trim().to_owned())
            })
        };
        // without a stated type, the file name extension gives it
        let by_name = header("Content-Disposition").and_then(|disposition| {
            let name = disposition
                .split(';')
                .filter_map(|piece| piece.trim().strip_prefix("filename="))
                .next()?
                .trim_matches('"')
                .to_owned();
            RdfFormat::from_extension(name.rsplit('.').next()?)
                .map(|format| format.media_type().to_owned())
        });
        parts.push((
            header("Content-Type").or(by_name),
            from,
            from + content.len(),
        ));
        at = next + line_delimiter.len();
    }
}

/// Parses a whole dataset, in N-Quads or TriG: each triple goes into the graph the document names. A document this
/// compute process has already parsed is not parsed again (see `parse`).
pub fn parse_dataset(
    content: &[u8],
    kind: Option<&str>,
    address: &str,
    mark: &str,
) -> Result<Vec<Row>, UpdateError> {
    crate::parse::take_document(
        crate::parse::Document::of(content, kind, address, None),
        || read_dataset(content, kind, address),
    )
    .map(|rows| marked(rows, mark))
}

/// The same parse, made by `protocol::read_ahead`: the document is parsed and kept, nothing is returned.
pub fn read_dataset_ahead(content: &[u8], kind: Option<&str>, address: &str) {
    crate::parse::read_document(
        crate::parse::Document::of(content, kind, address, None),
        || read_dataset(content, kind, address),
    );
}

/// The graphs a dataset names (`None`: the default graph), for a token's rights. The parsed document is kept for
/// its write.
pub fn dataset_graphs(
    content: &[u8],
    kind: Option<&str>,
    address: &str,
) -> Result<std::collections::BTreeSet<Option<String>>, UpdateError> {
    crate::parse::graphs_of(
        crate::parse::Document::of(content, kind, address, None),
        || read_dataset(content, kind, address),
    )
}

fn read_dataset(
    content: &[u8],
    kind: Option<&str>,
    address: &str,
) -> Result<Vec<Row>, UpdateError> {
    let format = kind
        .and_then(|k| RdfFormat::from_media_type(k.split(';').next().unwrap_or("").trim()))
        .filter(|format| format.supports_datasets());
    let Some(format) = format else {
        return Err(UpdateError::Failed(
            "a dataset is written in N-Quads or TriG".into(),
        ));
    };
    let parser = RdfParser::from_format(format)
        .with_base_iri(address)
        .map_err(|e| UpdateError::Failed(format!("invalid IRI: {e}")))?;
    let mut rows = Vec::new();
    for quad in parser.for_slice(content) {
        let quad = quad.map_err(|e| UpdateError::Failed(format!("unreadable document: {e}")))?;
        let made = row_of(&quad, "")?;
        rows.push(made);
    }
    Ok(rows)
}

/// The triples of the `LOAD` document at `address`, without graph or mark: fetched by `load` and parsed only once per
/// request (see `parse::loaded`). `protocol::read_ahead` fetches and parses it before the write lock.
/// A failure says it comes from the document (`LOAD_FAILED`): it is a third party's response, returned as 502, which
/// does not count against the client. An address the bridge never fetches is refused before (`load_address_refused`).
pub fn loaded(
    address: &str,
    load: &dyn Fn(&str) -> Result<Loaded, String>,
) -> Result<Vec<Row>, UpdateError> {
    crate::parse::loaded(
        address,
        || load(address),
        |content, kind| read_document(content, kind, address, &None),
    )
    .map_err(|e| match e {
        // a parse error may repeat the address (the base of relative IRIs): only its logged form stays
        UpdateError::Failed(why) | UpdateError::Refused(why) => UpdateError::Failed(format!(
            "{LOAD_FAILED}: {}",
            why.replace(address, &crate::logged_address(address))
        )),
    })
}

/// Why the bridge refuses to fetch the `LOAD` address `address`, whatever the document: an address that is not
/// `http` or `https`, or one that carries a user name or a password (it would be sent to the server, and the log
/// would have to hide it). It is the client's mistake: refused with 400 before any request, not a third party's
/// failure. `None`: the address may be fetched. The message never repeats the address.
pub fn load_address_refused(address: &str) -> Option<String> {
    if !address.starts_with("http://") && !address.starts_with("https://") {
        return Some("LOAD only reads http and https addresses".into());
    }
    // an address the HTTP client cannot read could not be fetched, and cannot be shown to be free of an account
    let Ok(uri) = address.parse::<ureq::http::Uri>() else {
        return Some("LOAD: the address is not a valid http or https address".into());
    };
    uri.authority()
        .is_some_and(|authority| authority.as_str().contains('@'))
        .then(|| {
            "LOAD: an address must not carry a user name or a password: remove them from the address"
                .into()
        })
}

/// The start of the message for a `LOAD` whose document could not be fetched or parsed.
pub const LOAD_FAILED: &str = "the LOAD document could not be loaded";

/// Evaluates an update request and returns the changes to apply to the source.
/// `load` fetches the document of a `LOAD`. `mark` sets this request's blank nodes apart.
/// (Without the `COPY` and `ADD` check: the bridge calls `changes_checked`.)
#[cfg(test)]
pub fn changes(
    update: &Update,
    source: &dyn Source,
    load: &dyn Fn(&str) -> Result<Loaded, String>,
    mark: &str,
    cancel: Option<&spareval::CancellationToken>,
) -> Result<Vec<Change>, UpdateError> {
    changes_checked(update, source, load, mark, cancel, &[])
}

/// The same evaluation. `copied`: the operations that copy for a `COPY` or an `ADD` without `SILENT`, and their source
/// graph (`copied_sources`); a missing source fails the update, with the message of a `DROP` of a missing graph. A
/// graph the token cannot read is missing for that token: the message does not say whether it exists.
pub fn changes_checked(
    update: &Update,
    source: &dyn Source,
    load: &dyn Fn(&str) -> Result<Loaded, String>,
    mark: &str,
    cancel: Option<&spareval::CancellationToken>,
    copied: &[(usize, Option<String>)],
) -> Result<Vec<Change>, UpdateError> {
    let overlay = Overlay::new(source);
    let mut evaluator = QueryEvaluator::new();
    if let Some(cancel) = cancel {
        // the maximum duration also applies to computing an update
        evaluator = evaluator.with_cancellation_token(cancel.clone());
    }
    for (number, operation) in update.operations.iter().enumerate() {
        // each operation has its own blank nodes
        let mark = format!("{mark}o{number}x");
        match operation {
            GraphUpdateOperation::InsertData { data } => {
                // the source is asked whether the triples exist in batches, not one by one
                overlay.add_all(
                    data.iter()
                        .map(|quad| {
                            row(
                                written_graph(&quad.graph_name),
                                quad.subject.to_string(),
                                quad.predicate.to_string(),
                                quad.object.to_string(),
                                &mark,
                            )
                        })
                        .collect(),
                )?;
            }
            GraphUpdateOperation::DeleteData { data } => {
                for quad in data {
                    overlay.remove(row(
                        written_graph(&quad.graph_name),
                        quad.subject.to_string(),
                        quad.predicate.to_string(),
                        quad.object.to_string(),
                        "",
                    ))?;
                }
            }
            GraphUpdateOperation::DeleteInsert {
                delete,
                insert,
                using,
                pattern,
            } => {
                if let Some((_, Some(from))) = copied.iter().find(|(at, _)| *at == number)
                    && !overlay.graphs()?.iter().any(|n| n == from)
                {
                    return Err(UpdateError::Refused(format!(
                        "graph <{from}> does not exist"
                    )));
                }
                // everything is computed on the state before the operation, then applied
                let found = evaluator
                    .prepare_delete_insert(
                        delete.clone(),
                        insert.clone(),
                        update.base_iri.clone(),
                        using.clone(),
                        pattern,
                    )
                    .execute(Bridge { source: &overlay })
                    .map_err(|e| UpdateError::Failed(e.to_string()))?
                    .collect::<Result<Vec<_>, _>>()
                    .map_err(|e| UpdateError::Failed(e.to_string()))?;
                for quad in &found {
                    if let DeleteInsertQuad::Delete(quad) = quad {
                        overlay.remove(row_of(quad, "")?)?;
                    }
                }
                // a blank node found in the data keeps its label: it is the same node.
                // Those of the template are created by the engine, with a fresh label for each solution.
                let inserted = found.iter().filter_map(|quad| {
                    if let DeleteInsertQuad::Insert(quad) = quad {
                        Some(row_of(quad, ""))
                    } else {
                        None
                    }
                });
                overlay.add_all(inserted.collect::<Result<Vec<Row>, UpdateError>>()?)?;
            }
            GraphUpdateOperation::Load {
                silent,
                source: address,
                destination,
            } => {
                let graph = written_graph(destination);
                // the right to write to this graph is checked before fetching the document: a holder without that
                // right makes the bridge fetch nothing
                source
                    .may_write(graph.as_deref())
                    .map_err(|e| UpdateError::Refused(e.0))?;
                // an address the bridge never fetches is the client's mistake (400), not a third party's failure
                let loaded = match load_address_refused(address.as_str()) {
                    Some(refused) => Err(UpdateError::Refused(refused)),
                    None => loaded(address.as_str(), load),
                };
                let loaded = loaded
                    .map(|rows| {
                        rows.into_iter()
                            .map(|row| Row {
                                graph: graph.clone(),
                                ..row
                            })
                            .collect()
                    })
                    .map(|rows| marked(rows, &mark));
                match loaded {
                    Ok(rows) => overlay.add_all(rows)?,
                    // LOAD SILENT: the standard requires a successful update when the document does not load. The
                    // client is not told: the bridge's log records it, with the address in its logged form only
                    // (no account, query or fragment: a signature may sit there)
                    Err(e) if *silent => crate::ops::warn(&format!(
                        "LOAD SILENT {}: document not loaded, nothing written for it, the update continues as the standard requires: {}",
                        crate::logged_address(address.as_str()),
                        match &e {
                            UpdateError::Refused(why) | UpdateError::Failed(why) => why,
                        }
                    )),
                    Err(e) => return Err(e),
                }
            }
            GraphUpdateOperation::Clear { silent, graph } => {
                for target in targets(graph, &overlay, *silent)? {
                    overlay.clear(target)?;
                }
            }
            GraphUpdateOperation::Drop { silent, graph } => {
                for target in targets(graph, &overlay, *silent)? {
                    match target {
                        Some(name) => overlay.drop_graph(name)?,
                        None => overlay.clear(None)?,
                    }
                }
            }
            GraphUpdateOperation::Create { silent, graph } => {
                if overlay.graphs()?.iter().any(|n| n == graph.as_str()) {
                    if !silent {
                        return Err(UpdateError::Refused(format!(
                            "graph <{}> already exists",
                            graph.as_str()
                        )));
                    }
                } else {
                    overlay.create(graph.as_str().to_owned())?;
                }
            }
        }
    }
    Ok(overlay.changes()?)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::source::Memory;
    use spargebra::SparqlParser;

    fn sample() -> Memory {
        Memory::new(&[
            (
                None,
                "<http://example.org/nantes>",
                "<http://example.org/pop>",
                "\"1\"^^<http://www.w3.org/2001/XMLSchema#integer>",
            ),
            (
                None,
                "<http://example.org/paris>",
                "<http://example.org/pop>",
                "\"2\"^^<http://www.w3.org/2001/XMLSchema#integer>",
            ),
            (
                Some("http://example.org/g"),
                "<http://example.org/lyon>",
                "<http://example.org/pop>",
                "\"3\"^^<http://www.w3.org/2001/XMLSchema#integer>",
            ),
        ])
    }

    fn no_load(_: &str) -> Result<Loaded, String> {
        Err("no network in the tests".into())
    }

    fn run(memory: &Memory, text: &str) -> Result<(), UpdateError> {
        let update = SparqlParser::new().parse_update(text).unwrap();
        let changes = changes(&update, memory, &no_load, "u1", None)?;
        memory.apply(&changes)?;
        Ok(())
    }

    #[test]
    fn insert_data_and_delete_data() {
        let memory = sample();
        run(&memory, "INSERT DATA { <http://example.org/brest> <http://example.org/pop> 4 . GRAPH <http://example.org/h> { <http://example.org/s> <http://example.org/p> \"x\"@fr } }").unwrap();
        run(
            &memory,
            "DELETE DATA { <http://example.org/paris> <http://example.org/pop> 2 }",
        )
        .unwrap();
        assert_eq!(
            memory.dump(),
            vec![
                "- <http://example.org/brest> <http://example.org/pop> \"4\"^^<http://www.w3.org/2001/XMLSchema#integer>",
                "- <http://example.org/nantes> <http://example.org/pop> \"1\"^^<http://www.w3.org/2001/XMLSchema#integer>",
                "http://example.org/g <http://example.org/lyon> <http://example.org/pop> \"3\"^^<http://www.w3.org/2001/XMLSchema#integer>",
                "http://example.org/h <http://example.org/s> <http://example.org/p> \"x\"@fr",
            ]
        );
        assert_eq!(
            memory.graphs().unwrap(),
            vec!["http://example.org/g", "http://example.org/h"]
        );
    }

    #[test]
    fn delete_insert_where_computes_then_applies() {
        let memory = sample();
        run(&memory, "DELETE { ?s <http://example.org/pop> ?n } INSERT { ?s <http://example.org/pop> ?m } WHERE { ?s <http://example.org/pop> ?n BIND(?n + 10 AS ?m) }").unwrap();
        let dump = memory.dump();
        assert_eq!(dump.len(), 3);
        assert!(
            dump[0].contains("\"11\"") && dump[1].contains("\"12\"") && dump[2].contains("\"3\"")
        );
    }

    #[test]
    fn an_operation_sees_what_the_previous_ones_did() {
        let memory = sample();
        run(&memory, "INSERT DATA { <http://example.org/a> <http://example.org/p> <http://example.org/b> } ; INSERT { ?o <http://example.org/q> ?s } WHERE { ?s <http://example.org/p> ?o } ; DELETE WHERE { ?s <http://example.org/p> ?o }").unwrap();
        let dump = memory.dump();
        assert!(dump.contains(
            &"- <http://example.org/b> <http://example.org/q> <http://example.org/a>".to_owned()
        ));
        assert!(!dump.iter().any(|l| l.contains("<http://example.org/p>")));
    }

    #[test]
    fn clear_drop_and_create_follow_the_graphs_that_exist() {
        let memory = sample();
        run(&memory, "CLEAR DEFAULT").unwrap();
        assert_eq!(memory.dump().len(), 1);
        run(&memory, "CREATE GRAPH <http://example.org/new>").unwrap();
        assert_eq!(
            memory.graphs().unwrap(),
            vec!["http://example.org/g", "http://example.org/new"]
        );
        assert!(matches!(
            run(&memory, "CREATE GRAPH <http://example.org/new>"),
            Err(UpdateError::Refused(_))
        ));
        run(&memory, "CREATE SILENT GRAPH <http://example.org/new>").unwrap();
        assert!(matches!(
            run(&memory, "DROP GRAPH <http://example.org/absent>"),
            Err(UpdateError::Refused(_))
        ));
        run(&memory, "DROP SILENT GRAPH <http://example.org/absent>").unwrap();
        run(&memory, "DROP GRAPH <http://example.org/g>").unwrap();
        assert_eq!(memory.graphs().unwrap(), vec!["http://example.org/new"]);
        assert_eq!(memory.dump().len(), 0);
    }

    #[test]
    fn copy_move_and_add_between_graphs() {
        let memory = sample();
        run(&memory, "ADD <http://example.org/g> TO DEFAULT").unwrap();
        assert_eq!(memory.dump().len(), 4);
        run(&memory, "MOVE DEFAULT TO <http://example.org/h>").unwrap();
        let dump = memory.dump();
        assert_eq!(
            dump.iter()
                .filter(|l| l.starts_with("http://example.org/h"))
                .count(),
            3
        );
        assert!(!dump.iter().any(|l| l.starts_with('-')));
        run(
            &memory,
            "COPY <http://example.org/g> TO <http://example.org/h>",
        )
        .unwrap();
        assert_eq!(
            memory
                .dump()
                .iter()
                .filter(|l| l.starts_with("http://example.org/h"))
                .count(),
            1
        );
    }

    #[test]
    fn a_request_that_fails_changes_nothing() {
        let memory = sample();
        let failed = run(
            &memory,
            "INSERT DATA { <http://example.org/x> <http://example.org/p> 1 } ; DROP GRAPH <http://example.org/absent>",
        );
        assert!(matches!(failed, Err(UpdateError::Refused(_))));
        assert_eq!(memory.dump().len(), 3);
    }

    #[test]
    fn blank_nodes_of_a_request_are_its_own() {
        let memory = sample();
        run(&memory, "INSERT DATA { _:b <http://example.org/p> _:b }").unwrap();
        assert!(
            memory
                .dump()
                .contains(&"- _:u1o0xb <http://example.org/p> _:u1o0xb".to_owned())
        );
    }

    #[test]
    fn a_blank_node_copied_from_the_data_stays_the_same_node() {
        let memory = Memory::new(&[
            (
                Some("http://example.org/g1"),
                "_:x",
                "<http://example.org/p>",
                "<http://example.org/o>",
            ),
            (
                Some("http://example.org/g2"),
                "_:x",
                "<http://example.org/p>",
                "<http://example.org/o>",
            ),
        ]);
        run(&memory, "INSERT { GRAPH <http://example.org/g2> { ?s ?p ?o } } WHERE { GRAPH <http://example.org/g1> { ?s ?p ?o } }").unwrap();
        assert_eq!(memory.dump().len(), 2);
        // a blank node written in the template is fresh for each solution
        run(&memory, "INSERT { GRAPH <http://example.org/g3> { _:n <http://example.org/from> ?s } } WHERE { GRAPH <http://example.org/g1> { ?s ?p ?o } }").unwrap();
        let created: Vec<String> = memory
            .dump()
            .into_iter()
            .filter(|l| l.starts_with("http://example.org/g3"))
            .collect();
        assert_eq!(created.len(), 1);
        assert!(!created[0].contains("_:x <http://example.org/from>"));
    }

    #[test]
    fn a_multipart_body_is_cut_into_its_documents() {
        let body = b"--XyZ\r\nContent-Disposition: form-data; name=\"a\"; filename=\"a.ttl\"\r\nContent-Type: text/turtle; charset=utf-8\r\n\r\n<http://example.org/a> <http://example.org/p> 1 .\r\n\r\n--XyZ\r\nContent-Disposition: form-data; name=\"b\"; filename=\"b.nt\"\r\n\r\n<http://example.org/b> <http://example.org/p> \"--XyZ in the text\" .\r\n--XyZ--\r\n";
        let parts = multipart(body, "multipart/form-data; boundary=XyZ").unwrap();
        assert_eq!(parts.len(), 2);
        assert_eq!(
            parts[0],
            Part {
                kind: Some("text/turtle; charset=utf-8".into()),
                content: b"<http://example.org/a> <http://example.org/p> 1 .\r\n"
            }
        );
        // without a stated type, the file name extension gives it
        assert_eq!(parts[1].kind.as_deref(), Some("application/n-triples"));
        // a quoted boundary, bare line feeds, no part at all
        assert_eq!(
            multipart(
                b"--b\nContent-Type: text/turtle\n\n<e:a> <e:p> 1 .\n--b--",
                "multipart/form-data; boundary=\"b\""
            )
            .unwrap()
            .len(),
            1
        );
        assert_eq!(
            multipart(b"--b--", "multipart/form-data; boundary=b")
                .unwrap()
                .len(),
            0
        );
        // what cannot be read is refused with the reason
        assert!(multipart(b"x", "multipart/form-data").is_err());
        assert!(multipart(b"nothing", "multipart/form-data; boundary=b").is_err());
        assert!(
            multipart(
                b"--b\r\nContent-Type: text/turtle\r\n\r\nno end",
                "multipart/form-data; boundary=b"
            )
            .is_err()
        );
    }

    /// The boundary is bounded to 70 characters (RFC 2046), and the search is linear: a sliding-window search would
    /// compare the whole boundary at each position of the body, twice, for a 60,001-byte boundary over a 41 MB body.
    #[test]
    fn a_boundary_is_70_characters_at_most_and_is_found_in_linear_time() {
        let longest = "b".repeat(BOUNDARY_MAX);
        let body = format!(
            "--{longest}\r\nContent-Type: text/turtle\r\n\r\n<e:a> <e:p> 1 .\r\n--{longest}--\r\n"
        );
        assert_eq!(
            multipart(
                body.as_bytes(),
                &format!("multipart/form-data; boundary={longest}")
            )
            .unwrap()
            .len(),
            1
        );
        let too_long = format!("{longest}b");
        let refused =
            boundary(&format!("multipart/form-data; boundary=\"{too_long}\"")).unwrap_err();
        assert!(
            matches!(&refused, UpdateError::Failed(why) if why.contains("boundary of 71 bytes, 70 at most")),
            "{refused:?}"
        );
        assert!(
            multipart(
                body.as_bytes(),
                &format!("multipart/form-data; boundary={too_long}")
            )
            .is_err()
        );
        // the worst case for a sliding-window search: a body made of the start of the boundary, without the boundary.
        // 8 MB, a 70-character boundary: 0.6 billion window comparisons for a sliding window; one pass here
        let trap = format!("{}x", "-".repeat(BOUNDARY_MAX - 1));
        let body = vec![b'-'; 8 << 20];
        let started = std::time::Instant::now();
        assert!(multipart(&body, &format!("multipart/form-data; boundary={trap}")).is_err());
        // an 8 MB body of empty parts, a 70-character boundary: split in one pass
        let part = format!("--{trap}\r\nContent-Type: text/turtle\r\n\r\n\r\n");
        let many = format!("{}--{trap}--", part.repeat((8 << 20) / part.len()));
        let parts = multipart(
            many.as_bytes(),
            &format!("multipart/form-data; boundary={trap}"),
        )
        .unwrap();
        assert_eq!(parts.len(), (8 << 20) / part.len());
        // (the debug build, loaded by the other tests, runs ten times slower)
        assert!(
            started.elapsed()
                < std::time::Duration::from_secs(if cfg!(debug_assertions) { 10 } else { 1 }),
            "{:?}",
            started.elapsed()
        );
    }

    #[test]
    fn load_reads_a_document_into_a_graph() {
        let memory = sample();
        let update = SparqlParser::new().parse_update("LOAD <http://example.org/doc.ttl> INTO GRAPH <http://example.org/l> ; LOAD SILENT <http://example.org/absent.ttl>").unwrap();
        let load = |address: &str| -> Result<Loaded, String> {
            if address == "http://example.org/doc.ttl" {
                Ok((
                    b"<s> <http://example.org/p> _:x .".to_vec(),
                    Some("text/turtle; charset=utf-8".into()),
                ))
            } else {
                Err("not found".into())
            }
        };
        memory
            .apply(&changes(&update, &memory, &load, "u2", None).unwrap())
            .unwrap();
        assert!(
            memory.dump().contains(
                &"http://example.org/l <http://example.org/s> <http://example.org/p> _:u2o0xx"
                    .to_owned()
            )
        );
        let strict = SparqlParser::new()
            .parse_update("LOAD <http://example.org/absent.ttl>")
            .unwrap();
        assert!(matches!(
            changes(&strict, &memory, &load, "u3", None),
            Err(UpdateError::Failed(_))
        ));
    }

    /// The text of an `INSERT DATA` of `n` triples with the same subject in graph `g`, objects `from` to `from + n - 1`.
    fn insert_data(g: &str, from: usize, n: usize) -> String {
        format!(
            "INSERT DATA {{ GRAPH <{g}> {{ <http://example.org/s> <http://example.org/p> {} }} }}",
            (from..from + n)
                .map(|i| i.to_string())
                .collect::<Vec<_>>()
                .join(", ")
        )
    }

    /// An update's changes computed on top of a counted source: its changes, and its calls.
    fn counted_changes(
        memory: &Memory,
        text: &str,
        limits: crate::source::Limits,
    ) -> (Result<Vec<Change>, UpdateError>, u64) {
        let counted = crate::source::Counted::new(memory, false, limits);
        let update = SparqlParser::new().parse_update(text).unwrap();
        let computed = changes(&update, &counted, &no_load, "u1", None);
        (computed, counted.totals().0)
    }

    /// An `INSERT DATA` of 10,000 triples asks the source whether they exist in one call, instead of 10,000. The meaning
    /// does not change: the same write a second time adds nothing, and a batch where half is already there sends only
    /// the other half, the only one the quota counts (`isolate::written_bytes`).
    #[test]
    fn an_insert_data_of_10_000_triples_asks_their_existence_in_one_call() {
        let memory = Memory::default();
        let (computed, calls) = counted_changes(
            &memory,
            &insert_data("http://example.org/g", 0, 10_000),
            Default::default(),
        );
        let computed = computed.unwrap();
        assert_eq!(calls, 1);
        let written = crate::isolate::written_bytes(&computed);
        memory.apply(&computed).unwrap();
        assert_eq!(memory.dump().len(), 10_000);
        // everything is already there: no change, no byte counted, still one call
        let (again, calls) = counted_changes(
            &memory,
            &insert_data("http://example.org/g", 0, 10_000),
            Default::default(),
        );
        assert_eq!((again.unwrap(), calls), (Vec::new(), 1));
        // half already there: only the 5,000 new ones are sent, and the quota counts only them
        let (half, calls) = counted_changes(
            &memory,
            &insert_data("http://example.org/g", 5_000, 10_000),
            Default::default(),
        );
        let half = half.unwrap();
        assert_eq!(calls, 1);
        match &half[..] {
            [Change::Add(Some(g), rows)] => {
                assert_eq!((g.as_str(), rows.len()), ("http://example.org/g", 5_000));
                assert!(rows.iter().all(|row| {
                    row.object
                        .parse::<usize>()
                        .map_or_else(|_| row.object.starts_with("\"1"), |n| n >= 10_000)
                }));
            }
            other => panic!("{other:?}"),
        }
        let new_bytes: u64 = (10_000..15_000)
            .map(|i| {
                ("<http://example.org/s>".len()
                    + "<http://example.org/p>".len()
                    + format!("\"{i}\"^^<http://www.w3.org/2001/XMLSchema#integer>").len())
                    as u64
            })
            .sum();
        assert_eq!(crate::isolate::written_bytes(&half), new_bytes);
        assert_eq!(
            written,
            (0..10_000)
                .map(|i| ("<http://example.org/s>".len()
                    + "<http://example.org/p>".len()
                    + format!("\"{i}\"^^<http://www.w3.org/2001/XMLSchema#integer>").len())
                    as u64)
                .sum::<u64>()
        );
        memory.apply(&half).unwrap();
        assert_eq!(memory.dump().len(), 15_000);
    }

    /// Adding then removing a stored triple in the same update removes it; removing then adding it leaves it.
    /// An operation sees the effect of the previous one: asking about existence in batches does not change that.
    #[test]
    fn a_stored_triple_added_then_removed_is_removed_and_removed_then_added_stays() {
        let memory = sample();
        run(&memory, "INSERT DATA { <http://example.org/nantes> <http://example.org/pop> 1 . <http://example.org/x> <http://example.org/p> 1 } ; DELETE DATA { <http://example.org/nantes> <http://example.org/pop> 1 }").unwrap();
        assert!(
            !memory
                .dump()
                .iter()
                .any(|line| line.contains("<http://example.org/nantes>"))
        );
        assert!(
            memory
                .dump()
                .iter()
                .any(|line| line.contains("<http://example.org/x>"))
        );
        run(&memory, "DELETE DATA { <http://example.org/paris> <http://example.org/pop> 2 } ; INSERT DATA { <http://example.org/paris> <http://example.org/pop> 2 }").unwrap();
        assert!(
            memory
                .dump()
                .iter()
                .any(|line| line.contains("<http://example.org/paris>"))
        );
        // a count made after an INSERT DATA of triples already stored counts them only once
        run(&memory, "INSERT DATA { <http://example.org/paris> <http://example.org/pop> 2 . GRAPH <http://example.org/g> { <http://example.org/lyon> <http://example.org/pop> 3 } } ; INSERT { <http://example.org/count> <http://example.org/n> ?n } WHERE { SELECT (COUNT(*) AS ?n) { GRAPH ?g { ?s ?p ?o } } }").unwrap();
        assert!(
            memory.dump().iter().any(
                |line| line.contains("<http://example.org/count> <http://example.org/n> \"1\"")
            ),
            "{:?}",
            memory.dump()
        );
    }

    /// An update beyond a ceiling of the source is refused whole: 25,000 new triples need three batches, a ceiling of
    /// two calls refuses them, and nothing is written. The ceiling on triples read counts the stored triples, as an
    /// exact lookup of each would have read them.
    #[test]
    fn an_update_over_a_bound_of_the_source_is_refused_whole() {
        let memory = sample();
        let two_calls = crate::source::Limits {
            deadline: None,
            calls_max: 2,
            rows_max: 0,
        };
        let (refused, calls) = counted_changes(
            &memory,
            &insert_data("http://example.org/g", 0, 25_000),
            two_calls,
        );
        assert!(
            matches!(&refused, Err(UpdateError::Failed(why)) if why.starts_with(crate::source::TOO_MUCH)),
            "{refused:?}"
        );
        assert_eq!(calls, 2);
        let three_calls = crate::source::Limits {
            deadline: None,
            calls_max: 3,
            rows_max: 0,
        };
        assert_eq!(
            counted_changes(
                &memory,
                &insert_data("http://example.org/g", 0, 25_000),
                three_calls
            )
            .0
            .unwrap()
            .len(),
            1
        );
        // three stored triples, a ceiling of two triples read: refused
        let text = "INSERT DATA { <http://example.org/nantes> <http://example.org/pop> 1 . <http://example.org/paris> <http://example.org/pop> 2 . GRAPH <http://example.org/g> { <http://example.org/lyon> <http://example.org/pop> 3 } . <http://example.org/new> <http://example.org/p> 1 }";
        let two_rows = crate::source::Limits {
            deadline: None,
            calls_max: 0,
            rows_max: 2,
        };
        assert!(
            matches!(counted_changes(&memory, text, two_rows).0, Err(UpdateError::Failed(why)) if why.starts_with(crate::source::TOO_MUCH))
        );
        let three_rows = crate::source::Limits {
            deadline: None,
            calls_max: 0,
            rows_max: 3,
        };
        assert_eq!(
            counted_changes(&memory, text, three_rows).0.unwrap(),
            vec![Change::Add(
                None,
                vec![row(
                    None,
                    "<http://example.org/new>".into(),
                    "<http://example.org/p>".into(),
                    "\"1\"^^<http://www.w3.org/2001/XMLSchema#integer>".into(),
                    ""
                )]
            )]
        );
        assert_eq!(memory.dump().len(), 3);
    }

    /// A copy (`INSERT … WHERE`, `ADD`) and a `LOAD` also ask about their triples' existence in batches: one call for
    /// 10,000 copied triples, plus reading the source (one page of 10,000 triples, `dataset::PAGE`).
    #[test]
    fn a_copy_and_a_load_ask_the_existence_of_their_triples_in_batches() {
        let memory = Memory::default();
        memory
            .apply(
                &counted_changes(
                    &memory,
                    &insert_data("http://example.org/a", 0, 10_000),
                    Default::default(),
                )
                .0
                .unwrap(),
            )
            .unwrap();
        let (copy, calls) = counted_changes(
            &memory,
            "ADD <http://example.org/a> TO <http://example.org/b>",
            Default::default(),
        );
        match &copy.unwrap()[..] {
            [Change::Add(Some(g), rows)] => {
                assert_eq!((g.as_str(), rows.len()), ("http://example.org/b", 10_000))
            }
            other => panic!("{other:?}"),
        }
        // one page read, the end of the read, one existence batch; never one call per triple
        assert!(calls <= 4, "{calls} calls");
        let document: String = (0..10_000)
            .map(|i| format!("<http://example.org/d> <http://example.org/p> \"{i}\" .\n"))
            .collect();
        let load = |_: &str| -> Result<Loaded, String> {
            Ok((
                document.clone().into_bytes(),
                Some("application/n-triples".into()),
            ))
        };
        let counted = crate::source::Counted::new(&memory, false, Default::default());
        let update = SparqlParser::new()
            .parse_update("LOAD <http://example.org/doc.nt> INTO GRAPH <http://example.org/l>")
            .unwrap();
        let loaded = changes(&update, &counted, &load, "u5", None).unwrap();
        assert_eq!(counted.totals().0, 1);
        assert!(
            matches!(&loaded[..], [Change::Add(Some(g), rows)] if g == "http://example.org/l" && rows.len() == 10_000)
        );
    }

    fn run_checked(memory: &Memory, text: &str) -> Result<(), UpdateError> {
        let update = SparqlParser::new().parse_update(text).unwrap();
        let copied = copied_sources(text, &update);
        let changes = changes_checked(&update, memory, &no_load, "u1", None, &copied)?;
        memory.apply(&changes)?;
        Ok(())
    }

    /// `COPY` and `ADD` from a missing graph fail without `SILENT`, like `MOVE` and like the GreyCat-native
    /// architecture; an `INSERT … WHERE` of the same shape, written as such, never fails.
    #[test]
    fn copy_and_add_from_an_absent_graph_fail_unless_silent() {
        for text in [
            "COPY <http://example.org/absent> TO <http://example.org/h>",
            "ADD <http://example.org/absent> TO DEFAULT",
            "copy graph <http://example.org/absent> to graph <http://example.org/g>",
            "MOVE <http://example.org/absent> TO <http://example.org/h>",
            "PREFIX e: <http://example.org/> INSERT DATA { e:a e:p \"x ; COPY\" } ; ADD e:absent TO e:g",
            "# ADD SILENT <http://example.org/absent> TO DEFAULT\nADD <http://example.org/absent> TO <http://example.org/g>",
            "INSERT { GRAPH <http://example.org/g> { ?s ?p ?o } } WHERE { GRAPH <http://example.org/g> { ?s ?p ?o FILTER(?o < 10 && STR(?s) != '}#') } } ; COPY <http://example.org/absent> TO <http://example.org/h>",
        ] {
            let memory = sample();
            let failed = run_checked(&memory, text);
            assert!(
                matches!(&failed, Err(UpdateError::Refused(m)) if m == "graph <http://example.org/absent> does not exist"),
                "{text}: {failed:?}"
            );
            // nothing is written: neither the copy nor what comes before it
            assert_eq!(memory.dump().len(), 3, "{text}");
        }
        for text in [
            "COPY SILENT <http://example.org/absent> TO <http://example.org/h>",
            "ADD SILENT <http://example.org/absent> TO DEFAULT",
            "MOVE SILENT <http://example.org/absent> TO <http://example.org/h>",
            "COPY <http://example.org/g> TO <http://example.org/h>",
            "ADD DEFAULT TO <http://example.org/h>",
            "CREATE GRAPH <http://example.org/new> ; COPY <http://example.org/new> TO <http://example.org/h>",
            // the same shape written as an INSERT: the standard does not refuse it
            "INSERT { GRAPH <http://example.org/h> { ?s ?p ?o } } WHERE { GRAPH <http://example.org/absent> { ?s ?p ?o } }",
            "DROP SILENT GRAPH <http://example.org/h> ; INSERT { GRAPH <http://example.org/h> { ?s ?p ?o } } WHERE { GRAPH <http://example.org/absent> { ?s ?p ?o } }",
            // the same graph as source and target: nothing is done
            "COPY <http://example.org/absent> TO <http://example.org/absent>",
        ] {
            assert!(run_checked(&sample(), text).is_ok(), "{text}");
        }
    }

    #[test]
    fn the_operations_are_found_at_the_top_level_only() {
        let words = |text: &str| {
            leading_words(text).map(|w| {
                w.into_iter()
                    .map(|(a, b)| format!("{a} {b}"))
                    .collect::<Vec<_>>()
            })
        };
        assert_eq!(
            words(
                "PREFIX : <http://example.org/> BASE <http://b/> copy silent :a to :b ; add <x> to default"
            )
            .unwrap(),
            vec!["COPY SILENT", "ADD "]
        );
        assert_eq!(
            words("INSERT DATA { <a> <b> \"\"\"; COPY }\"\"\" } ; DROP ALL").unwrap(),
            vec!["INSERT DATA", "DROP ALL"]
        );
        assert_eq!(
            words(
                "DELETE { ?s <http://example.org/a#b> ?o } WHERE { ?s ?p ?o FILTER(?o <= 3) } ; CLEAR DEFAULT"
            )
            .unwrap(),
            vec!["DELETE ", "CLEAR DEFAULT"]
        );
        // a text the scan cannot follow: nothing is checked
        assert!(words("INSERT DATA { \"").is_none() && words("}").is_none());
        let update = SparqlParser::new()
            .parse_update("COPY <http://example.org/a> TO <http://example.org/a> ; COPY <http://example.org/b> TO <http://example.org/c>")
            .unwrap();
        assert!(
            copied_sources(
                "COPY <http://example.org/a> TO <http://example.org/a> ; COPY <http://example.org/b> TO <http://example.org/c>",
                &update
            )
            .is_empty()
        );
        let update = SparqlParser::new()
            .parse_update("COPY <http://example.org/b> TO <http://example.org/c>")
            .unwrap();
        assert_eq!(
            copied_sources(
                "COPY <http://example.org/b> TO <http://example.org/c>",
                &update
            ),
            vec![(1, Some("http://example.org/b".to_owned()))]
        );
    }
}
