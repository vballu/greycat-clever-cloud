//! GreyCat as a triple source: each simple lookup is a call to `sparql_api::scan`, read page by page with the
//! cursor GreyCat returns.
//!
//! A GreyCat graph is called `default`, or carries an IRI between angle brackets.
//! The bridge reads with a read-only GreyCat account. If it is open for writing, it writes with a second account,
//! in a single call to `load_api::apply_within`: one batch of changes, one transaction, counted by GreyCat against
//! the maximum the bridge passes to it.
//! A session is opened again once if GreyCat refuses it.

use crate::source::{Change, Dataset, GraphFilter, Page, Pattern, Row, Source, SourceError};
use serde_json::{Value, json};
use std::sync::Mutex;
use std::time::Duration;

const DEFAULT_GRAPH: &str = "default";

/// What the bridge adds to the failure of a call that never left for GreyCat (see `call_raw`).
pub const NOT_SENT: &str = "the call never left for GreyCat, nothing of it was applied";
/// A call refused twice with 401: GreyCat refuses the bridge's account, before handling the call.
const BRIDGE_REFUSED: &str = "GreyCat refuses the bridge's account";
/// What the bridge adds to a GreyCat failure whose detail it keeps for its log (see `failed`).
pub const IN_THE_LOG: &str = "(the detail is in the bridge's log)";

/// The same failed call to GreyCat is logged at most once per this interval: while GreyCat is down, the health check
/// and every request would otherwise write the same line several times a second.
const FAILURE_QUIET: Duration = Duration::from_secs(60);

/// The failures logged recently, each quieted on its own (see `ops::Quiet`).
static FAILURES: Mutex<crate::ops::Quiet> = Mutex::new(crate::ops::Quiet::new(FAILURE_QUIET));

/// The log line for the failure `what` at instant `now`, or nothing if the same failure was logged less than
/// `FAILURE_QUIET` ago. A line written after repeats says how many were not logged. Failures that alternate are each
/// quieted.
fn quieted(
    failures: &mut crate::ops::Quiet,
    what: &str,
    now: std::time::Instant,
) -> Option<String> {
    failures
        .line(what, now)
        .map(|line| format!("call to GreyCat failed: {line}"))
}

/// A call that could not leave: the connection did not open (refused, host not found, unreadable address, connection
/// timeout).
fn never_left(e: &ureq::Error) -> bool {
    match e {
        ureq::Error::ConnectionFailed | ureq::Error::HostNotFound | ureq::Error::BadUri(_) => true,
        ureq::Error::Timeout(ureq::Timeout::Connect | ureq::Timeout::Resolve) => true,
        ureq::Error::Io(io) => matches!(
            io.kind(),
            std::io::ErrorKind::ConnectionRefused | std::io::ErrorKind::AddrNotAvailable
        ),
        _ => false,
    }
}

/// A connection cut during a call, before any response: an input/output error (`Error::Io`), other
/// than a connection that never opened.
fn cut_before_answer(e: &ureq::Error) -> bool {
    matches!(e, ureq::Error::Io(_)) && !never_left(e)
}

/// A GreyCat account and its session.
pub struct Account {
    user: String,
    password: String,
    token: Mutex<Option<String>>,
}

impl Account {
    pub fn new(user: &str, password: &str) -> Self {
        Self {
            user: user.to_owned(),
            password: password.to_owned(),
            token: Mutex::new(None),
        }
    }
}

pub struct GreyCat {
    url: String,
    reader: Account,
    /// The account that writes; `None`: the bridge only reads.
    writer: Option<Account>,
    /// Reads: connections kept open from one call to the next.
    agent: ureq::Agent,
    /// Writes, logins, and the replays of a read and of a call refused with 401: a new connection for each call, never
    /// a kept one.
    fresh: ureq::Agent,
    /// The maximum duration of a call, when the request has no nearer deadline.
    call_time: Duration,
    /// The maximum size of a GreyCat response, in bytes.
    answer_most: u64,
}

fn graph_argument(graph: &Option<String>) -> String {
    graph
        .as_ref()
        .map_or_else(|| DEFAULT_GRAPH.to_owned(), |iri| format!("<{iri}>"))
}

#[cfg(test)]
fn lines(rows: &[Row]) -> String {
    rows.iter()
        .map(|r| format!("{} {} {} .", r.subject, r.predicate, r.object))
        .collect::<Vec<_>>()
        .join("\n")
}

/// A GreyCat response of this size at most takes nothing from the bridge's memory budget.
const SMALL_ANSWER: u64 = 64 << 10;

/// The arguments of a call, written in JSON.
fn payload_of(arguments: &Value) -> Result<Vec<u8>, SourceError> {
    serde_json::to_vec(arguments)
        .map_err(|e| SourceError(format!("cannot write the arguments: {e}")))
}

/// Writes a text into a JSON string that is already open, without its quotes.
fn push_escaped(out: &mut Vec<u8>, text: &str) {
    for byte in text.bytes() {
        match byte {
            b'"' => out.extend_from_slice(b"\\\""),
            b'\\' => out.extend_from_slice(b"\\\\"),
            b'\n' => out.extend_from_slice(b"\\n"),
            b'\r' => out.extend_from_slice(b"\\r"),
            b'\t' => out.extend_from_slice(b"\\t"),
            0..=0x1f => out.extend_from_slice(format!("\\u{byte:04x}").as_bytes()),
            _ => out.push(byte),
        }
    }
}

/// The body of the call to `load_api::apply_within` for a batch of changes: the same three lists as
/// `apply_arguments`, written in JSON straight from the triples, then the write's deadline, in milliseconds from the
/// call's arrival (0: none; see `isolate::sending`), then the most bytes of triples the call may write or remove
/// (`most`): GreyCat counts it itself and refuses the whole call beyond it.
///
/// Writing a document holds only its triples and this body, written once into a buffer of the right size. The whole
/// text of the triples, a JSON value carrying it and its copy would take 6.8 times the size of the document.
pub fn apply_payload(changes: &[Change], within_ms: u64, most: u64) -> Vec<u8> {
    fn rows_of(change: &Change) -> &[Row] {
        match change {
            Change::Remove(_, rows) | Change::Add(_, rows) => rows,
            _ => &[],
        }
    }
    // the size of the lines, plus a sixteenth for the characters to escape
    let lines: usize = changes
        .iter()
        .flat_map(rows_of)
        .map(|row| row.subject.len() + row.predicate.len() + row.object.len() + 6)
        .sum();
    // the end: the deadline and the maximum allowed, twenty digits each at most
    let mut out = Vec::with_capacity(lines + lines / 16 + changes.len() * 64 + 48);
    let (mut kinds, mut graphs) = (Vec::new(), Vec::new());
    for change in changes {
        let (kind, graph) = match change {
            Change::Create(g) => ("create", format!("<{g}>")),
            Change::Clear(g) => ("clear", graph_argument(g)),
            Change::Drop(g) => ("drop", graph_argument(g)),
            Change::Remove(g, _) => ("remove", graph_argument(g)),
            Change::Add(g, _) => ("add", graph_argument(g)),
        };
        kinds.push(kind);
        graphs.push(graph);
    }
    out.push(b'[');
    out.extend_from_slice(json!(kinds).to_string().as_bytes());
    out.push(b',');
    out.extend_from_slice(json!(graphs).to_string().as_bytes());
    out.extend_from_slice(b",[");
    for (number, change) in changes.iter().enumerate() {
        if number > 0 {
            out.push(b',');
        }
        out.push(b'"');
        for (line, row) in rows_of(change).iter().enumerate() {
            if line > 0 {
                out.extend_from_slice(b"\\n");
            }
            for (part, end) in [
                (&row.subject, " "),
                (&row.predicate, " "),
                (&row.object, " ."),
            ] {
                push_escaped(&mut out, part);
                out.extend_from_slice(end.as_bytes());
            }
        }
        out.push(b'"');
    }
    out.extend_from_slice(format!("],{within_ms},{most}]").as_bytes());
    out
}

/// The text of a GreyCat response that is a JSON string, taken from its bytes in place: the quotes are removed and
/// the escapes undone in the same buffer, without a copy. Nothing if it is not a JSON string.
///
/// An unescaped sequence is never longer than its escaped form: the write position never passes the read position.
pub fn text_in_place(mut content: Vec<u8>) -> Option<String> {
    let last = content
        .iter()
        .rposition(|byte| !byte.is_ascii_whitespace())?;
    let first = content
        .iter()
        .position(|byte| !byte.is_ascii_whitespace())?;
    if first >= last || content[first] != b'"' || content[last] != b'"' {
        return None;
    }
    let hex4 = |content: &[u8], at: usize| -> Option<u32> {
        u32::from_str_radix(std::str::from_utf8(content.get(at..at + 4)?).ok()?, 16).ok()
    };
    let (mut read, mut write) = (first + 1, 0);
    while read < last {
        let byte = content[read];
        if byte == b'"' || byte < 0x20 {
            return None;
        }
        if byte != b'\\' {
            content[write] = byte;
            (read, write) = (read + 1, write + 1);
            continue;
        }
        let escaped = *content.get(read + 1).filter(|_| read + 1 < last)?;
        read += 2;
        let plain = match escaped {
            b'"' | b'\\' | b'/' => escaped,
            b'n' => b'\n',
            b'r' => b'\r',
            b't' => b'\t',
            b'b' => 0x08,
            b'f' => 0x0c,
            b'u' => {
                let mut code = hex4(&content, read).filter(|_| read + 4 <= last)?;
                read += 4;
                if (0xd800..0xdc00).contains(&code) {
                    // a high surrogate: the low surrogate follows, escaped as well
                    if content.get(read..read + 2) != Some(b"\\u".as_slice()) || read + 6 > last {
                        return None;
                    }
                    let low =
                        hex4(&content, read + 2).filter(|low| (0xdc00..0xe000).contains(low))?;
                    read += 6;
                    code = 0x10000 + ((code - 0xd800) << 10) + (low - 0xdc00);
                }
                let mut buffer = [0u8; 4];
                let written = char::from_u32(code)?.encode_utf8(&mut buffer).len();
                content[write..write + written].copy_from_slice(&buffer[..written]);
                write += written;
                continue;
            }
            _ => return None,
        };
        content[write] = plain;
        write += 1;
    }
    content.truncate(write);
    String::from_utf8(content).ok()
}

/// The arguments of `load_api::apply_within` for a batch of changes: three lists of the same length, the deadline
/// and the maximum allowed.
#[cfg(test)]
pub fn apply_arguments(changes: &[Change], within_ms: u64, most: u64) -> Value {
    let (mut kinds, mut graphs, mut texts) = (Vec::new(), Vec::new(), Vec::new());
    for change in changes {
        let (kind, graph, text) = match change {
            Change::Create(g) => ("create", format!("<{g}>"), String::new()),
            Change::Clear(g) => ("clear", graph_argument(g), String::new()),
            Change::Drop(g) => ("drop", graph_argument(g), String::new()),
            Change::Remove(g, rows) => ("remove", graph_argument(g), lines(rows)),
            Change::Add(g, rows) => ("add", graph_argument(g), lines(rows)),
        };
        kinds.push(kind);
        graphs.push(graph);
        texts.push(text);
    }
    json!([kinds, graphs, texts, within_ms, most])
}

/// The arguments of `sparql_api::scan` for a lookup.
pub fn scan_arguments(pattern: &Pattern, cursor: Option<&str>, limit: u64) -> Value {
    let graph = match &pattern.graph {
        GraphFilter::Default => json!(DEFAULT_GRAPH),
        GraphFilter::Named(iri) => json!(format!("<{iri}>")),
        GraphFilter::Any => Value::Null,
    };
    json!([
        graph,
        pattern.subject,
        pattern.predicate,
        pattern.object,
        cursor,
        limit
    ])
}

/// The arguments of `sparql_api::triples_held` for a batch of triples: four lists of the same length, the graph written
/// as for `scan` (`default`, or the IRI between angle brackets).
pub fn held_arguments(rows: &[Row]) -> Value {
    let column = |term: fn(&Row) -> &String| rows.iter().map(term).collect::<Vec<_>>();
    let graphs: Vec<String> = rows.iter().map(|row| graph_argument(&row.graph)).collect();
    json!([
        graphs,
        column(|row| &row.subject),
        column(|row| &row.predicate),
        column(|row| &row.object)
    ])
}

/// The answer of `sparql_api::triples_held`: one true or false value per triple asked, no more, no less. Any other
/// response is an error: a triple without a response must never pass for held, nor for absent.
pub fn held_of(answer: &Value, asked: usize) -> Result<Vec<bool>, SourceError> {
    let unexpected = || {
        SourceError(format!(
            "unexpected response from sparql_api::triples_held: {}",
            answer.to_string().chars().take(200).collect::<String>()
        ))
    };
    let list = answer
        .as_array()
        .filter(|list| list.len() == asked)
        .ok_or_else(unexpected)?;
    list.iter()
        .map(|held| held.as_bool().ok_or_else(unexpected))
        .collect()
}

