//! Timed parsing of the texts a client sends: a single parser, the real one, with a stopwatch.
//!
//! Oxigraph's parsers take exponential or quadratic time on some inputs: spargebra doubles its time at each nested
//! `!(`, `REGEX(`, `SUBSTR(`, `REPLACE(` or `GROUP_CONCAT(`, and reads `<<` in quadratic time; oxrdfxml is quadratic
//! on nested elements, oxjsonld on contexts. The bridge does not reread the text its own way to count nesting: such
//! a guard can be bypassed, and it sees neither documents nor `<<`. The bridge does not guess.
//!
//! - Every parse of a query, an update or a document (received through `/store` or fetched by `LOAD`), and the
//!   splitting of a multipart upload, goes through `timed`. In a compute process, the watchdog thread stops
//!   the process beyond the parse timeout: the response is 400 (`TOO_COSTLY`), or 502 for a `LOAD` document, which
//!   a third party served. The timeout runs on the wall clock, with the request's parses added end to end: the
//!   client receives its refusal within that timeout, whatever the load on the machine. An honest parse takes
//!   milliseconds: the margin stays wide on a loaded machine.
//! - The timeout is `BRIDGE_REQUEST_READ_TIMEOUT_MILLISECONDS` for the whole request, whatever it parses: nothing extends it.
//!   A timeout that grew with what the request parses could be bought cheaply, however it is counted: whitespace
//!   (100 MiB of whitespace buys five seconds of parsing a quadratic form), a repeated Turtle prefix (7 KiB of text
//!   produce 57 MiB of triples), both together, or a 185 KiB compressed document that expands to 100 MiB. The price:
//!   an honest document whose parse time does not follow its size is refused. A document is parsed whole into a
//!   request's memory (`BRIDGE_REQUEST_MEMORY_MAX_MIB`, 256 MiB by default), which stops the request at about 100 MiB
//!   of document, and the formats parse in a time that follows their size, with one exception. JSON-LD 1.1 with a
//!   type-scoped or property-scoped context (`"Person": {"@id": …, "@context": {…}}`, the form used by
//!   ActivityStreams and verifiable credentials) parses in a time that follows the terms of the active context
//!   times the number of objects: oxjsonld copies the context at each object that applies the scoped context. A
//!   context of 2,700 terms (the size of schema.org's) over 8,000 objects, 711 KB, exceeds the default 2 s on the
//!   16-core Linux x86_64 machine of the verification, in either build (`tests/nesting.rs`). The refusal and
//!   `docs/settings.md` state the limit: convert the document to
//!   N-Triples, or raise `BRIDGE_REQUEST_READ_TIMEOUT_MILLISECONDS`. Whoever raises a request's memory also raises this timeout.
//! - The compute process parses everything the request will parse (`protocol::read_ahead`) before telling the
//!   bridge it has finished parsing (`isolate::read_done`): before the write lock, and before any call to GreyCat.
//! - What has been parsed is kept until the process ends, and the process handles a single request: the
//!   computation reuses what was parsed, without parsing the text again.
//!
//! Outside a compute process (unit tests), nothing is kept or timed: each call parses.
//!
//! The stack: parsing runs on the process's computation thread, whose stack (`WORKER_STACK`, 256 MiB) holds the
//! deepest nesting that the largest admitted SPARQL text can write (`config::TEXT_MAX_KIB_HELD`). Oxigraph's document
//! parsers do not recurse down the stack (oxjsonld stops by itself at 65,536 levels): no nesting limit is needed.

use crate::protocol::Response;
use crate::source::Row;
use crate::update::UpdateError;
use std::sync::Mutex;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::time::Instant;

/// The refusal of a request whose parsing exceeds its timeout.
pub const TOO_COSTLY: &str = "the request is too costly to parse";

/// The parse timeout, in milliseconds. Zero: outside a compute process, nothing is kept or timed.
static BASE_MS: AtomicU64 = AtomicU64::new(0);
/// The current parse is that of a `LOAD` document, served by a third party: its refusal is not the client's fault.
static THIRD_PARTY: AtomicBool = AtomicBool::new(false);
/// The time taken by finished parses, in milliseconds.
static SPENT_MS: AtomicU64 = AtomicU64::new(0);
/// The current parse: when it began.
static RUNNING: Mutex<Option<Instant>> = Mutex::new(None);
/// The process has told the bridge it has parsed everything: one more parse is a parse that `read_ahead` did not
/// foresee, possibly made under the write lock. It stays timed, and the log records it.
static DONE: AtomicBool = AtomicBool::new(false);

