//! What the bridge expects from a triple store: answering a simple lookup, page by page.
//! GreyCat is the real source. `Memory` is an in-memory source, for the bridge's tests.

use std::fmt;
use std::sync::atomic::{AtomicU64, AtomicUsize, Ordering};
use std::time::Instant;

/// The graph a lookup targets.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum GraphFilter {
    /// The default graph.
    Default,
    /// A named graph, by its IRI (without angle brackets).
    Named(String),
    /// All graphs: the default graph and the named graphs.
    Any,
}

/// A triple found, its terms written as in N-Triples. `graph`: the graph's IRI, `None` for the default graph.
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub struct Row {
    pub graph: Option<String>,
    pub subject: String,
    pub predicate: String,
    pub object: String,
}

/// A simple lookup: each term is known, or free (`None`).
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Pattern {
    pub graph: GraphFilter,
    pub subject: Option<String>,
    pub predicate: Option<String>,
    pub object: Option<String>,
}

impl Pattern {
    /// The lookup of a single triple: all its terms known, in its graph.
    pub fn exact(row: &Row) -> Self {
        Pattern {
            graph: row
                .graph
                .clone()
                .map_or(GraphFilter::Default, GraphFilter::Named),
            subject: Some(row.subject.clone()),
            predicate: Some(row.predicate.clone()),
            object: Some(row.object.clone()),
        }
    }
}

#[derive(Debug)]
pub struct SourceError(pub String);

/// The start of the refusal of a request that this source cannot carry out (no engine, no word search, read-only):
/// the request asks for what the source does not do, 400. Every other error of a source is a failure of GreyCat or
/// of the bridge, 502, never the client's fault.
pub const CANNOT: &str = "this source ";

impl SourceError {
    /// The refusal of a request that this source cannot carry out (`CANNOT`).
    pub fn cannot(what: &str) -> Self {
        SourceError(format!("{CANNOT}{what}"))
    }
}

impl fmt::Display for SourceError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for SourceError {}

/// A page of results, and the cursor of the next page if any remain.
/// The cursor belongs to the source: the bridge hands it back as is to get the rest.
pub type Page = (Vec<Row>, Option<String>);

/// A change to apply to the source. A graph is named by its IRI, `None` for the default graph.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Change {
    /// Creates the graph if it does not exist.
    Create(String),
    /// Clears the graph.
    Clear(Option<String>),
    /// Drops the graph; the default graph is cleared.
    Drop(Option<String>),
    /// Removes triples from the graph.
    Remove(Option<String>, Vec<Row>),
    /// Adds triples to the graph.
    Add(Option<String>, Vec<Row>),
}

/// The default length ceiling on written IRIs (`BRIDGE_IRI_MAX_BYTES`): the same as GreyCat's
/// (`TRIPLESTORE_IRI_MAX_BYTES`).
pub const IRI_MAX_DEFAULT: usize = 4096;
/// The values `BRIDGE_IRI_MAX_BYTES` may take: those of GreyCat's `TRIPLESTORE_IRI_MAX_BYTES` (`NTriples::IRI_MAX_LEAST`
/// and `NTriples::IRI_MAX_MOST`). `server/scripts/test_declared_once.py` holds the default and both bounds equal to
/// GreyCat's.
pub const IRI_MAX_LEAST: usize = 256;
pub const IRI_MAX_MOST: usize = 16_384;

/// This process's length ceiling on written IRIs, set at start-up from the configuration, in the bridge as in each
/// compute process (`main::build`).
static IRI_MAX: AtomicUsize = AtomicUsize::new(IRI_MAX_DEFAULT);

/// Sets the length ceiling on written IRIs (`BRIDGE_IRI_MAX_BYTES`, already validated).
pub fn iri_max_is(most: usize) {
    IRI_MAX.store(most, Ordering::Relaxed);
}

/// The length ceiling on written IRIs, in bytes.
pub fn iri_max() -> usize {
    IRI_MAX.load(Ordering::Relaxed)
}

/// The start of the refusal of an IRI that is too long, from GreyCat (the server's `NTriples`) as from the bridge.
pub const IRI_TOO_LONG: &str = "IRI too long: ";
/// The start of the refusal of a blank node label that is too long, from GreyCat as from the bridge.
pub const LABEL_TOO_LONG: &str = "blank node label too long: ";
/// The longest language tag that can be written, in bytes: well beyond real tags (`en`, `zh-Hant-TW`,
/// `sl-rozaj-biske`). The RFC 5646 grammar allows any number of subtags; GreyCat refuses likewise.
pub const LANG_MAX: usize = 64;
/// The start of the refusal of a language tag that is too long, from GreyCat as from the bridge.
pub const LANG_TOO_LONG: &str = "language tag too long: ";

/// What a term written as in N-Triples says if it carries an IRI longer than `most` bytes: an IRI, counted between
/// its angle brackets, a blank node label, counted after `_:`, or a literal's datatype. Or a language tag of more
/// than `LANG_MAX` bytes, counted after the last `"@`.
fn term_too_long(term: &str, most: usize) -> Option<String> {
    if term.starts_with('"') && !term.ends_with('"') && !term.ends_with('>') {
        let size = term.len() - term.rfind("\"@")? - 2;
        return (size > LANG_MAX).then(|| {
            format!("{LANG_TOO_LONG}{size} bytes, the ceiling is {LANG_MAX}: nothing was sent")
        });
    }
    let (prefix, size) = if let Some(label) = term.strip_prefix("_:") {
        (LABEL_TOO_LONG, label.len())
    } else if term.starts_with('<') {
        (IRI_TOO_LONG, term.len().saturating_sub(2))
    } else if term.starts_with('"') && term.ends_with('>') {
        // `"value"^^<type>`: a quote inside the value is escaped, so the last `"^^<` closes the value
        let at = term.rfind("\"^^<")?;
        (IRI_TOO_LONG, term.len() - at - 5)
    } else {
        return None;
    };
    (size > most).then(|| {
        format!(
            "{prefix}{size} bytes, the ceiling is {most} (BRIDGE_IRI_MAX_BYTES): nothing was sent"
        )
    })
}

/// The refusal of a batch of changes that carries an IRI longer than `most` bytes: graph name, IRI, literal datatype or
/// blank node label. `None`: the batch may go. The bridge sends nothing of this batch: GreyCat would refuse it too, but
/// the bridge is not the only entry point, and this way it states the refusal before sending anything.
pub fn too_long(changes: &[Change], most: usize) -> Option<String> {
    let graph = |name: &str| {
        (name.len() > most).then(|| format!("{IRI_TOO_LONG}{} bytes, the ceiling is {most} (BRIDGE_IRI_MAX_BYTES): nothing was sent", name.len()))
    };
    for change in changes {
        let (name, rows): (Option<&str>, &[Row]) = match change {
            Change::Create(g) => (Some(g), &[]),
            Change::Clear(g) | Change::Drop(g) => (g.as_deref(), &[]),
            Change::Remove(g, rows) | Change::Add(g, rows) => (g.as_deref(), rows),
        };
        if let Some(refused) = name.and_then(graph) {
            return Some(refused);
        }
        for row in rows {
            if let Some(refused) = row.graph.as_deref().and_then(graph) {
                return Some(refused);
            }
            for term in [&row.subject, &row.predicate, &row.object] {
                if let Some(refused) = term_too_long(term, most) {
                    return Some(refused);
                }
            }
        }
    }
    None
}

/// The dataset chosen through the protocol: the graphs read as the default graph, and the named graphs.
/// Empty, it lets the query choose.
#[derive(Debug, Clone, Copy, Default, PartialEq)]
pub struct Dataset<'a> {
    pub defaults: &'a [String],
    pub named: &'a [String],
}

impl Dataset<'_> {
    pub fn given(&self) -> bool {
        !self.defaults.is_empty() || !self.named.is_empty()
    }
}

/// The formats the client accepts for a query's response: the one for results (SELECT, ASK) and the one for a graph
/// (CONSTRUCT, DESCRIBE). Empty: the client accepts none the engine can write.
#[derive(Debug, Clone, Copy, Default, PartialEq)]
pub struct Formats<'a> {
    pub results: &'a str,
    pub graph: &'a str,
}

/// The start of the message of a source that can write none of the formats the client accepts.
pub const NO_FORMAT: &str = "format: ";