/// The name of a GreyCat graph as the bridge sees it: `None` for the default graph, otherwise the IRI without angle
/// brackets.
pub fn graph_name(name: &str) -> Result<Option<String>, SourceError> {
    if name == DEFAULT_GRAPH {
        return Ok(None);
    }
    name.strip_prefix('<')
        .and_then(|n| n.strip_suffix('>'))
        .map(|iri| Some(iri.to_owned()))
        .ok_or_else(|| SourceError(format!("unexpected graph name returned by GreyCat: {name}")))
}

/// The list of revoked tokens returned by `revocation_api::taken_back`. An identifier that is not a string refuses the
/// whole list: skipping it would let the token it revokes pass. Once refused, the previous list stays in place
/// (`Tokens::refresh`), and the log records it. The message names the rank of the identifier in the list, never its
/// value, as `tokens.rs` does.
pub fn revoked_of(answer: &Value) -> Result<Vec<String>, SourceError> {
    let list = answer
        .as_array()
        .ok_or_else(|| SourceError("unexpected list of revoked tokens".into()))?;
    list.iter()
        .enumerate()
        .map(|(rank, id)| {
            id.as_str().map(str::to_owned).ok_or_else(|| {
                SourceError(format!(
                    "unexpected list of revoked tokens: identifier number {} is not a string",
                    rank + 1
                ))
            })
        })
        .collect()
}

/// What the client learns from a GreyCat refusal: its message, without the call stack (module, function, line) GreyCat
/// attaches to it. A refusal that is not JSON is returned cut at 300 characters.
pub fn refusal_of(detail: &str) -> String {
    match serde_json::from_str::<Value>(detail)
        .ok()
        .and_then(|refused| refused["message"].as_str().map(str::to_owned))
    {
        Some(message) => message.chars().take(600).collect(),
        None => detail.chars().take(300).collect(),
    }
}

/// Whether a refusal's body is one GreyCat writes itself: a JSON object with a text `message`.
fn greycat_refusal(detail: &str) -> bool {
    serde_json::from_str::<Value>(detail).is_ok_and(|refused| refused["message"].is_string())
}

/// What GreyCat 8.4.666 answers to the leftover of a call it refused before reading its body (401 for a refused
/// session, answered as soon as the headers are read, on a connection kept open): it reads the body that arrives
/// afterwards as the start of the next request, and answers 400 with no body (`HTTP/1.0 400 Bad Request`,
/// `Content-Length: 0`, `Connection: close`). The headers of a call with a refused session, then its body, then a
/// login, sent on one connection: the login receives this 400. The whole request sent at once receives
/// the 401, then the login its session. GreyCat writes a JSON `message` in each 400 of its own, so a 400 with no body
/// on a kept connection is never the answer to the call just sent: a read is replayed once on a new connection.
const LEFTOVER_ANSWER: u16 = 400;

/// The most of a refused login's body that the bridge reads: GreyCat's refusal is a short JSON object.
const LOGIN_REFUSAL_READ: u64 = 4096;
/// The most characters of GreyCat's message that a refused login writes to the log.
const LOGIN_REFUSAL_SHOWN: usize = 200;

/// The length of a stretch of a password that, found in a refusal's text, withholds the message: a password written
/// in a form the masks do not know (another escape, a single character changed) still shows such a stretch.
const PASSWORD_STRETCH: usize = 8;
/// What takes a password's place in a refusal's text. It has no letters: a word such as `<password>` would itself
/// withhold the message when a password holds that word.
const MASK: &str = "<***>";

/// The log line of a refused login: the account's name, the status, and GreyCat's `message` (or the start of its body),
/// at most `LOGIN_REFUSAL_SHOWN` characters. `passwords` are the bridge's passwords, both accounts: GreyCat 8.4.666's
/// message ("login rejected") carries none, and the line masks them anyway, before the cut. Each one is masked as it is
/// and in its JSON form in the body read, then as it is in the decoded message, by a marker without letters
/// (`MASK`). The line keeps the status only and says "message withheld" when the decoded message holds a backslash
/// or any character outside printable ASCII (an escape the masks may not know), or still holds a stretch of one of
/// the passwords.
///
/// Limits: another secret that GreyCat's text might quote (the root token, a session) is not recognised. The cut to
/// `LOGIN_REFUSAL_SHOWN` characters only bounds it. A password made of common words can withhold a message that
/// holds one of them.
///
/// `said` is `None` when the body could not be read or exceeds `LOGIN_REFUSAL_READ`.
fn login_refusal(user: &str, passwords: &[&str], status: u16, said: Option<&str>) -> String {
    let head = format!("GreyCat login refused for the account {user} (HTTP {status})");
    let Some(said) = said else {
        return format!("{head}, its body could not be read");
    };
    // GreyCat's answer to the leftover of a refused call, when a login receives it (`LEFTOVER_ANSWER`)
    if said.trim().is_empty() {
        return format!("{head}, with an empty body: not GreyCat's refusal of a password");
    }
    let passwords: Vec<&str> = passwords
        .iter()
        .copied()
        .filter(|p| !p.is_empty())
        .collect();
    let mut masked = said.to_owned();
    for password in &passwords {
        masked = masked.replace(password, MASK);
        // the form a JSON text carries: `"` and `\` escaped, control characters as `\uXXXX`
        let quoted = serde_json::to_string(password).unwrap_or_default();
        if let Some(escaped) = quoted.strip_prefix('"').and_then(|q| q.strip_suffix('"')) {
            masked = masked.replace(escaped, MASK);
        }
    }
    let mut message = refusal_of(&masked);
    for password in &passwords {
        message = message.replace(password, MASK);
    }
    let unusual = |c: char| c == '\\' || !(' '..='~').contains(&c);
    if message.chars().any(unusual)
        || passwords
            .iter()
            .any(|password| recognisable(&message, password))
    {
        return format!("{head}: message withheld");
    }
    let shown: String = message.chars().take(LOGIN_REFUSAL_SHOWN).collect();
    format!("{head}: {shown}")
}

/// Whether `text` holds a stretch of `password` of `PASSWORD_STRETCH` characters, or the whole of a shorter one.
fn recognisable(text: &str, password: &str) -> bool {
    let characters: Vec<char> = password.chars().collect();
    let size = characters.len().min(PASSWORD_STRETCH);
    size > 0
        && characters
            .windows(size)
            .any(|stretch| text.contains(&stretch.iter().collect::<String>()))
}

/// The one rule for a call that GreyCat answers with an error (the 401 is handled before it): "nothing written" only
/// for what GreyCat itself answers before it commits, in the forms GreyCat 8.4.666 gives. The rule reads the
/// status and the body only, never the content type.
/// - 400 with a JSON `message`: a `throw` in the GCL code, or a native write conflict ("incompatible fusion", "fusion
///   error"), which GreyCat answers 400 with an empty `stack` (tools/test_integration_native_conflict.py checks it).
/// - 403 or 404 with an empty body (GreyCat 8.4.666 gives no content type): a call GreyCat refuses before running it (a
///   permission the account lacks, an unknown function or module). A body that could not be read is not empty.
/// - 503 with `{"message":"timeout","stack":[…]}`: GreyCat's own deadline (`GREYCAT_REQUEST_TTL`), which rolls the
///   transaction back (tools/test_integration_native_timeout.py checks it, on an update of one operation; an update
///   of several is taken to be rolled back whole too, as one call is one transaction, which no test checks).
///
/// Anything else, a relay's 408 or 499, a 5xx without that form, a 400 in HTML, leaves what GreyCat did unknown: the
/// write may have gone through, and the whole reservation stays counted. Its body reaches the log only, for a read as
/// for a write. Known gap: a relay that passed the call on, then answers in one of these forms (a 400 with a JSON
/// `message`, an empty 403 or 404, a 503 of that exact form), counts as nothing written. The same rule is written
/// in docs/operations.md, "The safety net against disk exhaustion".
fn refused_before_commit(status: u16, detail: &str) -> bool {
    let answer = serde_json::from_str::<Value>(detail).ok();
    let message = answer
        .as_ref()
        .and_then(|refused| refused["message"].as_str());
    match status {
        400 => message.is_some(),
        403 | 404 => detail.is_empty(),
        503 => {
            message == Some("timeout") && answer.is_some_and(|refused| refused["stack"].is_array())
        }
        _ => false,
    }
}

/// The response of `sparql_api::scan`, as a page of triples.
pub fn page_of(answer: &Value) -> Result<Page, SourceError> {
    let unexpected = || {
        SourceError(format!(
            "unexpected response from GreyCat: {}",
            answer.to_string().chars().take(200).collect::<String>()
        ))
    };
    let field =
        |row: &Value, key: &str| row[key].as_str().map(str::to_owned).ok_or_else(unexpected);
    let rows = answer["rows"].as_array().ok_or_else(unexpected)?;
    let mut found = Vec::with_capacity(rows.len());
    for row in rows {
        found.push(Row {
            graph: graph_name(&field(row, "g")?)?,
            subject: field(row, "s")?,
            predicate: field(row, "p")?,
            object: field(row, "o")?,
        });
    }
    Ok((found, answer["next"].as_str().map(str::to_owned)))
}

impl GreyCat {
    /// `call_time` is the maximum duration of a call: beyond it, the call is abandoned and the request fails.
    pub fn new(url: &str, reader: Account, writer: Option<Account>, call_time: Duration) -> Self {
        // no proxy read from the environment: GreyCat is called directly
        let config = || {
            ureq::Agent::config_builder()
                .timeout_connect(Some(Duration::from_secs(10)))
                .timeout_global(Some(call_time))
                .proxy(None)
        };
        let agent = config().build().into();
        let fresh = config()
            .max_idle_connections(0)
            .max_idle_connections_per_host(0)
            .build()
            .into();
        Self {
            url: url.trim_end_matches('/').to_owned(),
            reader,
            writer,
            agent,
            fresh,
            call_time,
            answer_most: 256 << 20,
        }
    }

    /// The maximum size of a GreyCat response. Beyond it, reading stops and the call fails.
    pub fn answers_up_to(mut self, most: u64) -> Self {
        self.answer_most = most;
        self
    }

    /// Reads a GreyCat response, never keeping more than the maximum size: a huge response is not loaded whole before
    /// being refused.
    fn read(
        &self,
        answer: ureq::http::Response<ureq::Body>,
        what: &str,
    ) -> Result<Value, SourceError> {
        let (content, _room) = self.content(answer, what)?;
        serde_json::from_slice(&content)
            .map_err(|e| Self::failed(format!("unreadable response from {what}: {e}")))
    }