/// This process is a compute process: its parses are kept, and timed under this base timeout.
pub fn timed_here(base_ms: u64) {
    BASE_MS.store(base_ms.max(1), Ordering::Relaxed);
}

fn here() -> bool {
    BASE_MS.load(Ordering::Relaxed) > 0
}

/// Everything the request will parse has been parsed.
pub fn all_read() {
    DONE.store(true, Ordering::Relaxed);
}

/// True if the request's read-ahead is finished.
pub fn done() -> bool {
    DONE.load(Ordering::Relaxed)
}

/// Parses `size` bytes through `read`, under the request's stopwatch. A parse inside a parse counts once.
/// The size grants no extra time.
pub fn timed<T>(size: usize, read: impl FnOnce() -> T) -> T {
    if !here() || crate::ops::locked(&RUNNING, "current parse").is_some() {
        return read();
    }
    if DONE.load(Ordering::Relaxed) {
        crate::ops::warn(&format!(
            "parse of {size} bytes after the request's read-ahead: read_ahead did not foresee it (please report)"
        ));
    }
    *crate::ops::locked(&RUNNING, "current parse") = Some(Instant::now());
    let read = read();
    if let Some(began) = crate::ops::locked(&RUNNING, "current parse").take() {
        SPENT_MS.fetch_add(
            u64::try_from(began.elapsed().as_millis()).unwrap_or(u64::MAX),
            Ordering::Relaxed,
        );
    }
    read
}

/// The request's parse timeout, in milliseconds, if it is exceeded. Read by the watchdog thread.
pub fn over() -> Option<u64> {
    let allowed = BASE_MS.load(Ordering::Relaxed);
    let running = crate::ops::locked(&RUNNING, "current parse").map_or(0, |began| {
        u64::try_from(began.elapsed().as_millis()).unwrap_or(u64::MAX)
    });
    (here() && SPENT_MS.load(Ordering::Relaxed).saturating_add(running) > allowed)
        .then_some(allowed)
}

/// True if the current parse is that of a `LOAD` document: a document served by a third party.
pub fn third_party() -> bool {
    THIRD_PARTY.load(Ordering::Relaxed)
}

/// The refusal message, with the timeout that applied.
pub fn too_costly(allowed_ms: u64) -> String {
    format!(
        "{TOO_COSTLY}: parsing it (SPARQL text or document) took more than {allowed_ms} ms ({}). \
         Some forms parse in a time that doubles at each nesting level (nested `!` negations, REGEX, SUBSTR, REPLACE, GROUP_CONCAT) or grows as the square of the size (nested RDF/XML elements, repeated JSON-LD contexts, nested `<<`). {JSON_LD_SCOPED} Write the query differently, or convert the document to N-Triples.",
        delay_rule()
    )
}

/// The refusal message for a `LOAD` document too costly to parse. The client does not always choose this document:
/// it is a third party's response (502), which does not count against the client.
pub fn too_costly_document(allowed_ms: u64) -> String {
    format!(
        "{TOO_COSTLY_DOCUMENT}: parsing it took more than {allowed_ms} ms ({}). Some document forms parse in a time that grows as the square of the size (nested RDF/XML elements, repeated JSON-LD contexts). {JSON_LD_SCOPED} Convert the document to N-Triples, or load it in several parts.",
        delay_rule()
    )
}

/// The honest form that the timeout also refuses, and the setting that lets it through.
const JSON_LD_SCOPED: &str = "JSON-LD 1.1 with a type-scoped or property-scoped context parses in a time that follows the context's terms times the number of objects: a large context over many objects can take longer than the read timeout. The operator can raise BRIDGE_REQUEST_READ_TIMEOUT_MILLISECONDS.";

/// The refusal of a `LOAD` document whose parsing exceeds the timeout.
pub const TOO_COSTLY_DOCUMENT: &str = "the document fetched by LOAD is too costly to parse";

fn delay_rule() -> String {
    "BRIDGE_REQUEST_READ_TIMEOUT_MILLISECONDS, for the whole request".to_owned()
}