pub trait Source: Send + Sync {
    /// Has the source itself evaluate a SPARQL query, and write the response in the wanted format too.
    /// Returns the content type on a first line, then the text. This is the GreyCat-native architecture: the engine
    /// is in GreyCat, and the bridge only passes the query and its response on.
    fn query(
        &self,
        _text: &str,
        _union: bool,
        _dataset: Dataset<'_>,
        _formats: Formats<'_>,
    ) -> Result<String, SourceError> {
        Err(SourceError::cannot("does not evaluate queries"))
    }

    /// Has the source itself apply a SPARQL update, entirely or not at all.
    /// `mark` makes the blank nodes the update writes belong to this request.
    fn update(
        &self,
        _text: &str,
        _union: bool,
        _mark: &str,
        _dataset: Dataset<'_>,
    ) -> Result<(), SourceError> {
        Err(SourceError::cannot("does not apply updates"))
    }

    /// What a query (`update` false) or an update (`update` true) does, according to the source engine's parse. On
    /// the GreyCat-native architecture, this is what the bridge states to the token: the engine that describes the
    /// text is the one that runs it. An error: the engine cannot parse this text, or this source has no engine.
    fn described(&self, _text: &str, _update: bool) -> Result<Described, SourceError> {
        Err(SourceError::cannot("does not describe queries"))
    }

    /// The identifiers of the revoked tokens, held by the source.
    fn revoked(&self) -> Result<Vec<String>, SourceError> {
        Err(SourceError::cannot("holds no list of revoked tokens"))
    }

    /// Says whether this source accepts a write to this graph (`None`: the default graph), before the write is
    /// prepared. Used to refuse a `LOAD` before fetching its document.
    fn may_write(&self, _graph: Option<&str>) -> Result<(), SourceError> {
        Ok(())
    }

    /// Says whether a text value carries all the words of a question (word search).
    fn words_hold(&self, _value: &str, _question: &str) -> Result<bool, SourceError> {
        Err(SourceError::cannot("has no word search"))
    }

    /// Applies a sequence of changes, in order, entirely or not at all.
    fn apply(&self, _changes: &[Change]) -> Result<(), SourceError> {
        Err(SourceError::cannot("cannot be written"))
    }

    /// The triples matching the lookup, `limit` at most: the first page if `cursor` is `None`, otherwise the page
    /// after the one that returned this cursor.
    fn page(
        &self,
        pattern: &Pattern,
        cursor: Option<&str>,
        limit: u64,
    ) -> Result<Page, SourceError>;

    /// For each triple, in order: true if the source holds it, in its graph. This is what the exact lookup of the
    /// triple would say, one triple at most (`page`), and that is how a source that knows no better answers. GreyCat
    /// answers for the whole batch in one call (`sparql_api::triples_held`): an update that adds N triples does not
    /// make N round trips under the write lock (`overlay::Overlay::add_all`).
    fn held(&self, rows: &[Row]) -> Result<Vec<bool>, SourceError> {
        rows.iter()
            .map(|row| Ok(!self.page(&Pattern::exact(row), None, 1)?.0.is_empty()))
            .collect()
    }

    /// The IRIs of the named graphs.
    fn graphs(&self) -> Result<Vec<String>, SourceError>;
    /// The graphs whose resources are stored under a key that is not their exact text (`host_lowercase`, `folded` in
    /// GreyCat): `None` for the default graph, the IRI without angle brackets otherwise. No default implementation: a
    /// wrapper that forgot to pass the call on to its source would return an empty list, and `Restricted` would let
    /// through what it must refuse.
    fn loose_graphs(&self) -> Result<Vec<Option<String>>, SourceError>;
}

/// What parsing a query or an update tells the bridge, for the token that comes with it.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct Described {
    /// `select`, `ask`, `construct` or `describe`; `None` for an update.
    pub form: Option<String>,
    /// The kinds of operation of an update: `insert`, `delete`, `load`, `clear`, `create`, `drop`.
    pub updates: Vec<String>,
    /// The graphs written: an IRI, `default`, `?` for a variable, `*` for all.
    pub targets: Vec<String>,
    /// The text uses word search.
    pub words: bool,
    /// The text carries the word `SERVICE`.
    pub service: bool,
}

impl Described {
    /// Reads the summary GreyCat returns (`sparql_api::described`). Any field that is missing or of another type is an
    /// error: an incomplete summary must never pass for a query that does nothing.
    pub fn read(written: &str) -> Result<Self, SourceError> {
        let wrong = |what: &str| SourceError(format!("unexpected query summary: {what}"));
        let value: serde_json::Value =
            serde_json::from_str(written).map_err(|e| wrong(&e.to_string()))?;
        let list = |name: &str| -> Result<Vec<String>, SourceError> {
            let items = value
                .get(name)
                .and_then(serde_json::Value::as_array)
                .ok_or_else(|| wrong(name))?;
            items
                .iter()
                .map(|item| item.as_str().map(str::to_owned).ok_or_else(|| wrong(name)))
                .collect()
        };
        let flag = |name: &str| {
            value
                .get(name)
                .and_then(serde_json::Value::as_bool)
                .ok_or_else(|| wrong(name))
        };
        let form = match value.get("form") {
            Some(serde_json::Value::Null) => None,
            Some(serde_json::Value::String(form)) => Some(form.clone()),
            _ => return Err(wrong("form")),
        };
        Ok(Self {
            form,
            updates: list("updates")?,
            targets: list("targets")?,
            words: flag("words")?,
            service: flag("service")?,
        })
    }
}

/// What a request is allowed to ask of its source. A ceiling of 0 limits nothing.
#[derive(Debug, Clone, Copy, Default)]
pub struct Limits {
    /// The time by which the request must have finished. `None`: no maximum duration.
    pub deadline: Option<Instant>,
    pub calls_max: u64,
    pub rows_max: u64,
}

/// The start of the message of a request stopped because it ran too long: the bridge answers 504. GreyCat starts
/// its own deadline refusal with the same words.
pub const TOO_LONG: &str = "deadline exceeded";
/// The start of the message of a call GreyCat could not receive or finish: a GreyCat failure, not a bridge one.
pub const UNREACHABLE: &str = "GreyCat does not answer the bridge";
/// The start of the message of a connection GreyCat refuses to the bridge: one of the bridge's accounts is not set up
/// yet, or its password no longer matches. A fault in the installation, not a malformed request: 502, like
/// `UNREACHABLE`.
pub const ACCOUNT_REFUSED: &str = "GreyCat refuses the connection of the bridge's account";
thread_local! {
    /// The time by which the request this thread handles must have finished. The source's client uses it so as not
    /// to wait for a response longer than the request is allowed to last.
    static DEADLINE: std::cell::Cell<Option<Instant>> = const { std::cell::Cell::new(None) };
}

/// Handles a request under a deadline: every call to the source made by this thread respects it.
pub fn under_deadline<T>(deadline: Option<Instant>, work: impl FnOnce() -> T) -> T {
    let before = DEADLINE.with(|held| held.replace(deadline));
    let done = work();
    DEADLINE.with(|held| held.set(before));
    done
}

/// How long a call to the source may still last: `most` at most, less if the request's deadline is nearer. An error
/// if the deadline has already passed.
pub fn time_left(most: std::time::Duration) -> Result<std::time::Duration, SourceError> {
    match DEADLINE.with(std::cell::Cell::get) {
        None => Ok(most),
        Some(deadline) => match deadline.checked_duration_since(Instant::now()) {
            Some(left) if !left.is_zero() => Ok(left.min(most)),
            _ => Err(SourceError(format!(
                "{TOO_LONG}: the request has reached its maximum duration"
            ))),
        },
    }
}

/// True if the deadline of the request this thread handles has passed.
pub fn deadline_passed() -> bool {
    DEADLINE
        .with(std::cell::Cell::get)
        .is_some_and(|deadline| Instant::now() >= deadline)
}