    /// The bytes of a GreyCat response. Their room is taken from the bridge's budget BEFORE reading, for the announced
    /// size: once, because the response text is taken from these bytes in place (`text_in_place`). Without an
    /// announced size, the room is taken as the response arrives.
    ///
    /// Taken twice, or for the whole ceiling without an announced size, the room would get every response refused
    /// that is larger than half of one client's share, or that has no announced size.
    fn content(
        &self,
        answer: ureq::http::Response<ureq::Body>,
        what: &str,
    ) -> Result<(Vec<u8>, Option<crate::ops::Held>), SourceError> {
        use std::io::Read;
        let too_big = || {
            SourceError(format!(
                "{}: GreyCat's response exceeds {} bytes (BRIDGE_RESPONSE_MAX_MIB). Add LIMIT, or ask for less.",
                crate::source::TOO_MUCH,
                self.answer_most
            ))
        };
        let announced = answer
            .headers()
            .get("Content-Length")
            .and_then(|length| length.to_str().ok()?.trim().parse::<u64>().ok());
        if announced.is_some_and(|length| length > self.answer_most) {
            return Err(too_big());
        }
        // a small response takes nothing from the budget
        let mut room = crate::source::room_for(0)?;
        let mut taken = 0u64;
        if let Some(length) = announced.filter(|length| *length > SMALL_ANSWER) {
            crate::source::more_room(&mut room, length)?;
            taken = length;
        }
        let mut content = Vec::with_capacity(usize::try_from(announced.unwrap_or(0)).unwrap_or(0));
        let mut reader = answer.into_body().into_reader();
        let mut part = vec![0u8; 64 << 10];
        loop {
            let read = match reader.read(&mut part) {
                Ok(0) => break,
                Ok(read) => read,
                Err(e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
                Err(e) => {
                    return Err(Self::failed(format!(
                        "unreadable response from {what}: {e}"
                    )));
                }
            };
            let size = (content.len() + read) as u64;
            if size > self.answer_most {
                return Err(too_big());
            }
            if size > SMALL_ANSWER && size > taken {
                crate::source::more_room(&mut room, size - taken)?;
                taken = size;
            }
            content.extend_from_slice(&part[..read]);
        }
        Ok((content, room))
    }

    /// The current GreyCat sessions of the read account and of the write account, to pass on to a compute process: it
    /// does not have to log in again for each request.
    pub fn sessions(&self) -> (Option<String>, Option<String>) {
        let held = |account: &Account| account.token.lock().ok().and_then(|token| token.clone());
        (held(&self.reader), self.writer.as_ref().and_then(held))
    }

    /// Takes over sessions opened by the bridge. An expired session is renewed at the first refusal, as always.
    pub fn take_sessions(&self, reader: Option<String>, writer: Option<String>) {
        if let (Some(session), Ok(mut token)) = (reader, self.reader.token.lock()) {
            *token = Some(session);
        }
        if let (Some(session), Some(account)) = (writer, &self.writer)
            && let Ok(mut token) = account.token.lock()
        {
            *token = Some(session);
        }
    }

    pub fn writes(&self) -> bool {
        self.writer.is_some()
    }

    /// The size of GreyCat's storage on disk, in bytes: the zone files, including copies GreyCat does not release
    /// (`diagnostic::storage_bytes`, read account). An answer that is not a non-negative integer is an error.
    pub fn stored_bytes(&self) -> Result<u64, SourceError> {
        let answer = self.call(&self.reader, "diagnostic::storage_bytes", &json!([]))?;
        answer.as_u64().ok_or_else(|| {
            Self::failed(format!(
                "unexpected response from diagnostic::storage_bytes: {answer}"
            ))
        })
    }

    /// The GreyCat permissions of the write account (`writer`) or of the read account, as GreyCat states them to that
    /// account (`runtime::Identity::permissions`, open to all); nothing if there is no write account. An answer that is
    /// not a list of texts is an error. See `main::greycat_accounts_checked`.
    pub fn permissions(&self, writer: bool) -> Option<Result<Vec<String>, SourceError>> {
        let account = if writer {
            self.writer.as_ref()?
        } else {
            &self.reader
        };
        Some(
            self.call(account, "runtime::Identity::permissions", &json!([]))
                .and_then(|answer| {
                    let list = answer.as_array().ok_or_else(|| {
                        SourceError(format!(
                            "unexpected permissions: {}",
                            answer.to_string().chars().take(100).collect::<String>()
                        ))
                    })?;
                    list.iter()
                        .map(|name| {
                            name.as_str().map(str::to_owned).ok_or_else(|| {
                                SourceError(format!("unexpected permissions: {name}"))
                            })
                        })
                        .collect()
                }),
        )
    }

    /// A transport error: if the request has reached its maximum duration in the meantime, that is the cause.
    fn failed(what: String) -> SourceError {
        if crate::source::deadline_passed() {
            return SourceError(format!(
                "{}: GreyCat did not answer in time",
                crate::source::TOO_LONG
            ));
        }
        // A transport error names GreyCat's private address, and sometimes the bridge's account: the detail goes to the
        // log, and the client only learns that GreyCat does not answer.
        let line = quieted(
            &mut crate::ops::locked(&FAILURES, "recent GreyCat failures"),
            &what,
            std::time::Instant::now(),
        );
        if let Some(line) = line {
            crate::ops::warn(&line);
        }
        SourceError(format!("{} {IN_THE_LOG}", crate::source::UNREACHABLE))
    }

    fn login(&self, account: &Account) -> Result<String, SourceError> {
        let time = crate::source::time_left(self.call_time)?;
        // Always on a new connection. A login follows a refused session (401), and GreyCat 8.4.666 answers 401 as soon
        // as it has read the headers, keeping the connection open: the body of the refused call, when it arrives
        // after, is read there as the start of the next request, and answered 400 with no body
        // (`LEFTOVER_ANSWER`). On a kept connection, the login could receive that answer instead of its own.
        let sent = self
            .fresh
            .post(&format!("{}/runtime::Identity::login", self.url))
            .config()
            .timeout_global(Some(time))
            // a refused login is a response: its text says why
            .http_status_as_error(false)
            .build()
            .send_json(json!([account.user, account.password]));
        // GreyCat did not answer at all (not started, restarting, network down): nothing was refused
        let mut answer = sent.map_err(|e| {
            Self::failed(format!(
                "GreyCat unreachable while logging in the account {}: {e}",
                account.user
            ))
        })?;
        let status = answer.status().as_u16();
        // A login GreyCat refuses itself (400, {"message":"login rejected"} on GreyCat 8.4.666) states its
        // likely causes to the client, without the account's name: the account is not set up yet (the launcher sets
        // the accounts up once GreyCat answers, at each start), or its password no longer matches (an account logged
        // in to GreyCat can change its own password). GreyCat gives the same answer to both. A refusal without
        // GreyCat's message is not taken for a password: GreyCat did not answer the login properly. The log gets the
        // name and GreyCat's message, never the password (`login_refusal`).
        if matches!(status, 400 | 401 | 403) {
            let said = answer
                .body_mut()
                .with_config()
                .limit(LOGIN_REFUSAL_READ)
                .read_to_string()
                .ok();
            let mut passwords = vec![self.reader.password.as_str()];
            passwords.extend(self.writer.as_ref().map(|writer| writer.password.as_str()));
            crate::ops::warn(&login_refusal(
                &account.user,
                &passwords,
                status,
                said.as_deref(),
            ));
            if !said.as_deref().is_some_and(greycat_refusal) {
                return Err(SourceError(format!(
                    "{} {IN_THE_LOG}",
                    crate::source::UNREACHABLE
                )));
            }
            let (which, setting) = if std::ptr::eq(account, &self.reader) {
                ("read", "GREYCAT_PASSWORD")
            } else {
                ("write", "GREYCAT_WRITE_PASSWORD")
            };
            return Err(SourceError(format!(
                "{} for {which}s: the {which} account is not set up in GreyCat yet (GET /ready on GreyCat answers \
                 404 until it is), or its password no longer matches ({setting}). The detail is in the bridge's log",
                crate::source::ACCOUNT_REFUSED
            )));
        }
        if status >= 400 {
            return Err(Self::failed(format!(
                "GreyCat unreachable while logging in the account {}: http status: {status}",
                account.user
            )));
        }
        let token = self.read(answer, "the login")?;
        token
            .as_str()
            .map(str::to_owned)
            .ok_or_else(|| SourceError("unexpected session token returned by GreyCat".into()))
    }

    /// The account's session token. `stale` is a token GreyCat has just refused: if it is still the one the bridge
    /// holds, a new login is made; if another thread has already replaced it, the new one is returned without logging
    /// in again. The lock is not held during the login: a slow GreyCat does not make the threads queue.
    fn token(&self, account: &Account, stale: Option<&str>) -> Result<String, SourceError> {
        let unusable = |_| SourceError("unusable GreyCat session".into());
        {
            let held = account.token.lock().map_err(unusable)?;
            if let Some(current) = held.as_deref()
                && stale != Some(current)
            {
                return Ok(current.to_owned());
            }
        }
        let fresh = self.login(account)?;
        *account.token.lock().map_err(unusable)? = Some(fresh.clone());
        Ok(fresh)
    }

    /// Calls an exposed GreyCat function that returns a text, and returns that text.
    fn call_text(
        &self,
        account: &Account,
        function: &str,
        arguments: &Value,
    ) -> Result<String, SourceError> {
        let (content, room) = self.call_raw(account, function, &payload_of(arguments)?, false)?;
        // the text is taken from the received bytes in place: no extra copy of the response
        // a GreyCat that answers 200 with something other than a text (a proxy's HTML page, for example) gives 502:
        // it is GreyCat that does not answer properly, not the client's fault.
        let text = text_in_place(content).ok_or_else(|| {
            Self::failed(format!(
                "unreadable response from {function}: not a JSON text"
            ))
        })?;
        // the room taken to read it follows the response until it is sent
        crate::source::keep_room(room);
        Ok(text)
    }

    /// Calls an exposed GreyCat function with its arguments, under an account.
    fn call(
        &self,
        account: &Account,
        function: &str,
        arguments: &Value,
    ) -> Result<Value, SourceError> {
        let (content, _room) = self.call_raw(account, function, &payload_of(arguments)?, false)?;
        serde_json::from_slice(&content)
            .map_err(|e| Self::failed(format!("unreadable response from {function}: {e}")))
    }

    /// Calls a GreyCat function that writes. Everything that could get the write refused for lack of memory happens
    /// before it leaves: once it has left, the request's memory ceiling is lifted, and the client receives what GreyCat
    /// answered.
    fn call_writing(&self, function: &str, payload: &[u8]) -> Result<Value, SourceError> {
        let Some(writer) = &self.writer else {
            return Err(Self::not_sent(SourceError(
                "the bridge has no GreyCat account to write with".into(),
            )));
        };
        let (content, _room) = self.call_raw(writer, function, payload, true)?;
        serde_json::from_slice::<Value>(&content)
            .map_err(|e| Self::failed(format!("unreadable response from {function}: {e}")))
    }

    /// A call that never left: nothing of it can have reached GreyCat. For a write, the client knows it, and can replay
    /// it without reading it back: "The write may have gone through" never appears in the response to a call that never left.
    fn not_sent(e: SourceError) -> SourceError {
        SourceError(format!("{}; {NOT_SENT}", e.0))
    }

    /// The call itself: returns the bytes of the response. `payload` is the call's body, in JSON, written once and for
    /// all: it is neither copied nor rewritten if the session has to be renewed.
    ///
    /// GreyCat closes a connection left without a call (`GREYCAT_REQUEST_TTL`, 20 s by default) without the bridge
    /// seeing it, and the first request after that silence would fail (502). A write therefore always leaves on a new
    /// connection, and is never replayed. A read cut before any response (connection reset or closed) is replayed
    /// once, on a new connection: it changes nothing in GreyCat. So is a read on a kept connection answered 400 with
    /// no body, GreyCat's answer to the leftover of an earlier refused call (`LEFTOVER_ANSWER`).
    /// A call refused with 401 (expired session) is replayed once, read or write, after a new login of the account,
    /// on a new connection, and the replay is logged; refused again, it fails: GreyCat refuses the bridge's account.
    fn call_raw(
        &self,
        account: &Account,
        function: &str,
        payload: &[u8],
        writing: bool,
    ) -> Result<(Vec<u8>, Option<crate::ops::Held>), SourceError> {
        let mut refused: Option<String> = None;
        let mut agent = if writing { &self.fresh } else { &self.agent };
        loop {
            let token = self
                .token(account, refused.as_deref())
                .map_err(|e| if writing { Self::not_sent(e) } else { e })?;
            if writing {
                // (nothing has left: the reservation of an update comes back whole, see `update`)
                if crate::mem::over() {
                    return Err(Self::not_sent(SourceError(format!(
                        "{}: {}",
                        crate::source::TOO_MUCH,
                        crate::mem::TOO_BIG
                    ))));
                }
                crate::mem::lift();
            }
            let time = crate::source::time_left(self.call_time)
                .map_err(|e| if writing { Self::not_sent(e) } else { e })?;
            let sent = agent
                .post(&format!("{}/{function}", self.url))
                .config()
                .timeout_global(Some(time))
                // a GreyCat refusal is a response: its text says why
                .http_status_as_error(false)
                .build()
                .header("Authorization", &token)
                .header("Content-Type", "application/json")
                .send(payload);
            match sent {
                // an expired session (GreyCat restarted, session timed out): a new login of the account, and the call
                // replayed only once. GreyCat refuses a 401 call before handling it: nothing of it is written, even for a
                // write. The replay is logged, without the session.
                Ok(answer) if answer.status() == 401 && refused.is_none() => {
                    crate::ops::warn(&format!(
                        "GreyCat refuses the session of the account {} (401): new login, {function} replayed once",
                        account.user
                    ));
                    refused = Some(token);
                    // GreyCat may answer the leftover of this call on the same connection (`LEFTOVER_ANSWER`): the
                    // replay leaves on a new one, as the login does. ureq has already put that connection back among
                    // the kept ones when the 401 reaches this point, and offers no way to take it out. The next read
                    // that takes it either finds it closed (ureq checks a kept connection before using it, and drops
                    // it), or receives the 400 with no body and is replayed on a new connection (below). A write never
                    // takes it: writes use new connections only.
                    agent = &self.fresh;
                }
                // refused twice: GreyCat refuses the bridge's account, not the client's request
                Ok(answer) if answer.status() == 401 => {
                    return Err(SourceError(format!("{function}: {BRIDGE_REFUSED}")));
                }
                // a read sent through the kept connections that receives GreyCat's answer to the leftover of an
                // earlier call (`LEFTOVER_ANSWER`): its own request was not read, and GreyCat closes that connection.
                // Replayed once, on a new connection: a read changes nothing in GreyCat. The rule looks at the way the
                // read left, not at whether its connection was reused: a 400 with no body on a connection just opened
                // is replayed too, which costs one call. A write never takes this branch (`writing`), and a read
                // already on a new connection fails here.
                Ok(answer)
                    if !writing
                        && !std::ptr::eq(agent, &self.fresh)
                        && answer.status().as_u16() == LEFTOVER_ANSWER
                        // (ureq gives no length for a body it knows to be empty: the header is read)
                        && answer
                            .headers()
                            .get("content-length")
                            .is_some_and(|length| length.as_bytes() == b"0")
                        && !crate::source::deadline_passed() =>
                {
                    crate::ops::warn(&format!(
                        "GreyCat answered a read 400 with no body (the leftover of an earlier refused call), replayed \
                         once on a new connection: {function}"
                    ));
                    agent = &self.fresh;
                }
                Ok(mut answer) if answer.status().as_u16() >= 400 => {
                    let status = answer.status().as_u16();
                    // A body that could not be read is never taken for an empty one: a 403 or a 404 whose body was
                    // cut is not known to be GreyCat's.
                    let detail = answer.body_mut().read_to_string();
                    // An error that is not in a form GreyCat answers before it commits (`refused_before_commit`, the
                    // one rule), a relay's most likely, loses the " : HTTP " separator by which `update` counts a
                    // refusal as nothing written. Its body reaches the log only: the status the client receives is
                    // never read from a text that GreyCat did not write.
                    let gone = if writing {
                        ", the write may have gone through"
                    } else {
                        ""
                    };
                    let detail = match detail {
                        Ok(detail) if refused_before_commit(status, &detail) => detail,
                        Ok(detail) => {
                            return Err(Self::failed(format!(
                                "{function}: HTTP {status}, not in a form GreyCat answers before it commits{gone}: {}",
                                refusal_of(&detail)
                            )));
                        }
                        Err(unread) => {
                            return Err(Self::failed(format!(
                                "{function}: HTTP {status}, its body could not be read{gone}: {unread}"
                            )));
                        }
                    };
                    return Err(SourceError(format!(
                        "{function} : HTTP {status} {}",
                        refusal_of(&detail)
                    )));
                }
                Ok(answer) => return self.content(answer, function),
                // a read cut before any response: replayed once, on a new connection
                Err(cut)
                    if !writing
                        && !std::ptr::eq(agent, &self.fresh)
                        && cut_before_answer(&cut)
                        && !crate::source::deadline_passed() =>
                {
                    crate::ops::warn(&format!(
                        "call to GreyCat cut before any response, replayed once on a new connection: {function}: {cut}"
                    ));
                    agent = &self.fresh;
                }
                // the connection could not open: nothing left
                Err(failed) if never_left(&failed) => {
                    return Err(Self::not_sent(Self::failed(format!(
                        "{function}: {failed}"
                    ))));
                }
                Err(e) => return Err(Self::failed(format!("{function}: {e}"))),
            }
        }
    }
}

impl Source for GreyCat {
    fn page(
        &self,
        pattern: &Pattern,
        cursor: Option<&str>,
        limit: u64,
    ) -> Result<Page, SourceError> {
        page_of(&self.call(
            &self.reader,
            "sparql_api::scan",
            &scan_arguments(pattern, cursor, limit),
        )?)
    }