/// A parsed query or update.
// A compute process handles a single request and keeps only the few texts it parses: boxing the query would add an
// allocation per parse to save a few hundred bytes.
#[allow(clippy::large_enum_variant)]
enum Parsed {
    Query(spargebra::Query),
    Update(spargebra::Update),
}

/// The SPARQL texts parsed by this process, and what parsing them gave.
static TEXTS: Mutex<Vec<(String, Result<Parsed, Response>)>> = Mutex::new(Vec::new());

/// The text `written`, parsed once by `read` under the stopwatch, then reused as is.
fn text(
    written: &str,
    read: impl FnOnce() -> Result<Parsed, Response>,
) -> Result<Parsed, Response> {
    let again = |kept: &Result<Parsed, Response>| match kept {
        Ok(Parsed::Query(query)) => Ok(Parsed::Query(query.clone())),
        Ok(Parsed::Update(update)) => Ok(Parsed::Update(update.clone())),
        Err(refused) => Err(refused.clone()),
    };
    if !here() {
        return read();
    }
    if let Some((_, kept)) = crate::ops::locked(&TEXTS, "parsed texts")
        .iter()
        .find(|(text, _)| text == written)
    {
        return again(kept);
    }
    let read = timed(written.len(), read);
    let given = again(&read);
    crate::ops::locked(&TEXTS, "parsed texts").push((written.to_owned(), read));
    given
}

/// A query: parsed once, then reused.
pub fn query(
    written: &str,
    read: impl FnOnce() -> Result<spargebra::Query, Response>,
) -> Result<spargebra::Query, Response> {
    match text(&format!("q{written}"), || read().map(Parsed::Query))? {
        Parsed::Query(query) => Ok(query),
        Parsed::Update(_) => Err(crate::protocol::text(
            500,
            "internal bridge error: a parsed query was kept as an update",
        )),
    }
}

/// An update: parsed once, then reused.
pub fn update(
    written: &str,
    read: impl FnOnce() -> Result<spargebra::Update, Response>,
) -> Result<spargebra::Update, Response> {
    match text(&format!("u{written}"), || read().map(Parsed::Update))? {
        Parsed::Update(update) => Ok(update),
        Parsed::Query(_) => Err(crate::protocol::text(
            500,
            "internal bridge error: a parsed update was kept as a query",
        )),
    }
}

/// What identifies a parsed document: where its bytes are, its size, its type, its base IRI, and the graph its
/// triples go to (`None` in the list: a dataset, each triple in the graph it names). The bytes of a received
/// document are the request body, or a part of it: they stay in place until the process ends, and the process
/// handles only this request. Their address therefore identifies them unambiguously.
#[derive(Clone, PartialEq, Eq, Hash)]
pub struct Document {
    at: usize,
    size: usize,
    kind: Option<String>,
    address: String,
    graph: Option<Option<String>>,
}

impl Document {
    pub fn of(
        content: &[u8],
        kind: Option<&str>,
        address: &str,
        graph: Option<&Option<String>>,
    ) -> Self {
        Self {
            at: content.as_ptr() as usize,
            size: content.len(),
            kind: kind.map(str::to_owned),
            address: address.to_owned(),
            graph: graph.cloned(),
        }
    }
}

/// The received documents this process has parsed, and their triples, without blank node marks. An entry taken by
/// the write stays in the table, empty: the document is not parsed again.
/// A table, not a list: a 48 MiB upload can hold millions of empty parts, and looking each one up in a list would
/// take quadratic time, outside the stopwatch.
type Read = Option<Result<Vec<Row>, UpdateError>>;
static DOCUMENTS: Mutex<Option<std::collections::HashMap<Document, Read>>> = Mutex::new(None);

fn documents() -> std::sync::MutexGuard<'static, Option<std::collections::HashMap<Document, Read>>>
{
    crate::ops::locked(&DOCUMENTS, "parsed documents")
}

/// Parses the document `named` through `read` if it has not been parsed yet, under the stopwatch, and keeps it.
pub fn read_document(named: Document, read: impl FnOnce() -> Result<Vec<Row>, UpdateError>) {
    if !here()
        || documents()
            .as_ref()
            .is_some_and(|kept| kept.contains_key(&named))
    {
        return;
    }
    let read = timed(named.size, read);
    documents()
        .get_or_insert_with(Default::default)
        .insert(named, Some(read));
}