/// What a token lets the holder read, and the limits it lowers, for a query evaluated by the source itself (the
/// GreyCat-native architecture). The bridge does not see what the source reads: the source applies these rights,
/// where it reads. Graphs are named as in a token (`default`, or a bare IRI), predicates with their angle brackets.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct Rights {
    /// The only readable graphs. `None`: all of them.
    pub readable: Option<Vec<String>>,
    pub closed: Vec<String>,
    /// The only visible predicates. `None`: all of them.
    pub visible: Option<Vec<String>>,
    pub hidden: Vec<String>,
    /// Maximum duration and number of solutions per step. 0: the source's own.
    pub seconds: u64,
    pub rows: u64,
    /// True: a token rule refuses word search, however the query reaches it.
    pub no_words: bool,
    /// The only graphs the token writes to, among those it reads. `None`: every one it reads.
    pub writable: Option<Vec<String>>,
}

thread_local! {
    /// The token rights of the request this thread handles, when the source must apply them itself.
    static RIGHTS: std::cell::RefCell<Option<Rights>> = const { std::cell::RefCell::new(None) };
}

/// Handles a request whose source applies the token's rights itself.
pub fn under_rights<T>(rights: Option<Rights>, work: impl FnOnce() -> T) -> T {
    let before = RIGHTS.with(|held| held.replace(rights));
    let done = work();
    RIGHTS.with(|held| held.replace(before));
    done
}

/// An update GreyCat computes (the GreyCat-native architecture): the most bytes of triples it may write or remove,
/// and what GreyCat said it wrote.
#[derive(Clone, Copy, Default)]
struct Writes {
    most: Option<u64>,
    /// A write call has gone to GreyCat.
    sent: bool,
    /// What GreyCat said it wrote in the last call sent: nothing until it is known.
    written: Option<u64>,
}

thread_local! {
    static WRITES: std::cell::Cell<Writes> = const { std::cell::Cell::new(Writes { most: None, sent: false, written: None }) };
}

/// Handles a request whose updates computed by GreyCat cannot write or remove more than `most` bytes of triples (the
/// bytes reserved for it on the client's write volume quota, plus what is already counted for the request). Also returns the bytes
/// GreyCat wrote: zero if no write call was sent, nothing if a call was sent without knowing what it wrote (cut off
/// on the way).
pub fn under_write_most<T>(most: Option<u64>, work: impl FnOnce() -> T) -> (T, Option<u64>) {
    let before = WRITES.with(|held| {
        held.replace(Writes {
            most,
            ..Writes::default()
        })
    });
    let done = work();
    let after = WRITES.with(|held| held.replace(before));
    (done, if after.sent { after.written } else { Some(0) })
}

/// The most bytes the current update may write, if set (`under_write_most`).
pub fn write_most() -> Option<u64> {
    WRITES.with(|held| held.get().most)
}

/// A write call leaves for GreyCat: what it writes is not known before its response.
pub fn write_leaving() {
    WRITES.with(|held| {
        held.set(Writes {
            sent: true,
            written: None,
            ..held.get()
        })
    });
    crate::isolate::greycat_write_sent();
}

/// GreyCat answered the write call: it wrote `bytes` bytes of triples (zero for a refusal).
pub fn written(bytes: u64) {
    WRITES.with(|held| {
        held.set(Writes {
            written: Some(bytes),
            ..held.get()
        })
    });
}

/// The bridge's memory budget, and the client the current request works for.
pub struct Room {
    pub budget: std::sync::Arc<crate::ops::Budget>,
    pub client: String,
}

thread_local! {
    static ROOM: std::cell::RefCell<Option<Room>> = const { std::cell::RefCell::new(None) };
    /// The room the last response read by this thread still holds on the budget: it follows the response.
    static KEPT: std::cell::RefCell<Option<crate::ops::Held>> = const { std::cell::RefCell::new(None) };
}

/// Does the work while giving the source the bridge's memory budget: a GreyCat response takes its room there before
/// it is read.
pub fn under_room<T>(room: Option<Room>, work: impl FnOnce() -> T) -> T {
    let before = ROOM.with(|held| held.replace(room));
    let done = work();
    ROOM.with(|held| held.replace(before));
    done
}

/// Keeps the room of a response read, so that it follows the response until it is sent. Given back at the end of
/// the read and taken again when sending, the response would count nowhere in between, and eight requests at once
/// would take the bridge over its budget.
pub fn keep_room(held: Option<crate::ops::Held>) {
    KEPT.with(|kept| *kept.borrow_mut() = held);
}

/// The room kept by the last response read on this thread, if any. It is handed over only once.
pub fn kept_room() -> Option<crate::ops::Held> {
    KEPT.with(|kept| kept.borrow_mut().take())
}

/// Takes `bytes` bytes from the bridge's budget for the current request. Nothing to take outside a request served by
/// the bridge itself (compute process, tests): `Ok(None)`. No more room: an error that reports the full budget.
pub fn room_for(bytes: u64) -> Result<Option<crate::ops::Held>, SourceError> {
    let mut held = ROOM.with(|held| {
        held.borrow()
            .as_ref()
            .map(|room| room.budget.take(&room.client, 0))
    });
    match &mut held {
        None => Ok(None),
        Some(taken) => more_room(taken, bytes).map(|()| held.flatten()),
    }
}

/// Takes `more` more bytes for the current request, at once or not at all: nothing waits in a worker thread. Without
/// room, the error says whether coming back later will change anything: a response larger than what one client can
/// hold will never pass, and a "503, come back in a moment" would only make the client start again for nothing.
pub fn more_room(held: &mut Option<crate::ops::Held>, more: u64) -> Result<(), SourceError> {
    let Some(taken) = held else { return Ok(()) };
    match taken.try_grow(more) {
        Ok(()) => Ok(()),
        Err(crate::ops::NoRoom::Never) => {
            let (wanted, most) = (taken.bytes() + more, taken.most_at_once());
            Err(SourceError(format!(
                "{TOO_MUCH}: GreyCat's response is {wanted} bytes or more, and the bridge holds no more than {most} for one client (BRIDGE_PENDING_MEMORY_MAX_MIB). Add LIMIT, or ask for less."
            )))
        }
        Err(crate::ops::NoRoom::NotNow) => Err(SourceError(format!(
            "{NO_ROOM}: come back in a moment, or ask for less (BRIDGE_PENDING_MEMORY_MAX_MIB)"
        ))),
    }
}

/// The start of the message for a GreyCat response the bridge has no room to receive: 503.
pub const NO_ROOM: &str = "the bridge has no room left to receive this response";

/// The rights the source must apply to the current request, if any.
pub fn rights() -> Option<Rights> {
    RIGHTS.with(|held| held.borrow().clone())
}

/// The start of the message of a read or a write the presented token does not allow: the bridge answers 403.
/// GreyCat starts its own refusal with the same words.
pub const DENIED: &str = "permission denied";
/// The word search predicate.
const WORDS_PREDICATE: &str = "<urn:greycat:words>";

/// Applies a token's rights to everything the bridge reads from and writes to its source.
///
/// The engine sees only what the token lets it see: the triples of a closed graph or of a hidden predicate never
/// reach it. A query, whatever its form, can therefore neither return them, nor count them, nor use them to filter.
/// Each change is checked before it is written, and a request that holds a single change too many writes nothing.
///
/// In a graph with a loose key, `<HTTP://EXAMPLE.ORG/salary>` and `<http://example.org/salary>` are one resource for GreyCat, but two
/// texts for the token. Another spelling of a hidden predicate would pass the check, then write or delete under the
/// hidden predicate's key, and data stored under another spelling could be read. Comparing the way GreyCat stores
/// would mean rebuilding its key here (`nfkd_casefold` and its Unicode tables), or asking GreyCat for the key of each
/// predicate read. The bridge more simply refuses a token that hides predicates and can read such a graph, whatever
/// the query; GreyCat refuses likewise on the GreyCat-native architecture (`SpRights::refuse_loose_keys`). The holder
/// closes that graph in the token.
pub struct Restricted<'a> {
    inner: &'a dyn Source,
    grant: &'a crate::tokens::Grant,
    /// The check of graphs with a loose key, made once per request: `Err` keeps the reason for the refusal.
    loose: std::sync::OnceLock<Result<(), String>>,
}

impl<'a> Restricted<'a> {
    pub fn new(inner: &'a dyn Source, grant: &'a crate::tokens::Grant) -> Self {
        Restricted {
            inner,
            grant,
            loose: std::sync::OnceLock::new(),
        }
    }

    fn denied(what: impl std::fmt::Display) -> SourceError {
        SourceError(format!("{DENIED}: {what}"))
    }