    /// One call for the whole batch, with the read account: GreyCat makes `scan`'s lookup for each triple.
    fn held(&self, rows: &[Row]) -> Result<Vec<bool>, SourceError> {
        held_of(
            &self.call(
                &self.reader,
                "sparql_api::triples_held",
                &held_arguments(rows),
            )?,
            rows.len(),
        )
    }

    fn graphs(&self) -> Result<Vec<String>, SourceError> {
        let answer = self.call(&self.reader, "sparql_api::graphs", &json!([]))?;
        let names = answer
            .as_array()
            .ok_or_else(|| SourceError("unexpected list of graphs".into()))?;
        let mut found = Vec::new();
        for name in names {
            if let Some(iri) = graph_name(name.as_str().unwrap_or_default())? {
                found.push(iri);
            }
        }
        Ok(found)
    }

    fn loose_graphs(&self) -> Result<Vec<Option<String>>, SourceError> {
        let answer = self.call(&self.reader, "sparql_api::loose_graphs", &json!([]))?;
        let names = answer
            .as_array()
            .ok_or_else(|| SourceError("unexpected list of graphs".into()))?;
        names
            .iter()
            .map(|name| graph_name(name.as_str().unwrap_or_default()))
            .collect()
    }

    fn query(
        &self,
        text: &str,
        union: bool,
        dataset: Dataset<'_>,
        formats: crate::source::Formats<'_>,
    ) -> Result<String, SourceError> {
        // with a token, the rights and limits go with the query: GreyCat applies them where it reads
        let mut arguments = engine_arguments(json!([text, union]), dataset);
        if let Some(list) = arguments.as_array_mut() {
            match crate::source::rights() {
                Some(rights) => list.extend([
                    json!(rights.readable),
                    json!(rights.closed),
                    json!(rights.visible),
                    json!(rights.hidden),
                    json!(rights.seconds),
                    json!(rights.rows),
                    json!(rights.no_words),
                ]),
                None => list.extend([
                    Value::Null,
                    Value::Null,
                    Value::Null,
                    Value::Null,
                    json!(0),
                    json!(0),
                    json!(false),
                ]),
            }
            // GreyCat writes the response itself in the wanted format
            list.extend([json!(formats.results), json!(formats.graph)]);
        }
        // the whole response is a text: it is taken from the received bytes without going through a JSON value, which
        // would make one more copy
        self.call_text(&self.reader, "sparql_api::query_as", &arguments)
    }

    /// The update leaves with the most bytes of triples it may write or remove (`source::write_most`): GreyCat refuses
    /// the whole update beyond it, and returns what it wrote, which the bridge counts against the client's quota.
    fn update(
        &self,
        text: &str,
        union: bool,
        mark: &str,
        dataset: Dataset<'_>,
    ) -> Result<(), SourceError> {
        // fail fast: an update without a quota remainder set would escape the quota
        let Some(most) = crate::source::write_most() else {
            return Err(SourceError(format!("internal bridge error: {UNCOUNTED}")));
        };
        let (function, arguments) =
            update_call(text, union, mark, dataset, crate::source::rights(), most);
        let payload = payload_of(&arguments)?;
        crate::source::write_leaving();
        match self.call_writing(function, &payload) {
            Ok(answer) => {
                let written = answer.as_u64().ok_or_else(|| {
                    Self::failed(format!("unexpected response from {function}: {answer}"))
                })?;
                crate::source::written(written);
                Ok(())
            }
            Err(e) => {
                // Refused by GreyCat (it answered with an error: its transaction is cancelled; or it refused the
                // bridge's account, before handling the call), or never sent (memory full, no session, no time
                // left): nothing written. Otherwise (cut off, unreadable answer, deadline passed, an error not in
                // a form GreyCat answers before it commits), the write may have gone through: GreyCat may still
                // apply it, under the reservation it received, and what it writes is unknown.
                // (`<function> : HTTP ` is how `call_raw` starts GreyCat's own refusal; an error that is not
                // GreyCat's reaches the log only, never this text.)
                if e.0.starts_with(&format!("{function} : HTTP "))
                    || e.0.contains(NOT_SENT)
                    || e.0.contains(BRIDGE_REFUSED)
                {
                    crate::source::written(0);
                }
                Err(e)
            }
        }
    }

    fn described(&self, text: &str, update: bool) -> Result<crate::source::Described, SourceError> {
        // GreyCat's engine parses the text and says what it will do: nothing is read from the data
        let answer = self.call(
            &self.reader,
            "sparql_api::described",
            &json!([text, update]),
        )?;
        let written = answer
            .as_str()
            .ok_or_else(|| SourceError("unexpected query summary".into()))?;
        crate::source::Described::read(written)
    }

    fn revoked(&self) -> Result<Vec<String>, SourceError> {
        revoked_of(&self.call(&self.reader, "revocation_api::taken_back", &json!([]))?)
    }

    fn words_hold(&self, value: &str, question: &str) -> Result<bool, SourceError> {
        let answer = self.call(
            &self.reader,
            "sparql_api::words_hold",
            &json!([value, question]),
        )?;
        answer
            .as_bool()
            .ok_or_else(|| SourceError("unexpected response from the word search".into()))
    }

    fn apply(&self, changes: &[Change]) -> Result<(), SourceError> {
        if self.writer.is_none() {
            return Err(SourceError(
                "the bridge has no GreyCat account to write with".into(),
            ));
        }
        // Under the write lock, GreyCat stops the write at the time left under its bound, without writing any of it.
        // The maximum allowed is what the bridge has just taken from the client's quota for this send
        // (`isolate::sending`): GreyCat counts with the same measure and refuses the whole write beyond it. What it
        // returns is not counted a second time.
        let most = crate::isolate::written_bytes(changes);
        self.call_writing(
            "load_api::apply_within",
            &apply_payload(changes, crate::isolate::time_left_under_lock(), most),
        )
        .map(|_| ())
    }
}

/// The GreyCat function that applies an update, and its arguments. With a token, its rights and limits go with the
/// request, as for a read: GreyCat applies them where it reads and before it writes. Otherwise, an update would read
/// everything and write everywhere, whatever the token.
///
/// The last argument is the most bytes of triples the update may write or remove (`most`): GreyCat refuses the whole
/// update beyond it, and returns what it wrote (`sparql_api::update_counted`, `update_within_counted`).
fn update_call(
    text: &str,
    union: bool,
    mark: &str,
    dataset: Dataset<'_>,
    rights: Option<crate::source::Rights>,
    most: u64,
) -> (&'static str, Value) {
    let mut arguments = engine_arguments(json!([text, union, mark]), dataset);
    let function = match rights {
        None => "sparql_api::update_counted",
        Some(rights) => {
            if let Some(list) = arguments.as_array_mut() {
                list.extend([
                    json!(rights.readable),
                    json!(rights.closed),
                    json!(rights.visible),
                    json!(rights.hidden),
                    json!(rights.writable),
                    json!(rights.seconds),
                    json!(rights.rows),
                    json!(rights.no_words),
                ]);
            }
            "sparql_api::update_within_counted"
        }
    };
    if let Some(list) = arguments.as_array_mut() {
        list.push(json!(most));
    }
    (function, arguments)
}

/// What is missing from an update on the GreyCat-native architecture sent without a quota remainder set.
pub(crate) const UNCOUNTED: &str =
    "update on the GreyCat-native architecture without a write quota remainder";

/// The arguments of a call to GreyCat's engine, followed by the protocol's dataset: two lists of graph IRIs, or two
/// null values when the protocol chooses none.
fn engine_arguments(mut arguments: Value, dataset: Dataset<'_>) -> Value {
    let list = arguments.as_array_mut().expect("a list of arguments");
    if dataset.given() {
        list.push(json!(dataset.defaults));
        list.push(json!(dataset.named));
    } else {
        list.push(Value::Null);
        list.push(Value::Null);
    }
    arguments
}

#[cfg(test)]
mod tests {
    use super::*;

    /// While GreyCat is unreachable (being built, restarting), nothing is refused: the line says unreachable, not
    /// "login refused", and the same failure is logged once per `FAILURE_QUIET`, with the count of repeats it did not
    /// log. A different failure is logged at once.
    #[test]
    fn the_same_greycat_failure_is_logged_once_per_interval_with_its_repeats() {
        let start = std::time::Instant::now();
        let down = "GreyCat unreachable while logging in the account reader: Connection refused";
        let mut failures = crate::ops::Quiet::new(FAILURE_QUIET);
        assert_eq!(
            quieted(&mut failures, down, start).unwrap(),
            format!("call to GreyCat failed: {down}")
        );
        // twice a second for almost a minute: no line
        for half in 1..119 {
            assert_eq!(
                quieted(
                    &mut failures,
                    down,
                    start + Duration::from_millis(500 * half)
                ),
                None
            );
        }
        let again = quieted(&mut failures, down, start + FAILURE_QUIET).unwrap();
        assert_eq!(
            again,
            format!("call to GreyCat failed: {down} (repeats not logged since the last line: 118)")
        );
        // another failure is logged at once
        let other = "unreadable response from sparql_api::query: EOF";
        assert_eq!(
            quieted(
                &mut failures,
                other,
                start + FAILURE_QUIET + Duration::from_secs(2)
            )
            .unwrap(),
            format!("call to GreyCat failed: {other}")
        );
        assert!(
            quieted(
                &mut failures,
                other,
                start + FAILURE_QUIET + Duration::from_secs(3)
            )
            .is_none()
        );
    }