/// The graphs that the document `named` names, parsed if it has not been yet. `None` in the list: the default graph.
pub fn graphs_of(
    named: Document,
    read: impl FnOnce() -> Result<Vec<Row>, UpdateError>,
) -> Result<std::collections::BTreeSet<Option<String>>, UpdateError> {
    let graphs = |rows: &[Row]| rows.iter().map(|row| row.graph.clone()).collect();
    if !here() {
        return read().map(|rows| graphs(&rows));
    }
    read_document(named.clone(), read);
    match documents()
        .as_ref()
        .and_then(|kept| kept.get(&named))
        .and_then(Option::as_ref)
    {
        Some(Ok(rows)) => Ok(graphs(rows)),
        Some(Err(e)) => Err(e.clone()),
        // (already taken by the write: never before the token's rights are checked, since they need the graphs)
        None => Err(UpdateError::Failed(
            "internal bridge error: document already written".into(),
        )),
    }
}

/// The triples of the document `named`, without marks: those already parsed, taken, or parsed now.
pub fn take_document(
    named: Document,
    read: impl FnOnce() -> Result<Vec<Row>, UpdateError>,
) -> Result<Vec<Row>, UpdateError> {
    if here() {
        let taken = documents()
            .as_mut()
            .and_then(|kept| kept.get_mut(&named))
            .and_then(Option::take);
        if let Some(read) = taken {
            return read;
        }
    }
    timed(named.size, read)
}

/// The documents fetched by `LOAD`, by address, and their triples, without graph or marks. Kept for the whole
/// request: an update replayed after a conflicting write (`protocol::replayed`) does not fetch the document again.
static LOADED: Mutex<Vec<LoadedDocument>> = Mutex::new(Vec::new());

/// A document fetched by `LOAD`: its address, and its triples or the error of its fetch or parse.
type LoadedDocument = (String, Result<Vec<Row>, UpdateError>);

/// The triples of the `LOAD` document at `address`: already parsed, or fetched by `fetch` then parsed by `read`.
/// Only the parse is timed. The fetch runs under the request's deadline, with its own duration and rate bounds
/// (`main::fetch`), among the writes waiting for a document, which the bridge bounds (`isolate::network`).
pub fn loaded(
    address: &str,
    fetch: impl FnOnce() -> Result<crate::update::Loaded, String>,
    read: impl FnOnce(&[u8], Option<&str>) -> Result<Vec<Row>, UpdateError>,
) -> Result<Vec<Row>, UpdateError> {
    let fresh = || {
        crate::isolate::network(fetch)
            .map_err(UpdateError::Failed)
            .and_then(|(content, kind)| {
                THIRD_PARTY.store(true, Ordering::Relaxed);
                let read = timed(content.len(), || read(&content, kind.as_deref()));
                THIRD_PARTY.store(false, Ordering::Relaxed);
                read
            })
    };
    if !here() {
        return fresh();
    }
    if let Some((_, kept)) = crate::ops::locked(&LOADED, "loaded documents")
        .iter()
        .find(|(kept, _)| kept == address)
    {
        return kept.clone();
    }
    let read = fresh();
    crate::ops::locked(&LOADED, "loaded documents").push((address.to_owned(), read.clone()));
    read
}

/// The multipart uploads this process has split: the body's place, its size, the content type, and the parts found
/// (type, start and end of each content in the body).
pub type Cut = Result<Vec<(Option<String>, usize, usize)>, UpdateError>;
static CUTS: Mutex<Vec<(usize, usize, String, Cut)>> = Mutex::new(Vec::new());

/// The split of the body `body`, made once by `cut` under the stopwatch, then reused as is. It is not redone under
/// the write lock.
pub fn cut_once(body: &[u8], content_type: &str, cut: impl FnOnce() -> Cut) -> Cut {
    if !here() {
        return cut();
    }
    let (at, size) = (body.as_ptr() as usize, body.len());
    if let Some((_, _, _, kept)) = crate::ops::locked(&CUTS, "split uploads")
        .iter()
        .find(|(a, s, kind, _)| *a == at && *s == size && kind == content_type)
    {
        return kept.clone();
    }
    let made = timed(size, cut);
    crate::ops::locked(&CUTS, "split uploads").push((
        at,
        size,
        content_type.to_owned(),
        made.clone(),
    ));
    made
}