    /// Refuses the whole request if the token hides predicates and can read a graph with a loose key.
    fn exact_keys_only(&self) -> Result<(), SourceError> {
        if !self.grant.hides_predicates() {
            return Ok(());
        }
        let verdict = self.loose.get_or_init(|| match self.inner.loose_graphs() {
            Err(SourceError(message)) => Err(message),
            Ok(loose) => match loose.iter().find(|graph| self.grant.reads(graph.as_deref())) {
                Some(graph) => Err(format!(
                    "{DENIED}: this token hides predicates and can read {}, whose key is loose (host_lowercase or folded): another spelling of a hidden predicate stands for the same predicate there. Close this graph in the token (--close-graph), or hide no predicate",
                    graph.as_deref().map_or_else(|| "the default graph".to_owned(), |iri| format!("the graph <{iri}>"))
                )),
                None => Ok(()),
            },
        });
        verdict.clone().map_err(SourceError)
    }

    fn may_change(&self, graph: &Option<String>, rows: &[Row]) -> Result<(), SourceError> {
        let name = graph.as_deref().unwrap_or("the default graph");
        if !self.grant.writes(graph.as_deref()) {
            return Err(Self::denied(format!(
                "this token does not write into {name}"
            )));
        }
        match rows.iter().find(|row| !self.grant.shows(&row.predicate)) {
            Some(row) => Err(Self::denied(format!(
                "this token does not write the predicate {}",
                row.predicate
            ))),
            None => Ok(()),
        }
    }
}

impl Source for Restricted<'_> {
    fn page(
        &self,
        pattern: &Pattern,
        cursor: Option<&str>,
        limit: u64,
    ) -> Result<Page, SourceError> {
        self.exact_keys_only()?;
        let closed = match &pattern.graph {
            GraphFilter::Named(graph) => !self.grant.reads(Some(graph)),
            GraphFilter::Default => !self.grant.reads(None),
            GraphFilter::Any => false,
        };
        let words = pattern.predicate.as_deref() == Some(WORDS_PREDICATE);
        // word search would reveal that a word exists in a hidden value: no search when predicates are hidden
        let hidden = if words {
            self.grant.hides_predicates()
        } else {
            pattern
                .predicate
                .as_deref()
                .is_some_and(|p| !self.grant.shows(p))
        };
        if closed || hidden {
            return Ok((Vec::new(), None));
        }
        // A page that holds only closed or hidden triples is not returned empty: the next one is read here.
        // Otherwise, the number of calls the holder sees (and its `calls` limit) would tell how many triples are
        // hidden from it. The bridge's limits, underneath, still bound this work.
        let mut from = cursor.map(str::to_owned);
        loop {
            let (mut rows, next) = self.inner.page(pattern, from.as_deref(), limit)?;
            rows.retain(|row| {
                self.grant.reads(row.graph.as_deref())
                    && (words || self.grant.shows(&row.predicate))
            });
            if !rows.is_empty() || next.is_none() {
                return Ok((rows, next));
            }
            from = next;
        }
    }

    /// What `page` would say of each triple: a triple of a closed graph or of a hidden predicate is not held as far as
    /// the holder is concerned, and the source is not asked about it. The others are asked about, in one batch.
    fn held(&self, rows: &[Row]) -> Result<Vec<bool>, SourceError> {
        self.exact_keys_only()?;
        let visible = |row: &Row| {
            let words = row.predicate == WORDS_PREDICATE;
            let hidden = if words {
                self.grant.hides_predicates()
            } else {
                !self.grant.shows(&row.predicate)
            };
            self.grant.reads(row.graph.as_deref()) && !hidden
        };
        let asked: Vec<Row> = rows.iter().filter(|row| visible(row)).cloned().collect();
        let mut answers = if asked.is_empty() {
            Vec::new()
        } else {
            self.inner.held(&asked)?
        }
        .into_iter();
        rows.iter()
            .map(|row| {
                Ok(visible(row)
                    && answers
                        .next()
                        .ok_or_else(|| SourceError("incomplete existence response".into()))?)
            })
            .collect()
    }

    fn graphs(&self) -> Result<Vec<String>, SourceError> {
        Ok(self
            .inner
            .graphs()?
            .into_iter()
            .filter(|graph| self.grant.reads(Some(graph)))
            .collect())
    }

    fn loose_graphs(&self) -> Result<Vec<Option<String>>, SourceError> {
        self.inner.loose_graphs()
    }

    fn apply(&self, changes: &[Change]) -> Result<(), SourceError> {
        self.exact_keys_only()?;
        for change in changes {
            match change {
                Change::Create(graph) => self.may_change(&Some(graph.clone()), &[])?,
                Change::Clear(graph) | Change::Drop(graph) => {
                    self.may_change(graph, &[])?;
                    if self.grant.hides_predicates() {
                        // clearing a graph would also erase what the token does not see
                        return Err(Self::denied(
                            "this token does not see every predicate: it neither clears nor drops a graph",
                        ));
                    }
                }
                Change::Remove(graph, rows) | Change::Add(graph, rows) => {
                    self.may_change(graph, rows)?
                }
            }
        }
        self.inner.apply(changes)
    }

    fn query(
        &self,
        text: &str,
        union: bool,
        dataset: Dataset<'_>,
        formats: Formats<'_>,
    ) -> Result<String, SourceError> {
        // The bridge does not filter what the source's engine reads. The query passes only if the token's rights are
        // passed on to it (`under_rights`): the source then applies them.
        if rights().is_none() {
            return Err(Self::denied(
                "this token limits graphs or predicates: its rights are not passed on to GreyCat's engine, use /sparql",
            ));
        }
        self.exact_keys_only()?;
        self.inner.query(text, union, dataset, formats)
    }

    fn update(
        &self,
        text: &str,
        union: bool,
        mark: &str,
        dataset: Dataset<'_>,
    ) -> Result<(), SourceError> {
        // As for a read: the bridge does not see what the source's engine reads and writes. The update passes only if
        // the token's rights are passed on to it: the source then applies them.
        if rights().is_none() {
            return Err(Self::denied(
                "this token limits graphs or predicates: its rights are not passed on to GreyCat's engine, use /sparql",
            ));
        }
        self.exact_keys_only()?;
        self.inner.update(text, union, mark, dataset)
    }

    fn described(&self, text: &str, update: bool) -> Result<Described, SourceError> {
        self.inner.described(text, update)
    }

    fn words_hold(&self, value: &str, question: &str) -> Result<bool, SourceError> {
        self.inner.words_hold(value, question)
    }

    fn may_write(&self, graph: Option<&str>) -> Result<(), SourceError> {
        if self.grant.writes(graph) {
            self.inner.may_write(graph)
        } else {
            Err(Self::denied(format!(
                "this token does not write into {}",
                graph.unwrap_or("the default graph")
            )))
        }
    }
}

thread_local! {
    /// The calls to the source made outside it for the request this thread handles: those of the word search
    /// function. Number made, ceiling (0: none), and true if the ceiling was reached.
    static EXTRA: std::cell::Cell<(u64, u64, bool)> = const { std::cell::Cell::new((0, 0, false)) };
}

/// Handles a request under a ceiling on calls made outside its source. Also returns the number of those calls, and
/// true if the ceiling was reached: the response is then incomplete, and must be refused.
pub fn under_budget<T>(calls_max: u64, work: impl FnOnce() -> T) -> (T, u64, bool) {
    let before = EXTRA.with(|held| held.replace((0, calls_max, false)));
    let done = work();
    let (made, _, over) = EXTRA.with(|held| held.replace(before));
    (done, made, over)
}

/// Counts a call made outside the source for the current request. False: the ceiling is reached, or the maximum
/// duration has passed, and the call must not go out.
pub fn extra_call() -> bool {
    EXTRA.with(|held| {
        let (made, most, over) = held.get();
        if over || (most > 0 && made >= most) || deadline_passed() {
            held.set((made, most, true));
            return false;
        }
        held.set((made + 1, most, false));
        true
    })
}

/// Refuses any word search, for a token one of whose rules forbids it. The rule is checked before the query, on what
/// the text shows; a predicate computed during the query (`BIND(IRI(…))`) is seen only here, when the search reaches
/// the source.
pub struct NoWords<'a> {
    pub inner: &'a dyn Source,
}