    /// At start-up the failures of the `reader` and `writer` accounts alternate. With only the last failure remembered,
    /// each one would differ from the previous and always be logged. Each is quieted on its own.
    #[test]
    fn alternating_greycat_failures_are_each_logged_once_per_interval() {
        let start = std::time::Instant::now();
        let reader = "GreyCat unreachable while logging in the account reader: Connection refused";
        let writer = "GreyCat unreachable while logging in the account writer: Connection refused";
        let mut failures = crate::ops::Quiet::new(FAILURE_QUIET);
        let mut lines = Vec::new();
        // each account fails twice a second, one after the other, for a minute
        for half in 0..120 {
            let now = start + Duration::from_millis(500 * half);
            lines.extend(quieted(&mut failures, reader, now));
            lines.extend(quieted(
                &mut failures,
                writer,
                now + Duration::from_millis(250),
            ));
        }
        assert_eq!(
            lines,
            [
                format!("call to GreyCat failed: {reader}"),
                format!("call to GreyCat failed: {writer}"),
            ]
        );
        let now = start + FAILURE_QUIET + Duration::from_secs(1);
        assert_eq!(
            quieted(&mut failures, reader, now).unwrap(),
            format!(
                "call to GreyCat failed: {reader} (repeats not logged since the last line: 119)"
            )
        );
        assert_eq!(
            quieted(&mut failures, writer, now).unwrap(),
            format!(
                "call to GreyCat failed: {writer} (repeats not logged since the last line: 119)"
            )
        );
    }

    /// The table of quieted messages is bounded: a ninth message replaces the one written longest ago, and says how
    /// many of its repeats were not logged.
    #[test]
    fn the_quieted_messages_are_bounded() {
        let start = std::time::Instant::now();
        let mut quiet = crate::ops::Quiet::new(FAILURE_QUIET);
        for index in 0..8 {
            let now = start + Duration::from_secs(index);
            assert!(quiet.line(&format!("failure {index}"), now).is_some());
            assert!(quiet.line(&format!("failure {index}"), now).is_none());
        }
        assert_eq!(
            quiet
                .line("failure 8", start + Duration::from_secs(9))
                .unwrap(),
            "failure 8 (repeats of an older message, no longer tracked, not logged: 1)"
        );
        // the first message, replaced, is logged again at once; the others are still quieted
        assert!(
            quiet
                .line("failure 0", start + Duration::from_secs(10))
                .is_some()
        );
        assert!(
            quiet
                .line("failure 7", start + Duration::from_secs(10))
                .is_none()
        );
    }

    /// An update leaves with the token's rights and limits, for the function that applies them.
    #[test]
    fn an_update_carries_the_rights_and_the_limits_of_the_token() {
        let none = Dataset::default();
        // without a token: the function without rights or limits, and its own arguments only
        assert_eq!(
            update_call("DROP ALL", true, "m", none, None, 7),
            (
                "sparql_api::update_counted",
                json!(["DROP ALL", true, "m", null, null, 7])
            )
        );
        let rights = crate::source::Rights {
            readable: Some(vec!["http://example.org/a".into(), "default".into()]),
            closed: vec!["http://example.org/c".into()],
            visible: None,
            hidden: vec!["<http://example.org/pop>".into()],
            seconds: 5,
            rows: 7,
            no_words: true,
            writable: Some(vec!["http://example.org/a".into()]),
        };
        let graphs = ["http://example.org/g".to_owned()];
        let chosen = Dataset {
            defaults: &graphs,
            named: &[],
        };
        let (function, arguments) =
            update_call("DROP ALL", false, "m", chosen, Some(rights), 65_536);
        assert_eq!(function, "sparql_api::update_within_counted");
        // in the order of the function's parameters: dataset, readable, closed, visible, hidden, writable, duration, rows, words, bytes
        assert_eq!(
            arguments,
            json!([
                "DROP ALL",
                false,
                "m",
                ["http://example.org/g"],
                [],
                ["http://example.org/a", "default"],
                ["http://example.org/c"],
                null,
                ["<http://example.org/pop>"],
                ["http://example.org/a"],
                5,
                7,
                true,
                65_536
            ])
        );
        // a token without restriction also goes through the guarded function: its limits and its word rule are there
        let (function, arguments) = update_call(
            "DROP ALL",
            false,
            "m",
            none,
            Some(crate::source::Rights::default()),
            0,
        );
        assert_eq!(function, "sparql_api::update_within_counted");
        assert_eq!(
            arguments,
            json!([
                "DROP ALL",
                false,
                "m",
                null,
                null,
                null,
                [],
                null,
                [],
                null,
                0,
                0,
                false,
                0
            ])
        );
    }

    /// Fail fast: an identifier in the list of revoked tokens that is not a text refuses the whole list (skipping it
    /// would let the token it revokes pass), and the message names the identifier's rank, never its value.
    #[test]
    fn a_revoked_list_with_an_identifier_that_is_not_text_is_refused_whole() {
        assert_eq!(revoked_of(&json!(["ab", "cd"])).unwrap(), ["ab", "cd"]);
        let refused = revoked_of(&json!(["ab", 987654])).unwrap_err();
        assert!(
            refused.0.ends_with("identifier number 2 is not a string"),
            "{}",
            refused.0
        );
        assert!(!refused.0.contains("987654"), "{}", refused.0);
        assert!(revoked_of(&json!({"ids": []})).is_err());
    }

    #[test]
    fn the_dataset_of_the_protocol_follows_the_arguments_of_the_engine() {
        let none = Dataset::default();
        assert_eq!(
            engine_arguments(json!(["ASK {}", true]), none),
            json!(["ASK {}", true, null, null])
        );
        let graphs = ["http://example.org/g".to_owned()];
        let chosen = Dataset {
            defaults: &graphs,
            named: &[],
        };
        assert_eq!(
            engine_arguments(json!(["ASK {}", false, "m"]), chosen),
            json!(["ASK {}", false, "m", ["http://example.org/g"], []])
        );
    }

    #[test]
    fn a_pattern_becomes_the_arguments_of_scan() {
        let pattern = Pattern {
            graph: GraphFilter::Named("urn:graph:example".into()),
            subject: Some("<e:s>".into()),
            predicate: None,
            object: Some("\"x\"@fr".into()),
        };
        assert_eq!(
            scan_arguments(&pattern, Some("1:20:0:<urn:graph:example>"), 10),
            json!([
                "<urn:graph:example>",
                "<e:s>",
                null,
                "\"x\"@fr",
                "1:20:0:<urn:graph:example>",
                10
            ])
        );
        let all = Pattern {
            graph: GraphFilter::Any,
            subject: None,
            predicate: None,
            object: None,
        };
        assert_eq!(
            scan_arguments(&all, None, 5),
            json!([null, null, null, null, null, 5])
        );
        let default = Pattern {
            graph: GraphFilter::Default,
            ..all
        };
        assert_eq!(scan_arguments(&default, None, 5)[0], json!("default"));
    }

    /// A batch of triples leaves as four lists, the graph written as for `scan`. The answer has one true or false value
    /// per triple: more, fewer, or anything else, and the whole batch is refused.
    #[test]
    fn a_batch_of_triples_becomes_the_arguments_of_triples_held_and_its_answer_is_checked() {
        let row = |graph: Option<&str>, s: &str| Row {
            graph: graph.map(str::to_owned),
            subject: s.into(),
            predicate: "<e:p>".into(),
            object: "\"x\"@fr".into(),
        };
        let rows = [row(None, "<e:a>"), row(Some("urn:graph:example"), "_:b")];
        assert_eq!(
            held_arguments(&rows),
            json!([
                ["default", "<urn:graph:example>"],
                ["<e:a>", "_:b"],
                ["<e:p>", "<e:p>"],
                ["\"x\"@fr", "\"x\"@fr"]
            ])
        );
        // the graph is written as for the exact lookup of the same triple
        let exact = scan_arguments(&Pattern::exact(&rows[1]), None, 1);
        assert_eq!(held_arguments(&rows)[0][1], exact[0]);
        assert_eq!(
            held_of(&json!([true, false]), 2).unwrap(),
            vec![true, false]
        );
        for wrong in [
            json!([true]),
            json!([true, false, true]),
            json!([true, 1]),
            json!({"held": [true, false]}),
            json!(null),
        ] {
            assert!(
                held_of(&wrong, 2)
                    .unwrap_err()
                    .0
                    .starts_with("unexpected response from sparql_api::triples_held"),
                "{wrong}"
            );
        }
    }

    #[test]
    fn the_answer_of_scan_becomes_a_page() {
        let answer = json!({"rows": [
            {"g": "<urn:graph:example>", "s": "<e:s>", "p": "<e:p>", "o": "\"x\""},
            {"g": "default", "s": "_:b", "p": "<e:p>", "o": "<e:o>"}], "next": "0:2:0:default"});
        let (rows, next) = page_of(&answer).unwrap();
        assert_eq!(next.as_deref(), Some("0:2:0:default"));
        assert_eq!(rows[0].graph.as_deref(), Some("urn:graph:example"));
        assert_eq!(
            (rows[1].graph.clone(), rows[1].subject.as_str()),
            (None, "_:b")
        );
        assert_eq!(
            page_of(&json!({"rows": [], "next": null})).unwrap(),
            (Vec::new(), None)
        );
    }

    #[test]
    fn changes_become_the_arguments_of_apply() {
        let row = |s: &str| Row {
            graph: None,
            subject: s.into(),
            predicate: "<e:p>".into(),
            object: "\"x\"".into(),
        };
        let changes = vec![
            Change::Drop(Some("e:old".into())),
            Change::Clear(None),
            Change::Create("e:new".into()),
            Change::Remove(Some("e:g".into()), vec![row("<e:a>")]),
            Change::Add(None, vec![row("<e:b>"), row("<e:c>")]),
        ];
        assert_eq!(
            apply_arguments(&changes, 0, 42),
            json!([
                ["drop", "clear", "create", "remove", "add"],
                ["<e:old>", "default", "<e:new>", "<e:g>", "default"],
                [
                    "",
                    "",
                    "",
                    "<e:a> <e:p> \"x\" .",
                    "<e:b> <e:p> \"x\" .\n<e:c> <e:p> \"x\" ."
                ],
                0,
                42
            ])
        );
    }

    /// The body of the write call is written directly. It says the same as the arguments built as a JSON value,
    /// characters to escape included, and fits in the planned buffer.
    #[test]
    fn the_body_of_apply_written_directly_says_what_its_arguments_say() {
        let row = |s: &str, o: &str| Row {
            graph: None,
            subject: s.into(),
            predicate: "<e:p>".into(),
            object: o.into(),
        };
        let changes = vec![
            Change::Drop(Some("e:old".into())),
            Change::Clear(None),
            Change::Create("e:\"new".into()),
            Change::Remove(Some("e:g".into()), vec![row("<e:a>", "\"x\"")]),
            Change::Add(
                None,
                vec![
                    row("<e:b>", "\"quote \\\" backslash \\\\ newline \\n\"@en"),
                    row("_:c", "\"tab\tbell\u{7}é€𝄞\""),
                ],
            ),
            Change::Add(Some("e:empty".into()), Vec::new()),
        ];
        let written = apply_payload(&changes, 8_750, 640);
        assert_eq!(
            serde_json::from_slice::<Value>(&written).unwrap(),
            apply_arguments(&changes, 8_750, 640)
        );
        assert_eq!(apply_payload(&[], 0, 0), b"[[],[],[],0,0]");
        // a big batch does not make the buffer grow: it is sized right from the start
        let many: Vec<Row> = (0..10_000)
            .map(|i| {
                row(
                    &format!("<http://example.org/subject/{i}>"),
                    "\"value with a little text\"",
                )
            })
            .collect();
        let big = apply_payload(&[Change::Add(None, many)], 0, 0);
        assert!(
            big.capacity() < big.len() + big.len() / 8,
            "{} for {}",
            big.capacity(),
            big.len()
        );
    }