impl Source for NoWords<'_> {
    fn page(
        &self,
        pattern: &Pattern,
        cursor: Option<&str>,
        limit: u64,
    ) -> Result<Page, SourceError> {
        if pattern.predicate.as_deref() == Some(WORDS_PREDICATE) {
            return Err(SourceError(format!(
                "{DENIED}: this token does not allow word search"
            )));
        }
        self.inner.page(pattern, cursor, limit)
    }

    fn held(&self, rows: &[Row]) -> Result<Vec<bool>, SourceError> {
        if rows.iter().any(|row| row.predicate == WORDS_PREDICATE) {
            return Err(SourceError(format!(
                "{DENIED}: this token does not allow word search"
            )));
        }
        self.inner.held(rows)
    }

    fn graphs(&self) -> Result<Vec<String>, SourceError> {
        self.inner.graphs()
    }

    fn loose_graphs(&self) -> Result<Vec<Option<String>>, SourceError> {
        self.inner.loose_graphs()
    }

    fn apply(&self, changes: &[Change]) -> Result<(), SourceError> {
        self.inner.apply(changes)
    }

    fn query(
        &self,
        text: &str,
        union: bool,
        dataset: Dataset<'_>,
        formats: Formats<'_>,
    ) -> Result<String, SourceError> {
        self.inner.query(text, union, dataset, formats)
    }

    fn update(
        &self,
        text: &str,
        union: bool,
        mark: &str,
        dataset: Dataset<'_>,
    ) -> Result<(), SourceError> {
        self.inner.update(text, union, mark, dataset)
    }

    fn described(&self, text: &str, update: bool) -> Result<Described, SourceError> {
        self.inner.described(text, update)
    }

    fn may_write(&self, graph: Option<&str>) -> Result<(), SourceError> {
        self.inner.may_write(graph)
    }

    fn words_hold(&self, _value: &str, _question: &str) -> Result<bool, SourceError> {
        Err(SourceError(format!(
            "{DENIED}: this token does not allow word search"
        )))
    }
}

/// The start of the message of a request stopped by a ceiling: the bridge answers 500.
pub const TOO_MUCH: &str = "bridge limit exceeded";

/// Counts what a request asks of its source, the number of calls and of triples read, and stops it when it exceeds
/// its limits. This is how a request that is too long or too wide is cancelled cleanly: the engine receives an error
/// at its next call, and nothing more is asked of GreyCat.
/// With `trace`, each call is written to the log, to understand the plan the engine follows.
pub struct Counted<'a> {
    pub inner: &'a dyn Source,
    pub calls: AtomicU64,
    pub rows: AtomicU64,
    pub trace: bool,
    pub limits: Limits,
    /// True: an overrun is reported without its figures. Under the filter of a token's rights, the figures also count
    /// what is hidden from the holder, and must not be returned to it.
    pub quiet: bool,
    /// True: this counter is the request's, and its figures are also kept for the whole process.
    pub mirrored: bool,
}

/// The calls made to GreyCat and the triples read by the request of this compute process, kept up to date while it
/// runs: the watchdog thread that stops a request (duration, memory) reads them while the computation thread is
/// stopped. Without them, the request would be logged with 0 calls and 0 triples.
pub static CALLS_HERE: AtomicU64 = AtomicU64::new(0);
pub static ROWS_HERE: AtomicU64 = AtomicU64::new(0);

impl<'a> Counted<'a> {
    pub fn new(inner: &'a dyn Source, trace: bool, limits: Limits) -> Self {
        Self {
            inner,
            calls: AtomicU64::new(0),
            rows: AtomicU64::new(0),
            trace,
            limits,
            quiet: false,
            mirrored: false,
        }
    }

    /// The same counter, whose figures are also kept for the whole process: the request's counter.
    pub fn mirrored(mut self) -> Self {
        self.mirrored = true;
        self
    }

    /// Counts a call to the source.
    fn called(&self) {
        self.calls.fetch_add(1, Ordering::Relaxed);
        if self.mirrored {
            CALLS_HERE.fetch_add(1, Ordering::Relaxed);
        }
    }

    /// The same counter, which keeps its figures quiet: for the one that counts under the filter of a token's rights.
    pub fn quiet(mut self) -> Self {
        self.quiet = true;
        self
    }

    /// The message of a reached ceiling: with its figures, or without them for a quiet counter.
    fn over(&self, what: String) -> SourceError {
        if self.quiet {
            SourceError(format!(
                "{TOO_MUCH}: the request reads too much for this endpoint. Add LIMIT, or ask for less."
            ))
        } else {
            SourceError(format!("{TOO_MUCH}: {what}"))
        }
    }

    /// Refuses the coming call if the request has already reached one of its limits.
    fn allowed(&self) -> Result<(), SourceError> {
        let (calls, rows) = self.totals();
        if self
            .limits
            .deadline
            .is_some_and(|deadline| Instant::now() >= deadline)
        {
            return Err(SourceError(format!(
                "{TOO_LONG}: the request is stopped after {calls} calls to GreyCat and {rows} triples read"
            )));
        }
        if self.limits.calls_max > 0 && calls >= self.limits.calls_max {
            return Err(self.over(format!(
                "{calls} calls to GreyCat, the ceiling is {}",
                self.limits.calls_max
            )));
        }
        if self.limits.rows_max > 0 && rows >= self.limits.rows_max {
            return Err(self.over(format!(
                "{rows} triples read, the ceiling is {}",
                self.limits.rows_max
            )));
        }
        Ok(())
    }

    pub fn totals(&self) -> (u64, u64) {
        (
            self.calls.load(Ordering::Relaxed),
            self.rows.load(Ordering::Relaxed),
        )
    }

    /// Counts a call that read `read` triples, and refuses what follows beyond the memory and triple ceilings.
    fn read(&self, read: u64) -> Result<(), SourceError> {
        self.called();
        let rows = self.rows.fetch_add(read, Ordering::Relaxed) + read;
        if self.mirrored {
            ROWS_HERE.fetch_add(read, Ordering::Relaxed);
        }
        if crate::mem::over() {
            return Err(self.over(crate::mem::TOO_BIG.to_owned()));
        }
        // the ceiling also applies within a page: otherwise a single page would return up to 10,000 triples under a
        // ceiling of 1 (a `--limit triples=1` token, for example)
        if self.limits.rows_max > 0 && rows > self.limits.rows_max {
            return Err(self.over(format!(
                "{rows} triples read, the ceiling is {}",
                self.limits.rows_max
            )));
        }
        Ok(())
    }
}

impl Source for Counted<'_> {
    /// A batch counts as one call, and each held triple as one triple read: what the exact lookup of each would have
    /// read.
    fn held(&self, rows: &[Row]) -> Result<Vec<bool>, SourceError> {
        self.allowed()?;
        let started = Instant::now();
        let held = self.inner.held(rows)?;
        let found = held.iter().filter(|held| **held).count() as u64;
        self.read(found)?;
        if self.trace {
            crate::ops::say(&format!(
                "  call: existence of {} triples: {found} held, {} ms",
                rows.len(),
                started.elapsed().as_millis()
            ));
        }
        Ok(held)
    }

    fn page(
        &self,
        pattern: &Pattern,
        cursor: Option<&str>,
        limit: u64,
    ) -> Result<Page, SourceError> {
        self.allowed()?;
        let started = Instant::now();
        let page = self.inner.page(pattern, cursor, limit)?;
        self.read(page.0.len() as u64)?;
        if self.trace {
            let term = |t: &Option<String>| {
                t.as_deref()
                    .map_or_else(|| "?".to_owned(), |t| t.chars().take(80).collect())
            };
            crate::ops::say(&format!(
                "  call: {:?} | {} | {} | {} | cursor {}: {} triples, {} ms",
                pattern.graph,
                term(&pattern.subject),
                term(&pattern.predicate),
                term(&pattern.object),
                cursor.unwrap_or("start"),
                page.0.len(),
                started.elapsed().as_millis()
            ));
        }
        Ok(page)
    }

    fn graphs(&self) -> Result<Vec<String>, SourceError> {
        self.allowed()?;
        self.called();
        self.inner.graphs()
    }

    fn loose_graphs(&self) -> Result<Vec<Option<String>>, SourceError> {
        self.allowed()?;
        self.called();
        self.inner.loose_graphs()
    }

    fn apply(&self, changes: &[Change]) -> Result<(), SourceError> {
        self.allowed()?;
        self.called();
        self.inner.apply(changes)
    }

    fn query(
        &self,
        text: &str,
        union: bool,
        dataset: Dataset<'_>,
        formats: Formats<'_>,
    ) -> Result<String, SourceError> {
        self.allowed()?;
        self.called();
        self.inner.query(text, union, dataset, formats)
    }

    fn update(
        &self,
        text: &str,
        union: bool,
        mark: &str,
        dataset: Dataset<'_>,
    ) -> Result<(), SourceError> {
        self.allowed()?;
        self.called();
        self.inner.update(text, union, mark, dataset)
    }

    fn described(&self, text: &str, update: bool) -> Result<Described, SourceError> {
        self.allowed()?;
        self.called();
        self.inner.described(text, update)
    }

    fn may_write(&self, graph: Option<&str>) -> Result<(), SourceError> {
        self.inner.may_write(graph)
    }

    fn words_hold(&self, value: &str, question: &str) -> Result<bool, SourceError> {
        self.inner.words_hold(value, question)
    }
}

#[cfg(test)]
pub use memory::Memory;

/// An in-memory source, for the bridge's tests: a list of triples.
#[cfg(test)]
mod memory {
    use super::{Change, GraphFilter, Page, Pattern, Row, Source, SourceError};
    use std::collections::BTreeSet;
    use std::sync::Mutex;

    #[derive(Default)]
    pub struct Memory {
        rows: Mutex<Vec<Row>>,
        /// named graphs that exist, even empty
        names: Mutex<BTreeSet<String>>,
        /// true: `apply` fails, to test what the bridge does when the source refuses
        pub refuse_writes: bool,
        /// what the source answers when it is made to evaluate a query itself
        pub engine_answer: Option<Result<String, String>>,
        /// the queries it was made to evaluate
        pub engine_asked: Mutex<Vec<(String, bool)>>,
        /// the dataset received with the last call to the engine
        pub engine_dataset: Mutex<(Vec<String>, Vec<String>)>,
        /// The last format asked of the engine.
        pub engine_format: Mutex<String>,
        /// What the engine says of a text it is made to describe. `None`: it parses it as the bridge does.
        pub engine_described: Option<Result<super::Described, String>>,
        /// the texts it was made to describe
        pub engine_described_asked: Mutex<Vec<(String, bool)>>,
        /// the token rights in force at each update it was made to apply
        pub engine_update_rights: Mutex<Vec<Option<super::Rights>>>,
        /// the graphs with a loose key (`None`: the default graph)
        pub loose: Vec<Option<String>>,
    }

    impl Memory {
        pub fn new(rows: &[(Option<&str>, &str, &str, &str)]) -> Self {
            let rows: Vec<Row> = rows
                .iter()
                .map(|(g, s, p, o)| Row {
                    graph: g.map(str::to_owned),
                    subject: (*s).to_owned(),
                    predicate: (*p).to_owned(),
                    object: (*o).to_owned(),
                })
                .collect();
            let names = rows.iter().filter_map(|r| r.graph.clone()).collect();
            Self {
                rows: Mutex::new(rows),
                names: Mutex::new(names),
                ..Self::default()
            }
        }

        /// The whole content, sorted, for the tests' comparisons.
        pub fn dump(&self) -> Vec<String> {
            let mut lines: Vec<String> = self
                .rows
                .lock()
                .unwrap()
                .iter()
                .map(|r| {
                    format!(
                        "{} {} {} {}",
                        r.graph.as_deref().unwrap_or("-"),
                        r.subject,
                        r.predicate,
                        r.object
                    )
                })
                .collect();
            lines.sort();
            lines
        }
    }

    fn wanted(term: &Option<String>, value: &str) -> bool {
        term.as_deref().is_none_or(|t| t == value)
    }

    impl Source for Memory {
        fn page(
            &self,
            pattern: &Pattern,
            cursor: Option<&str>,
            limit: u64,
        ) -> Result<Page, SourceError> {
            // this source's cursor is a position in the list
            let offset: u64 = match cursor {
                Some(c) => c
                    .parse()
                    .map_err(|_| SourceError(format!("invalid cursor: {c}")))?,
                None => 0,
            };
            let rows = self.rows.lock().unwrap();
            let matching: Vec<&Row> = rows
                .iter()
                .filter(|r| match &pattern.graph {
                    GraphFilter::Default => r.graph.is_none(),
                    GraphFilter::Named(g) => r.graph.as_deref() == Some(g),
                    GraphFilter::Any => true,
                })
                .filter(|r| {
                    wanted(&pattern.subject, &r.subject)
                        && wanted(&pattern.predicate, &r.predicate)
                        && wanted(&pattern.object, &r.object)
                })
                .collect();
            let start = usize::try_from(offset)
                .unwrap_or(usize::MAX)
                .min(matching.len());
            let end = start
                .saturating_add(usize::try_from(limit).unwrap_or(usize::MAX))
                .min(matching.len());
            let next = (end < matching.len()).then(|| end.to_string());
            Ok((
                matching[start..end].iter().map(|r| (*r).clone()).collect(),
                next,
            ))
        }

        /// What `page` would say for each triple, in one pass over the list.
        fn held(&self, asked: &[Row]) -> Result<Vec<bool>, SourceError> {
            let rows = self.rows.lock().unwrap();
            let stored: std::collections::HashSet<&Row> = rows.iter().collect();
            Ok(asked.iter().map(|row| stored.contains(row)).collect())
        }

        fn graphs(&self) -> Result<Vec<String>, SourceError> {
            Ok(self.names.lock().unwrap().iter().cloned().collect())
        }

        fn loose_graphs(&self) -> Result<Vec<Option<String>>, SourceError> {
            Ok(self.loose.clone())
        }

        fn query(
            &self,
            text: &str,
            union: bool,
            dataset: super::Dataset<'_>,
            formats: super::Formats<'_>,
        ) -> Result<String, SourceError> {
            self.engine_asked
                .lock()
                .unwrap()
                .push((text.to_owned(), union));
            *self.engine_dataset.lock().unwrap() =
                (dataset.defaults.to_vec(), dataset.named.to_vec());
            match &self.engine_answer {
                // like GreyCat: the response in the requested format, or a format error if the client accepts none
                Some(Ok(json)) => {
                    let wanted = if json.starts_with('{') {
                        formats.results
                    } else {
                        formats.graph
                    };
                    if wanted.is_empty() {
                        return Err(SourceError(format!(
                            "{}no format accepted",
                            super::NO_FORMAT
                        )));
                    }
                    *self.engine_format.lock().unwrap() = wanted.to_owned();
                    Ok(format!("{wanted}\n{json}"))
                }
                Some(Err(message)) => Err(SourceError(message.clone())),
                None => Err(SourceError("no engine".into())),
            }
        }

        fn described(&self, text: &str, update: bool) -> Result<super::Described, SourceError> {
            self.engine_described_asked
                .lock()
                .unwrap()
                .push((text.to_owned(), update));
            match &self.engine_described {
                Some(Ok(described)) => Ok(described.clone()),
                Some(Err(message)) => Err(SourceError(message.clone())),
                // with no engine, the fake parses the text with the bridge's parser
                None => crate::protocol::facts(text, update, &crate::protocol::Settings::default())
                    .map_err(|()| SourceError("unreadable text".into())),
            }
        }

        fn update(
            &self,
            text: &str,
            union: bool,
            _mark: &str,
            dataset: super::Dataset<'_>,
        ) -> Result<(), SourceError> {
            self.engine_update_rights
                .lock()
                .unwrap()
                .push(super::rights());
            self.engine_asked
                .lock()
                .unwrap()
                .push((text.to_owned(), union));
            *self.engine_dataset.lock().unwrap() =
                (dataset.defaults.to_vec(), dataset.named.to_vec());
            match &self.engine_answer {
                Some(Err(message)) => Err(SourceError(message.clone())),
                _ => Ok(()),
            }
        }