    /// An answer's text is taken from its bytes in place. It equals what the JSON parser takes from them, and what is
    /// not a JSON string is refused.
    #[test]
    fn the_text_of_an_answer_is_unescaped_in_place() {
        for text in [
            "",
            "a,b\r\n1,2\r\n",
            "quote \" backslash \\ slash / newline \n tab \t",
            "é € 𝄞 \u{7} \u{1f} \u{7f} \u{2028}",
            "\\u0041 is not an escape here",
        ] {
            let written = serde_json::to_vec(&json!(text)).unwrap();
            assert_eq!(text_in_place(written).as_deref(), Some(text), "{text:?}");
        }
        // the spellings GreyCat may choose: everything as \u, high and low surrogates, whitespace around
        assert_eq!(
            text_in_place(br#"  "\u0041\u00e9\u20ac\ud834\udd1e\/\b\f" "#.to_vec()).as_deref(),
            Some("Aé€𝄞/\u{8}\u{c}")
        );
        for odd in [
            &b"12"[..],
            b"\"no end",
            b"no start\"",
            b"\"",
            b"\"a\"b\"",
            b"\"final backslash\\\"",
            b"\"\\x\"",
            b"\"\\u12\"",
            b"\"\\ud834\"",
            b"\"\\ud834\\u0041\"",
            b"\"\\udd1e\"",
            b"\"raw\nnewline\"",
            b"\"\xff\"",
            b"",
            b"null",
            b"[\"a\"]",
        ] {
            assert_eq!(
                text_in_place(odd.to_vec()),
                None,
                "{}",
                String::from_utf8_lossy(odd)
            );
        }
    }

    #[test]
    fn an_unexpected_answer_is_an_error() {
        assert!(page_of(&json!({"message": "error"})).is_err());
        assert!(page_of(&json!({"rows": [{"g": "default", "s": "<e:s>"}]})).is_err());
        assert!(graph_name("example").is_err());
    }

    /// Reads a whole HTTP call on a connection of the fake GreyCat: its first line, or `None` if the connection closes.
    fn received(stream: &mut std::net::TcpStream) -> Option<String> {
        use std::io::Read;
        let (mut head, mut byte) = (Vec::new(), [0u8; 1]);
        while !head.ends_with(b"\r\n\r\n") {
            if stream.read(&mut byte).ok()? == 0 {
                return None;
            }
            head.push(byte[0]);
        }
        let head = String::from_utf8_lossy(&head).into_owned();
        let length = head
            .lines()
            .find_map(|line| {
                line.to_ascii_lowercase()
                    .strip_prefix("content-length:")
                    .map(|n| n.trim().parse::<usize>().unwrap())
            })
            .unwrap_or(0);
        let mut body = vec![0u8; length];
        stream.read_exact(&mut body).ok()?;
        head.lines().next().map(str::to_owned)
    }

    /// The fake GreyCat's next connection, awaited two seconds at most: a failing test does not stay stuck.
    fn accepted(listener: &std::net::TcpListener) -> Option<std::net::TcpStream> {
        listener.set_nonblocking(true).unwrap();
        let until = std::time::Instant::now() + Duration::from_secs(2);
        while std::time::Instant::now() < until {
            if let Ok((stream, _)) = listener.accept() {
                stream.set_nonblocking(false).unwrap();
                stream
                    .set_read_timeout(Some(Duration::from_secs(2)))
                    .unwrap();
                return Some(stream);
            }
            std::thread::sleep(Duration::from_millis(10));
        }
        None
    }

    fn answered(stream: &mut std::net::TcpStream) {
        use std::io::Write;
        stream
            .write_all(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n[]",
            )
            .unwrap();
    }

    /// A GreyCat whose sessions are already open: no login call.
    fn greycat_at(port: u16) -> GreyCat {
        let greycat = GreyCat::new(
            &format!("http://127.0.0.1:{port}"),
            Account::new("reader", "l"),
            Some(Account::new("automate", "a")),
            Duration::from_secs(3),
        );
        greycat.take_sessions(Some("read-session".into()), Some("write-session".into()));
        greycat
    }

    /// GreyCat closes a connection left without a call without the bridge seeing it, and the first read after that
    /// silence would fail (502). Here, the fake GreyCat receives the second read on the kept connection, then closes it
    /// without answering: the read is replayed once, on a new connection, and succeeds.
    #[test]
    fn a_read_cut_on_a_kept_connection_is_sent_again_once_on_a_new_one() {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let server = std::thread::spawn(move || {
            let mut seen = Vec::new();
            let mut kept = accepted(&listener)?;
            seen.push(received(&mut kept)?);
            answered(&mut kept);
            // the kept connection: the call arrives, and the connection closes without a response
            seen.push(received(&mut kept)?);
            drop(kept);
            let mut fresh = accepted(&listener)?;
            seen.push(received(&mut fresh)?);
            answered(&mut fresh);
            Some(seen)
        });
        let greycat = greycat_at(port);
        assert_eq!(greycat.graphs().unwrap(), Vec::<String>::new());
        assert_eq!(greycat.graphs().unwrap(), Vec::<String>::new());
        assert_eq!(
            server.join().unwrap(),
            Some(vec!["POST /sparql_api::graphs HTTP/1.1".to_owned(); 3])
        );
    }

    /// A fake GreyCat that refuses with 401 the first `refusals` calls other than an account login, then answers them
    /// all. Returns its port and the first line of each call received, logins included.
    fn refusing(refusals: usize) -> (u16, std::sync::Arc<std::sync::Mutex<Vec<String>>>) {
        use std::io::Write;
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let seen = std::sync::Arc::new(std::sync::Mutex::new(Vec::new()));
        let left = std::sync::Arc::new(std::sync::Mutex::new(refusals));
        let kept = std::sync::Arc::clone(&seen);
        std::thread::spawn(move || {
            for stream in listener.incoming() {
                let Ok(mut stream) = stream else { continue };
                stream
                    .set_read_timeout(Some(Duration::from_secs(2)))
                    .unwrap();
                let (seen, left) = (std::sync::Arc::clone(&kept), std::sync::Arc::clone(&left));
                std::thread::spawn(move || {
                    while let Some(line) = received(&mut stream) {
                        seen.lock().unwrap().push(line.clone());
                        let refused = !line.contains("login") && {
                            let mut left = left.lock().unwrap();
                            let refused = *left > 0;
                            *left = left.saturating_sub(1);
                            refused
                        };
                        let answer: &[u8] = if line.contains("login") {
                            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 13\r\n\r\n\"new-session\""
                        } else if refused {
                            b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\n\r\n"
                        } else {
                            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n[]"
                        };
                        if stream.write_all(answer).is_err() {
                            return;
                        }
                    }
                });
            }
        });
        (port, seen)
    }

    /// A session GreyCat refuses (401: GreyCat restarted, session expired): the account logs in again, and the call is
    /// replayed only once. Refused a second time, it is not replayed again: GreyCat refuses the bridge's account. (The
    /// replay's log line: `tests/writes.rs`, `a_call_refused_401_is_replayed_once_and_said`.)
    #[test]
    fn a_call_refused_401_is_replayed_once_after_a_new_login() {
        let graphs = "POST /sparql_api::graphs HTTP/1.1".to_owned();
        let login = "POST /runtime::Identity::login HTTP/1.1".to_owned();
        let (port, seen) = refusing(1);
        assert_eq!(greycat_at(port).graphs().unwrap(), Vec::<String>::new());
        assert_eq!(
            *seen.lock().unwrap(),
            vec![graphs.clone(), login.clone(), graphs.clone()]
        );
        let (port, seen) = refusing(usize::MAX);
        let refused = greycat_at(port).graphs().unwrap_err();
        assert!(
            refused.0.contains("GreyCat refuses the bridge's account"),
            "{}",
            refused.0
        );
        assert_eq!(*seen.lock().unwrap(), vec![graphs.clone(), login, graphs]);
    }

    /// GreyCat 8.4.666's answer to the leftover of a refused call (`LEFTOVER_ANSWER`), on the connection that carried
    /// it.
    const LEFTOVER: &[u8] =
        b"HTTP/1.0 400 Bad Request\r\nConnection: close\r\nContent-Length: 0\r\n\r\n";

    /// GreyCat refuses a read's session (401) on a kept connection, then answers whatever follows on that connection
    /// as it answers the leftover of the refused call (400, no body). A login sent on that kept connection would
    /// receive the 400, and the bridge would answer 502 "the password of the read account no longer matches" although
    /// the password is right. The login and the replay each leave on a new connection: the client receives the
    /// response.
    #[test]
    fn after_a_refused_session_the_login_and_the_replay_leave_on_new_connections() {
        use std::io::Write;
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let server = std::thread::spawn(move || {
            let mut seen = Vec::new();
            let mut refused = accepted(&listener)?;
            seen.push(received(&mut refused)?);
            refused
                .write_all(
                    b"HTTP/1.1 401 Unauthorized\r\nKeep-Alive: timeout=5\r\nContent-Length: 0\r\n\r\n",
                )
                .unwrap();
            // whatever comes next on the connection of the 401 receives the leftover's answer, and the connection
            // closes
            let (late, answer) = std::sync::mpsc::channel();
            std::thread::spawn(move || {
                let line = received(&mut refused);
                if line.is_some() {
                    let _ = refused.write_all(LEFTOVER);
                }
                let _ = late.send(line);
            });
            let mut login = accepted(&listener)?;
            seen.push(received(&mut login)?);
            login
                .write_all(
                    concat!(
                        "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n",
                        "Content-Length: 13\r\n\r\n\"new-session\""
                    )
                    .as_bytes(),
                )
                .unwrap();
            let mut replay = accepted(&listener)?;
            seen.push(received(&mut replay)?);
            answered(&mut replay);
            Some((seen, answer.recv().ok()?))
        });
        let greycat = greycat_at(port);
        assert_eq!(greycat.graphs().unwrap(), Vec::<String>::new());
        drop(greycat);
        let (seen, late) = server
            .join()
            .unwrap()
            .expect("the fake GreyCat stopped early");
        assert_eq!(
            seen,
            vec![
                "POST /sparql_api::graphs HTTP/1.1".to_owned(),
                "POST /runtime::Identity::login HTTP/1.1".to_owned(),
                "POST /sparql_api::graphs HTTP/1.1".to_owned(),
            ]
        );
        assert_eq!(late, None, "a call went on the connection of the 401");
    }

    /// A read on a kept connection that receives the leftover's answer (400, no body: its own request was not read) is
    /// replayed once on a new connection, and succeeds. A second such answer, on the new connection, is GreyCat's
    /// failure: the read is not replayed again.
    #[test]
    fn a_read_answered_400_without_a_body_on_a_kept_connection_is_sent_again_once_on_a_new_one() {
        use std::io::Write;
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let server = std::thread::spawn(move || {
            let mut seen = Vec::new();
            let mut kept = accepted(&listener)?;
            seen.push(received(&mut kept)?);
            answered(&mut kept);
            seen.push(received(&mut kept)?);
            kept.write_all(LEFTOVER).unwrap();
            drop(kept);
            let mut fresh = accepted(&listener)?;
            seen.push(received(&mut fresh)?);
            answered(&mut fresh);
            drop(fresh);
            // the third read: a new kept connection, then the same answer on the new connection of its replay
            let mut kept = accepted(&listener)?;
            seen.push(received(&mut kept)?);
            kept.write_all(LEFTOVER).unwrap();
            drop(kept);
            let mut last = accepted(&listener)?;
            seen.push(received(&mut last)?);
            last.write_all(LEFTOVER).unwrap();
            drop(last);
            // the listener stays open: a second replay would arrive here (two seconds at most, `accepted`)
            let again = accepted(&listener).and_then(|mut next| received(&mut next));
            Some((seen, again))
        });
        let greycat = greycat_at(port);
        assert_eq!(greycat.graphs().unwrap(), Vec::<String>::new());
        assert_eq!(greycat.graphs().unwrap(), Vec::<String>::new());
        let failed = greycat.graphs().unwrap_err();
        assert!(
            failed.0.starts_with(crate::source::UNREACHABLE),
            "{}",
            failed.0
        );
        assert_eq!(
            server.join().unwrap(),
            Some((
                vec!["POST /sparql_api::graphs HTTP/1.1".to_owned(); 5],
                None
            ))
        );
    }

    /// A write answered 400 with no body (`LEFTOVER_ANSWER`), through `update` and through `apply`, is sent once and
    /// never replayed, and what it wrote is unknown: the reservation stays counted, and the client is not told that
    /// nothing was written or that the write never left. A write leaves on a new connection, so this answer is
    /// GreyCat's to that write, whatever it means.
    #[test]
    fn a_write_answered_400_without_a_body_is_not_replayed_and_counts_as_unknown() {
        use crate::source::Source;
        use std::io::Write;
        for (way, function) in [
            ("update", "POST /sparql_api::update_counted HTTP/1.1"),
            ("apply", "POST /load_api::apply_within HTTP/1.1"),
        ] {
            let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
            let port = listener.local_addr().unwrap().port();
            let server = std::thread::spawn(move || {
                let mut stream = accepted(&listener)?;
                let line = received(&mut stream)?;
                stream.write_all(LEFTOVER).unwrap();
                drop(stream);
                // the listener stays open: a replay would arrive here (two seconds at most, `accepted`)
                let again = accepted(&listener).and_then(|mut next| received(&mut next));
                Some((line, again))
            });
            let greycat = greycat_at(port);
            let (failed, wrote) = crate::source::under_write_most(Some(1 << 20), || {
                if way == "update" {
                    greycat.update("DROP ALL", true, "m", Dataset::default())
                } else {
                    greycat.apply(&[Change::Clear(None)])
                }
            });
            let failed = failed.unwrap_err();
            // (`apply` keeps no count here: what it sends is reserved on the quota by its caller, `isolate::sending`)
            if way == "update" {
                assert_eq!(wrote, None, "counted as nothing written: {}", failed.0);
            }
            assert!(
                failed.0.contains(crate::source::UNREACHABLE)
                    && !failed.0.contains(" : HTTP ")
                    && !failed.0.contains(NOT_SENT),
                "{way}: {}",
                failed.0
            );
            assert_eq!(
                server.join().unwrap(),
                Some((function.to_owned(), None)),
                "{way}"
            );
        }
    }

    /// A refused login whose body is not GreyCat's (400 with no body, as GreyCat answers a leftover) is not taken for a
    /// wrong password: GreyCat did not answer the login properly.
    #[test]
    fn a_login_refused_without_greycat_s_message_is_not_taken_for_a_password() {
        use std::io::Write;
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let server = std::thread::spawn(move || {
            let mut stream = accepted(&listener)?;
            let seen = received(&mut stream)?;
            stream.write_all(LEFTOVER).unwrap();
            Some(seen)
        });
        let greycat = GreyCat::new(
            &format!("http://127.0.0.1:{port}"),
            Account::new("reader", "reader-secret"),
            None,
            Duration::from_secs(3),
        );
        let read = greycat.graphs().unwrap_err();
        assert!(
            read.0.starts_with(crate::source::UNREACHABLE)
                && !read.0.contains("password")
                && !read.0.contains(crate::source::ACCOUNT_REFUSED),
            "{}",
            read.0
        );
        assert_eq!(
            server.join().unwrap().as_deref(),
            Some("POST /runtime::Identity::login HTTP/1.1")
        );
    }

    /// GreyCat closes a kept connection during its silence, before the next call. With ureq 3, the next read succeeds:
    /// ureq sees the closed connection, or the cut read is replayed on a new connection.
    #[test]
    fn a_kept_connection_closed_by_greycat_before_the_next_read_does_not_fail_it() {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        // (the first read returned to the bridge, then the kept connection closed: each step waits for the previous
        // one, two seconds at most)
        let (read, first_read) = std::sync::mpsc::channel();
        let (shut, closed) = std::sync::mpsc::channel();
        let server = std::thread::spawn(move || {
            let mut seen = Vec::new();
            let mut kept = accepted(&listener)?;
            seen.push(received(&mut kept)?);
            answered(&mut kept);
            // GreyCat closes the connection left without a call, once the read is returned, before the next call
            first_read.recv_timeout(Duration::from_secs(2)).ok()?;
            drop(kept);
            shut.send(()).ok()?;
            let mut fresh = accepted(&listener)?;
            seen.push(received(&mut fresh)?);
            answered(&mut fresh);
            Some(seen)
        });
        let greycat = greycat_at(port);
        assert_eq!(greycat.graphs().unwrap(), Vec::<String>::new());
        read.send(()).unwrap();
        closed
            .recv_timeout(Duration::from_secs(2))
            .expect("the fake GreyCat did not close the kept connection");
        assert_eq!(greycat.graphs().unwrap(), Vec::<String>::new());
        assert_eq!(
            server.join().unwrap(),
            Some(vec!["POST /sparql_api::graphs HTTP/1.1".to_owned(); 2])
        );
    }

    /// A write always leaves on a new connection, never on an earlier read's, and is never replayed: cut off, it fails,
    /// and GreyCat received it only once.
    #[test]
    fn a_write_goes_on_a_new_connection_and_is_never_sent_twice() {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let server = std::thread::spawn(move || {
            let mut kept = accepted(&listener)?;
            received(&mut kept)?;
            answered(&mut kept);
            // the write arrives on another connection, which closes without a response
            let mut other = accepted(&listener)?;
            let write = received(&mut other)?;
            drop(other);
            // nothing more arrives: no replay on a new connection, nor on the kept connection
            kept.set_read_timeout(Some(Duration::from_millis(500)))
                .unwrap();
            let replayed = received(&mut kept).is_some() || accepted(&listener).is_some();
            Some((write, replayed))
        });
        let greycat = greycat_at(port);
        greycat.graphs().unwrap();
        let failed = greycat.apply(&[Change::Clear(None)]).unwrap_err();
        assert!(
            failed.0.contains(crate::source::UNREACHABLE) && !failed.0.contains(NOT_SENT),
            "{}",
            failed.0
        );
        assert_eq!(
            server.join().unwrap(),
            Some(("POST /load_api::apply_within HTTP/1.1".to_owned(), false))
        );
    }

    /// A refused login is logged with GreyCat's reason, not a bare "http status: 400". The line carries GreyCat's
    /// message and the account's name, bounded in size, and never one of the bridge's passwords, even if GreyCat's
    /// text held it, escaped in JSON or not.
    #[test]
    fn a_refused_login_logs_greycat_s_message_without_the_password() {
        let both = ["reader-secret", "writer-secret"];
        let line = login_refusal(
            "reader",
            &both,
            400,
            Some(r#"{"message":"login rejected"}"#),
        );
        assert_eq!(
            line,
            "GreyCat login refused for the account reader (HTTP 400): login rejected"
        );
        let echoed = format!(
            r#"{{"message":"wrong password reader-secret {}"}}"#,
            "x".repeat(1000)
        );
        let line = login_refusal("reader", &both, 400, Some(&echoed));
        assert!(!line.contains("reader-secret"), "{line}");
        assert!(line.contains("wrong password <***> xxx"), "{line}");
        assert!(line.len() <= 80 + LOGIN_REFUSAL_SHOWN, "{line}");
        // a body that is not JSON: its start, masked, bounded
        let raw = format!("<html>reader-secret {}</html>", "y".repeat(1000));
        let line = login_refusal("reader", &both, 403, Some(&raw));
        assert!(
            !line.contains("reader-secret") && line.contains("(HTTP 403): <html><***> yyy"),
            "{line}"
        );
        assert!(line.len() <= 80 + LOGIN_REFUSAL_SHOWN, "{line}");
        assert_eq!(
            login_refusal("writer", &both, 401, None),
            "GreyCat login refused for the account writer (HTTP 401), its body could not be read"
        );
        assert_eq!(
            login_refusal("reader", &both, 400, Some("")),
            "GreyCat login refused for the account reader (HTTP 400), with an empty body: not GreyCat's refusal of a \
             password"
        );
    }

    /// A password with a quote and a backslash: a JSON text carries it escaped (the quote and the backslash preceded
    /// by a backslash, or the quote as a `u0022` escape), which the raw password does not match, and its decoding
    /// gives it back whole. Each account's line masks both passwords, in JSON and outside it.
    #[test]
    fn a_refused_login_masks_passwords_escaped_in_json() {
        let reader = r#"read"quote\slash-0123456789"#;
        let writer = r#"write"quote\slash-9876543210"#;
        let both = [reader, writer];
        let unicode_quote = ["\\", "u0022"].concat();
        for (user, own, other) in [("reader", reader, writer), ("writer", writer, reader)] {
            for password in [own, other] {
                let quoted = serde_json::to_string(password).unwrap();
                let inner = &quoted[1..quoted.len() - 1];
                let bodies = [
                    // JSON, the password as a JSON text inside the message, as a relay quoting its arguments
                    format!(
                        r#"{{"message":"bad arguments [\"{user}\",{}]"}}"#,
                        quoted.replace('\\', r"\\").replace('"', r#"\""#)
                    ),
                    // JSON, the password escaped once
                    format!(r#"{{"message":"wrong password {inner}"}}"#),
                    // JSON, the quote as a unicode escape
                    format!(
                        r#"{{"message":"wrong password {}"}}"#,
                        inner.replace(r#"\""#, &unicode_quote)
                    ),
                    // not JSON: the password as it is, then in its escaped form
                    format!("<html>{password}</html>"),
                    format!("<html>{inner}</html>"),
                ];
                for body in &bodies {
                    let line = login_refusal(user, &both, 400, Some(body));
                    for secret in both {
                        assert!(!recognisable(&line, secret), "{user}, {body}: {line}");
                    }
                    assert!(line.starts_with(&format!(
                        "GreyCat login refused for the account {user} (HTTP 400)"
                    )));
                }
            }
        }
        let line = login_refusal(
            "reader",
            &both,
            400,
            Some(&format!(r#"{{"message":"{}"}}"#, &reader[..2])),
        );
        assert!(line.ends_with("(HTTP 400): re"), "{line}");
    }

    /// A password in a form no mask knows (here, one character changed) still shows a stretch of it: the line keeps
    /// the status and withholds the message.
    #[test]
    fn a_refused_login_withholds_a_message_that_still_shows_part_of_a_password() {
        let both = ["reader-secret-0123456789", "writer-secret-9876543210"];
        let line = login_refusal(
            "writer",
            &both,
            400,
            Some(r#"{"message":"wrong password reader-secreT-0123456789"}"#),
        );
        assert_eq!(
            line,
            "GreyCat login refused for the account writer (HTTP 400): message withheld"
        );
    }

    /// A password whose every few characters must be escaped (accented letters, quotes) leaves no stretch intact once
    /// written in an escape the masks do not know. A decoded message that holds a backslash or a character outside
    /// printable ASCII is therefore withheld whole.
    #[test]
    fn a_refused_login_withholds_a_message_with_a_backslash_or_beyond_printable_ascii() {
        let both = ["réservé-éléphant-été-député", "writer-secret-9876543210"];
        let escaped = ["r", "\\", "u00e9", "serv", "\\", "u00e9"].concat();
        let backslash = format!(
            r#"{{"message":"wrong password {}"}}"#,
            escaped.replace('\\', r"\\")
        );
        for body in [
            backslash.as_str(),
            r#"{"message":"wrong password élan"}"#,
            "<html>caf\u{e9}</html>",
            "<html>tab\there</html>",
        ] {
            assert_eq!(
                login_refusal("reader", &both, 400, Some(body)),
                "GreyCat login refused for the account reader (HTTP 400): message withheld",
                "{body}"
            );
        }
    }

    /// The mask has no letters: once a password that holds the word "password" is masked, the marker does not bring
    /// that word back, and the message is not withheld.
    #[test]
    fn a_refused_login_masked_with_a_marker_without_letters() {
        let both = ["my-password-0123456789", "writer-secret-9876543210"];
        let line = login_refusal(
            "reader",
            &both,
            400,
            Some(r#"{"message":"login rejected for my-password-0123456789"}"#),
        );
        assert_eq!(
            line,
            "GreyCat login refused for the account reader (HTTP 400): login rejected for <***>"
        );
    }

    /// The same refusal through the whole login: GreyCat answers 400 with a message that holds the password. The
    /// client's error names neither the password nor GreyCat's message, and the login is not taken for unreachable.
    #[test]
    fn a_refused_login_never_gives_the_password_to_the_client() {
        let body = r#"{"message":"login rejected for reader-secret"}"#;
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let server = std::thread::spawn(move || {
            use std::io::Write;
            let mut stream = accepted(&listener)?;
            let seen = received(&mut stream)?;
            let answer = format!(
                "HTTP/1.1 400 Bad Request\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\
                 Connection: close\r\n\r\n{body}",
                body.len()
            );
            stream.write_all(answer.as_bytes()).unwrap();
            Some(seen)
        });
        let greycat = GreyCat::new(
            &format!("http://127.0.0.1:{port}"),
            Account::new("reader", "reader-secret"),
            None,
            Duration::from_secs(3),
        );
        let read = greycat.graphs().unwrap_err();
        assert!(
            read.0.starts_with(crate::source::ACCOUNT_REFUSED)
                && !read.0.contains("reader-secret")
                && !read.0.contains("login rejected")
                && !read.0.contains(crate::source::UNREACHABLE),
            "{}",
            read.0
        );
        assert_eq!(
            server.join().unwrap().as_deref(),
            Some("POST /runtime::Identity::login HTTP/1.1")
        );
    }

    /// A logged-in account changes its own password, and the bridge, once restarted, can no longer log in. It says the
    /// account is not set up yet or its password no longer matches (GreyCat answers both alike), and which of the two
    /// accounts, without its name; the write never left.
    #[test]
    fn a_refused_login_names_an_account_not_set_up_or_a_password_that_no_longer_matches() {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let server = std::thread::spawn(move || {
            use std::io::Write;
            let mut seen = Vec::new();
            for _ in 0..2 {
                let mut stream = accepted(&listener)?;
                seen.push(received(&mut stream)?);
                stream.write_all(b"HTTP/1.1 400 Bad Request\r\nContent-Type: application/json\r\nContent-Length: 28\r\nConnection: close\r\n\r\n{\"message\":\"login rejected\"}").unwrap();
            }
            Some(seen)
        });
        let greycat = GreyCat::new(
            &format!("http://127.0.0.1:{port}"),
            Account::new("reader", "l"),
            Some(Account::new("writer-secret", "e")),
            Duration::from_secs(3),
        );
        let written = greycat.apply(&[Change::Clear(None)]).unwrap_err();
        assert!(
            written.0.starts_with(crate::source::ACCOUNT_REFUSED)
                && written.0.contains(
                    "the write account is not set up in GreyCat yet (GET /ready on GreyCat answers 404 until \
                     it is), or its password no longer matches (GREYCAT_WRITE_PASSWORD)"
                ),
            "{}",
            written.0
        );
        assert!(
            !written.0.contains(crate::source::UNREACHABLE)
                && !written.0.contains("writer-secret")
                && written.0.contains(NOT_SENT),
            "{}",
            written.0
        );
        let read = greycat.graphs().unwrap_err();
        assert!(
            read.0.contains(
                "the read account is not set up in GreyCat yet (GET /ready on GreyCat answers 404 until it \
                 is), or its password no longer matches (GREYCAT_PASSWORD)"
            ) && !read.0.contains(crate::source::UNREACHABLE),
            "{}",
            read.0
        );
        assert_eq!(
            server.join().unwrap(),
            Some(vec![
                "POST /runtime::Identity::login HTTP/1.1".to_owned();
                2
            ])
        );
    }

    /// GreyCat's own deadline (`GREYCAT_REQUEST_TTL`) stops an update: GreyCat answers 503 with its own body.
    /// The whole path, `GreyCat::update` then the response of a write: nothing is counted, and the client receives
    /// 504, without being told that the write may have gone through.
    #[test]
    fn an_update_stopped_by_greycat_s_own_deadline_gives_504_and_counts_nothing() {
        use crate::source::Source;
        let timeout = concat!(
            r#"{"message":"timeout","stack":"#,
            r#"[{"module":"sparql_api","function":"update_counted","line":5,"column":56}]}"#
        );
        let answer = format!(
            "HTTP/1.1 503 Service Unavailable\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{timeout}",
            timeout.len()
        );
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let server = std::thread::spawn(move || {
            use std::io::Write;
            let mut stream = accepted(&listener)?;
            let line = received(&mut stream)?;
            stream.write_all(answer.as_bytes()).ok()?;
            Some(line)
        });
        let greycat = greycat_at(port);
        let (failed, wrote) = crate::source::under_write_most(Some(1 << 20), || {
            greycat.update("DROP ALL", true, "m", Dataset::default())
        });
        let failed = failed.unwrap_err();
        assert_eq!(wrote, Some(0), "{}", failed.0);
        let response = crate::protocol::failed_writing("the update failed", &failed);
        let body = String::from_utf8_lossy(&response.body).into_owned();
        assert_eq!(response.status, 504, "{body}");
        assert!(!body.contains(crate::protocol::MAY_HAVE_GONE), "{body}");
        assert!(server.join().unwrap().is_some());
    }

    /// `refused_before_commit`, the one rule, through `GreyCat::update`. Nothing written: a 400 with a JSON `message`
    /// (a `throw`, a native write conflict), a 403 or a 404 with an empty body, and GreyCat's own deadline, 503
    /// `{"message":"timeout","stack":[…]}`; the client is not told that GreyCat is unreachable. Any other error (a
    /// relay's 408 or 499, a 500, 502 or 504, even with a JSON message, a 400 or a 403 in HTML, a 404 `Not Found`, a
    /// 403 or a 404 whose body could not be read) tells nothing about what GreyCat did: what it wrote is unknown, and
    /// the whole reservation stays counted.
    #[test]
    fn an_update_answered_with_an_error_without_a_message_from_greycat_counts_as_unknown() {
        use crate::source::Source;
        let timeout = concat!(
            r#"{"message":"timeout","stack":"#,
            r#"[{"module":"sparql_api","function":"update_counted","line":5,"column":56}]}"#
        );
        let answered_by_greycat = format!(
            "HTTP/1.1 503 Service Unavailable\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{timeout}",
            timeout.len()
        );
        for (answer, written, unreachable) in [
            (
                "HTTP/1.1 400 Bad Request\r\nContent-Type: application/json\r\nContent-Length: 29\r\n\r\n{\"message\":\"nope\",\"stack\":[]}".to_owned(),
                Some(0),
                false,
            ),
            (
                "HTTP/1.1 500 Internal Server Error\r\nContent-Type: application/json\r\nContent-Length: 29\r\n\r\n{\"message\":\"nope\",\"stack\":[]}".to_owned(),
                None,
                true,
            ),
            (answered_by_greycat, Some(0), false),
            // GreyCat refuses a call before running it: a permission the account lacks, an unknown function
            ("HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n".to_owned(), Some(0), false),
            ("HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n".to_owned(), Some(0), false),
            // a 404 with a body is not GreyCat's (GreyCat 8.4.666's is empty, without a content type)
            ("HTTP/1.1 404 Not Found\r\nContent-Length: 9\r\n\r\nNot Found".to_owned(), None, true),
            (
                "HTTP/1.1 403 Forbidden\r\nContent-Type: text/html\r\nContent-Length: 9\r\n\r\nForbidden".to_owned(),
                None,
                true,
            ),
            // a 503 without the form of GreyCat's own deadline
            (
                "HTTP/1.1 503 Service Unavailable\r\nContent-Length: 19\r\n\r\nService Unavailable".to_owned(),
                None,
                true,
            ),
            (
                "HTTP/1.1 502 Bad Gateway\r\nContent-Type: application/json\r\nContent-Length: 25\r\n\r\n{\"message\":\"bad gateway\"}".to_owned(),
                None,
                true,
            ),
            (
                "HTTP/1.1 504 Gateway Timeout\r\nContent-Type: application/json\r\nContent-Length: 38\r\n\r\n{\"message\":\"upstream timed out\",\"x\":1}".to_owned(),
                None,
                true,
            ),
            (
                "HTTP/1.1 502 Bad Gateway\r\nContent-Type: text/html\r\nContent-Length: 11\r\n\r\nBad Gateway".to_owned(),
                None,
                true,
            ),
            (
                "HTTP/1.1 504 Gateway Timeout\r\nContent-Length: 0\r\n\r\n".to_owned(),
                None,
                true,
            ),
            (
                concat!(
                    "HTTP/1.1 408 Request Timeout\r\nContent-Type: text/html\r\n",
                    "Content-Length: 15\r\n\r\nRequest Timeout"
                )
                .to_owned(),
                None,
                true,
            ),
            (
                "HTTP/1.1 499 Client Closed Request\r\nContent-Length: 0\r\n\r\n".to_owned(),
                None,
                true,
            ),
            (
                concat!(
                    "HTTP/1.1 408 Request Timeout\r\nContent-Type: application/json\r\n",
                    "Content-Length: 21\r\n\r\n{\"message\":\"timeout\"}"
                )
                .to_owned(),
                None,
                true,
            ),
            (
                concat!(
                    "HTTP/1.1 400 Bad Request\r\nContent-Type: text/html\r\n",
                    "Content-Length: 11\r\n\r\nBad Request"
                )
                .to_owned(),
                None,
                true,
            ),
            // a native write conflict of GreyCat 8.4.666: its 400, its message and its empty stack
            (
                concat!(
                    "HTTP/1.1 400 Bad Request\r\nContent-Type: application/json\r\n",
                    "Content-Length: 78\r\n\r\n",
                    "{\"message\":\"fusion error, concurrent modification of the same key\",\"stack\":[]}"
                )
                .to_owned(),
                Some(0),
                false,
            ),
            // a 403 or a 404 whose body could not be read (cut before its announced length) is not an empty body
            ("HTTP/1.1 403 Forbidden\r\nContent-Length: 5\r\n\r\n".to_owned(), None, true),
            ("HTTP/1.1 404 Not Found\r\nContent-Length: 5\r\n\r\n".to_owned(), None, true),
            // a 400 with no body, GreyCat's answer to the leftover of a refused call (`LEFTOVER_ANSWER`): a write is
            // never replayed on it, and what it wrote is unknown
            (String::from_utf8(LEFTOVER.to_vec()).unwrap(), None, true),
        ] {
            let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
            let port = listener.local_addr().unwrap().port();
            let sent = answer.clone();
            let server = std::thread::spawn(move || {
                use std::io::Write;
                let mut stream = accepted(&listener)?;
                let line = received(&mut stream)?;
                stream.write_all(sent.as_bytes()).ok()?;
                Some(line)
            });
            let greycat = greycat_at(port);
            let (failed, wrote) = crate::source::under_write_most(Some(1 << 20), || {
                greycat.update("DROP ALL", true, "m", Dataset::default())
            });
            let failed = failed.unwrap_err();
            assert_eq!(wrote, written, "{answer}");
            assert_eq!(
                failed.0.contains(crate::source::UNREACHABLE),
                unreachable,
                "{answer}: {}",
                failed.0
            );
            assert_eq!(
                server.join().unwrap(),
                Some("POST /sparql_api::update_counted HTTP/1.1".to_owned())
            );
        }
        // Nothing has left, or GreyCat refused the bridge's account before handling the call:
        // nothing written, the reservation comes back whole
        let update = |greycat: &GreyCat| {
            crate::source::under_write_most(Some(1 << 20), || {
                greycat.update("DROP ALL", true, "m", Dataset::default())
            })
        };
        let without_writer = GreyCat::new(
            "http://127.0.0.1:9",
            Account::new("reader", "l"),
            None,
            Duration::from_secs(3),
        );
        let (failed, wrote) = update(&without_writer);
        assert!(failed.unwrap_err().0.contains(NOT_SENT));
        assert_eq!(wrote, Some(0));
        let (port, _) = refusing(usize::MAX);
        let (failed, wrote) = update(&greycat_at(port));
        assert!(failed.unwrap_err().0.contains(BRIDGE_REFUSED));
        assert_eq!(wrote, Some(0));
    }

    /// The body of an error that is not in a form GreyCat answers, a relay's most likely, reaches the log only: words
    /// of GreyCat's in it (a refused right, a cancelled evaluation) never change the status the client receives. A
    /// read and a write both receive 502, GreyCat not answering the bridge, never 403 or 504.
    #[test]
    fn the_body_of_a_relay_never_sets_the_status_the_client_receives() {
        use crate::source::Source;
        for (answer, writing) in [
            (
                concat!(
                    "HTTP/1.1 502 Bad Gateway\r\nContent-Type: application/json\r\nContent-Length: 50\r\n\r\n",
                    "{\"message\":\"execution: permission denied: forged\"}"
                ),
                false,
            ),
            (
                "HTTP/1.1 502 Bad Gateway\r\nContent-Length: 26\r\n\r\nupstream request cancelled",
                false,
            ),
            (
                concat!(
                    "HTTP/1.1 500 Internal Server Error\r\nContent-Type: application/json\r\n",
                    "Content-Length: 50\r\n\r\n",
                    "{\"message\":\"execution: permission denied: forged\"}"
                ),
                true,
            ),
        ] {
            let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
            let port = listener.local_addr().unwrap().port();
            let server = std::thread::spawn(move || {
                use std::io::Write;
                let mut stream = accepted(&listener)?;
                let line = received(&mut stream)?;
                stream.write_all(answer.as_bytes()).ok()?;
                Some(line)
            });
            let greycat = greycat_at(port);
            let response = if writing {
                let (failed, wrote) = crate::source::under_write_most(Some(1 << 20), || {
                    greycat.update("DROP ALL", true, "m", Dataset::default())
                });
                assert_eq!(wrote, None, "{answer}");
                crate::protocol::failed_writing("the update failed", &failed.unwrap_err())
            } else {
                crate::protocol::failure(&greycat.revoked().unwrap_err())
            };
            let body = String::from_utf8_lossy(&response.body).into_owned();
            assert_eq!(response.status, 502, "{answer}: {body}");
            assert!(
                !body.contains("forged") && !body.contains("cancelled"),
                "{body}"
            );
            assert!(server.join().unwrap().is_some());
        }
    }

    /// A write GreyCat could not receive (the connection does not open) reports it: the client is not told that it "may
    /// have gone through".
    #[test]
    fn a_write_that_could_not_leave_says_so() {
        // a privileged port where nothing listens, which the tests already use (http://127.0.0.1:9): no test process
        // can take it. A port drawn then released could be taken in the meantime, and the write would leave.
        let failed = greycat_at(9).apply(&[Change::Clear(None)]).unwrap_err();
        assert!(
            failed.0.contains(crate::source::UNREACHABLE) && failed.0.contains(NOT_SENT),
            "{}",
            failed.0
        );
    }
}