        fn apply(&self, changes: &[Change]) -> Result<(), SourceError> {
            if self.refuse_writes {
                return Err(SourceError("write refused".into()));
            }
            let mut rows = self.rows.lock().unwrap();
            let mut names = self.names.lock().unwrap();
            for change in changes {
                match change {
                    Change::Create(g) => {
                        names.insert(g.clone());
                    }
                    Change::Clear(g) => rows.retain(|r| &r.graph != g),
                    Change::Drop(g) => {
                        rows.retain(|r| &r.graph != g);
                        if let Some(g) = g {
                            names.remove(g);
                        }
                    }
                    Change::Remove(_, removed) => rows.retain(|r| !removed.contains(r)),
                    Change::Add(g, added) => {
                        if let Some(g) = g {
                            names.insert(g.clone());
                        }
                        for row in added {
                            if !rows.contains(row) {
                                rows.push(row.clone());
                            }
                        }
                    }
                }
            }
            Ok(())
        }
    }
}

#[cfg(test)]
mod tests {

    /// A graph name, an IRI, a datatype or a blank node label longer than the ceiling refuses the whole batch, whatever
    /// the form of the change; at the exact ceiling, the batch goes. Bytes are UTF-8 bytes.
    #[test]
    fn an_iri_over_the_ceiling_refuses_the_whole_batch_whatever_the_change() {
        let most = 64;
        // an IRI of `size` bytes: `http://example.org/` then `a`s
        let iri = |size: usize| format!("http://example.org/{}", "a".repeat(size - 19));
        let row = |s: String, p: String, o: String| Row {
            graph: None,
            subject: s,
            predicate: p,
            object: o,
        };
        let short = || {
            row(
                "<http://example.org/s>".into(),
                "<http://example.org/p>".into(),
                "\"v\"".into(),
            )
        };
        for (size, refused) in [(most, false), (most + 1, true)] {
            let long = iri(size);
            let batches: Vec<(&str, Vec<Change>)> = vec![
                ("creation", vec![Change::Create(long.clone())]),
                ("clear", vec![Change::Clear(Some(long.clone()))]),
                ("drop", vec![Change::Drop(Some(long.clone()))]),
                (
                    "addition to the graph",
                    vec![Change::Add(Some(long.clone()), vec![short()])],
                ),
                (
                    "removal from the graph",
                    vec![Change::Remove(Some(long.clone()), vec![short()])],
                ),
                (
                    "graph of a row",
                    vec![Change::Add(
                        None,
                        vec![Row {
                            graph: Some(long.clone()),
                            ..short()
                        }],
                    )],
                ),
                (
                    "subject",
                    vec![Change::Add(
                        None,
                        vec![row(
                            format!("<{long}>"),
                            "<http://example.org/p>".into(),
                            "\"v\"".into(),
                        )],
                    )],
                ),
                (
                    "predicate",
                    vec![Change::Add(
                        None,
                        vec![row(
                            "<http://example.org/s>".into(),
                            format!("<{long}>"),
                            "\"v\"".into(),
                        )],
                    )],
                ),
                (
                    "object",
                    vec![Change::Remove(
                        None,
                        vec![row(
                            "<http://example.org/s>".into(),
                            "<http://example.org/p>".into(),
                            format!("<{long}>"),
                        )],
                    )],
                ),
                (
                    "datatype",
                    vec![Change::Add(
                        None,
                        vec![row(
                            "<http://example.org/s>".into(),
                            "<http://example.org/p>".into(),
                            format!("\"a \\\"^^<x> quote\"^^<{long}>"),
                        )],
                    )],
                ),
                (
                    "blank node",
                    vec![Change::Add(
                        None,
                        vec![row(
                            format!("_:{}", "b".repeat(size)),
                            "<http://example.org/p>".into(),
                            "\"v\"".into(),
                        )],
                    )],
                ),
                (
                    "blank node object",
                    vec![Change::Add(
                        None,
                        vec![row(
                            "<http://example.org/s>".into(),
                            "<http://example.org/p>".into(),
                            format!("_:{}", "b".repeat(size)),
                        )],
                    )],
                ),
                (
                    "after a short change",
                    vec![
                        Change::Add(None, vec![short()]),
                        Change::Create(long.clone()),
                    ],
                ),
            ];
            for (what, batch) in batches {
                let said = too_long(&batch, most);
                assert_eq!(said.is_some(), refused, "{what}, {size} bytes: {said:?}");
                if let Some(said) = said {
                    assert!(
                        said.starts_with(IRI_TOO_LONG) || said.starts_with(LABEL_TOO_LONG),
                        "{said}"
                    );
                    assert!(
                        said.contains(&format!("{size} bytes"))
                            && !said.contains("http://example.org/"),
                        "{said}"
                    );
                }
            }
        }
        // a long literal, with or without a language, is not an IRI
        let text = format!("\"{}\"", "x".repeat(10 * most));
        for object in [
            text.clone(),
            format!("{text}@fr"),
            format!("{text}^^<http://www.w3.org/2001/XMLSchema#string>"),
        ] {
            assert_eq!(
                too_long(
                    &[Change::Add(
                        None,
                        vec![row(
                            "<http://example.org/s>".into(),
                            "<http://example.org/p>".into(),
                            object.clone()
                        )]
                    )],
                    most
                ),
                None,
                "{object}"
            );
        }
        // UTF-8 bytes, not characters: 15 "€" make 45 bytes, 16 make 48
        let euros = |n: usize| format!("http://example.org/{}", "€".repeat(n));
        assert_eq!(euros(15).len(), 64);
        assert_eq!(too_long(&[Change::Create(euros(15))], most), None);
        assert!(
            too_long(&[Change::Create(euros(16))], most)
                .unwrap()
                .starts_with("IRI too long: 67 bytes, the ceiling is 64")
        );
        // this process's default ceiling is GreyCat's
        assert_eq!(iri_max(), IRI_MAX_DEFAULT);
        assert_eq!(IRI_MAX_DEFAULT, 4096);
    }

    /// A language tag of more than `LANG_MAX` bytes refuses the whole batch, whatever the IRI ceiling; at 64 bytes, the
    /// batch goes. The RFC 5646 grammar allows 600 private subtags (5,404 bytes).
    #[test]
    fn a_language_tag_over_64_bytes_refuses_the_batch() {
        let row = |object: String| Row {
            graph: None,
            subject: "<http://example.org/s>".into(),
            predicate: "<http://example.org/p>".into(),
            object,
        };
        let tag = |size: usize| {
            format!("en-x-{}", "abcdefgh-".repeat(10))[..size]
                .trim_end_matches('-')
                .to_owned()
        };
        assert_eq!(tag(64).len(), 64);
        let long = format!("en-x-{}", "a".repeat(60));
        assert_eq!(long.len(), 65);
        for most in [256, IRI_MAX_DEFAULT, 16_384] {
            let said = too_long(
                &[Change::Add(None, vec![row(format!("\"v\"@{long}"))])],
                most,
            )
            .expect("refused");
            assert_eq!(
                said,
                format!("{LANG_TOO_LONG}65 bytes, the ceiling is {LANG_MAX}: nothing was sent")
            );
            assert_eq!(
                too_long(
                    &[Change::Add(
                        None,
                        vec![row(format!("\"a \\\"@x\"@{}", tag(64)))]
                    )],
                    most
                ),
                None
            );
        }
        // a text that ends in `"@…` without a language is not taken for a tag
        assert_eq!(
            too_long(
                &[Change::Add(
                    None,
                    vec![row(format!("\"{}\"@fr", "\\\"@".repeat(100)))]
                )],
                256
            ),
            None
        );
    }

    /// The ceiling holds within a page: a whole page does not get past a ceiling of one triple.
    #[test]
    fn the_ceiling_on_rows_holds_inside_one_page() {
        let memory = sample();
        let everything = Pattern {
            graph: GraphFilter::Any,
            subject: None,
            predicate: None,
            object: None,
        };
        let capped = Counted::new(
            &memory,
            false,
            Limits {
                deadline: None,
                calls_max: 0,
                rows_max: 1,
            },
        );
        let refused = capped.page(&everything, None, 1000).unwrap_err();
        assert!(refused.0.starts_with(TOO_MUCH), "{}", refused.0);
        // under the ceiling, or exactly at it, the page passes
        let wide = Counted::new(
            &memory,
            false,
            Limits {
                deadline: None,
                calls_max: 0,
                rows_max: 1000,
            },
        );
        let read = wide.page(&everything, None, 1000).unwrap().0.len() as u64;
        assert!(read > 1);
        let exact = Counted::new(
            &memory,
            false,
            Limits {
                deadline: None,
                calls_max: 0,
                rows_max: read,
            },
        );
        assert_eq!(
            exact.page(&everything, None, 1000).unwrap().0.len() as u64,
            read
        );
    }

    /// The word search function calls GreyCat outside the source: these calls have their own ceiling.
    #[test]
    fn calls_made_outside_the_source_have_their_own_ceiling() {
        // no ceiling: everything passes, and the number of calls is returned
        let (made, counted, over) = under_budget(0, || (0..50).filter(|_| extra_call()).count());
        assert_eq!((made, counted, over), (50, 50, false));
        // a ceiling of 3: the fourth call does not go, and the request is marked
        let (made, counted, over) = under_budget(3, || (0..10).filter(|_| extra_call()).count());
        assert_eq!((made, counted, over), (3, 3, true));
        // past the maximum duration, no more calls
        let late = Instant::now() - std::time::Duration::from_secs(1);
        let (made, _, over) = under_deadline(Some(late), || {
            under_budget(0, || (0..5).filter(|_| extra_call()).count())
        });
        assert_eq!((made, over), (0, true));
        // outside any request, nothing is held back
        assert!(extra_call());
    }

    use super::*;

    fn sample() -> Memory {
        Memory::new(&[
            (None, "<e:a>", "<e:p>", "\"1\""),
            (None, "<e:a>", "<e:q>", "<e:b>"),
            (Some("e:g"), "<e:b>", "<e:p>", "\"2\""),
        ])
    }

    fn pattern(graph: GraphFilter, s: Option<&str>, p: Option<&str>) -> Pattern {
        Pattern {
            graph,
            subject: s.map(str::to_owned),
            predicate: p.map(str::to_owned),
            object: None,
        }
    }

    /// A source that can only look up: the default existence check, one exact lookup per triple.
    struct PagesOnly<'a>(&'a Memory);

    impl Source for PagesOnly<'_> {
        fn page(
            &self,
            pattern: &Pattern,
            cursor: Option<&str>,
            limit: u64,
        ) -> Result<Page, SourceError> {
            self.0.page(pattern, cursor, limit)
        }
        fn graphs(&self) -> Result<Vec<String>, SourceError> {
            self.0.graphs()
        }
        fn loose_graphs(&self) -> Result<Vec<Option<String>>, SourceError> {
            self.0.loose_graphs()
        }
    }

    fn triple(graph: Option<&str>, s: &str, p: &str, o: &str) -> Row {
        Row {
            graph: graph.map(str::to_owned),
            subject: s.into(),
            predicate: p.into(),
            object: o.into(),
        }
    }

    fn asked() -> Vec<Row> {
        vec![
            triple(None, "<e:a>", "<e:p>", "\"1\""),
            triple(None, "<e:a>", "<e:p>", "\"2\""),
            triple(Some("e:g"), "<e:b>", "<e:p>", "\"2\""),
            triple(None, "<e:b>", "<e:p>", "\"2\""),
            triple(None, "<e:a>", "<e:q>", "<e:b>"),
            triple(Some("e:h"), "<e:a>", "<e:q>", "<e:b>"),
        ]
    }

    /// By default, existence is the exact lookup of each triple, one call per triple: the batch answer of the in-memory
    /// source (and of GreyCat, `sparql_api::triples_held`) says the same. Under a counter, a batch is one call, and each
    /// held triple one triple read.
    #[test]
    fn the_existence_of_a_batch_is_what_the_exact_search_of_each_triple_says() {
        let m = sample();
        let expected = vec![true, false, true, false, true, false];
        assert_eq!(m.held(&asked()).unwrap(), expected);
        let only = PagesOnly(&m);
        let pages = Counted::new(&only, false, Limits::default());
        assert_eq!(
            asked()
                .iter()
                .map(|row| pages
                    .page(&Pattern::exact(row), None, 1)
                    .map(|page| !page.0.is_empty()))
                .collect::<Result<Vec<_>, _>>()
                .unwrap(),
            expected
        );
        assert_eq!(pages.totals(), (6, 3));
        assert_eq!(PagesOnly(&m).held(&asked()).unwrap(), expected);
        let batch = Counted::new(&m, false, Limits::default());
        assert_eq!(batch.held(&asked()).unwrap(), expected);
        assert_eq!(batch.totals(), (1, 3));
    }

    /// Under a token's rights, a triple of a closed graph or of a hidden predicate is not held, as its exact lookup would
    /// not find it, and the source is not asked about it: the bridge's count sees only the others. Word search refused
    /// by a token is refused for existence checks too.
    #[test]
    fn the_existence_under_the_rights_of_a_token_is_what_its_holder_may_see() {
        use crate::tokens::Grant;
        let m = sample();
        let grant = Grant {
            closed_graphs: vec!["e:g".into()],
            hidden_predicates: vec!["<e:q>".into()],
            ..Grant::default()
        };
        let below = Counted::new(&m, false, Limits::default());
        let restricted = Restricted::new(&below, &grant);
        let by_page: Vec<bool> = asked()
            .iter()
            .map(|row| {
                !restricted
                    .page(&Pattern::exact(row), None, 1)
                    .unwrap()
                    .0
                    .is_empty()
            })
            .collect();
        assert_eq!(by_page, vec![true, false, false, false, false, false]);
        let before = below.totals();
        assert_eq!(restricted.held(&asked()).unwrap(), by_page);
        // one call, for the three visible triples; one held triple read
        assert_eq!(
            (below.totals().0 - before.0, below.totals().1 - before.1),
            (1, 1)
        );
        // nothing visible: no call
        let closed: Vec<Row> = asked()
            .into_iter()
            .filter(|row| row.graph.is_some() || row.predicate == "<e:q>")
            .collect();
        let before = below.totals();
        assert_eq!(restricted.held(&closed).unwrap(), vec![false; closed.len()]);
        assert_eq!(below.totals(), before);
        let words = vec![triple(None, "<e:a>", WORDS_PREDICATE, "\"x\"")];
        let refused = NoWords { inner: &m }.held(&words).unwrap_err();
        assert!(refused.0.starts_with(DENIED), "{}", refused.0);
        assert!(NoWords { inner: &m }.held(&asked()).unwrap()[0]);
    }

    #[test]
    fn a_pattern_is_answered_in_its_graph_only() {
        let m = sample();
        assert_eq!(
            m.page(&pattern(GraphFilter::Default, None, None), None, 10)
                .unwrap()
                .0
                .len(),
            2
        );
        assert_eq!(
            m.page(&pattern(GraphFilter::Any, None, None), None, 10)
                .unwrap()
                .0
                .len(),
            3
        );
        assert_eq!(
            m.page(
                &pattern(GraphFilter::Named("e:g".into()), None, Some("<e:p>")),
                None,
                10
            )
            .unwrap()
            .0
            .len(),
            1
        );
        assert_eq!(
            m.page(
                &pattern(GraphFilter::Named("e:h".into()), None, None),
                None,
                10
            )
            .unwrap()
            .0
            .len(),
            0
        );
        assert_eq!(
            m.page(
                &pattern(GraphFilter::Default, Some("<e:a>"), Some("<e:q>")),
                None,
                10
            )
            .unwrap()
            .0[0]
                .object,
            "<e:b>"
        );
    }

    #[test]
    fn a_counted_source_counts_its_calls_and_rows() {
        let m = sample();
        let counted = Counted::new(&m, false, Limits::default());
        let all = pattern(GraphFilter::Any, None, None);
        let (_, next) = counted.page(&all, None, 2).unwrap();
        counted.page(&all, next.as_deref(), 2).unwrap();
        counted.graphs().unwrap();
        assert_eq!(counted.totals(), (3, 3));
    }

    #[test]
    fn pages_follow_each_other_until_the_end() {
        let m = sample();
        let all = pattern(GraphFilter::Default, None, None);
        let (first, next) = m.page(&all, None, 1).unwrap();
        assert_eq!((first.len(), next.as_deref()), (1, Some("1")));
        let (second, next) = m.page(&all, next.as_deref(), 1).unwrap();
        assert_eq!((second.len(), next), (1, None));
        assert!(m.page(&all, Some("x"), 1).is_err());
        assert_eq!(m.graphs().unwrap(), vec!["e:g".to_owned()]);
    }
}
