//! The computation of a request in a separate process.
//!
//! In the embedded Oxigraph architecture, the Oxigraph engine, inside the bridge, evaluates the request. It only checks
//! its stop signal when it reads data: a pure computation (a sorted product of `VALUES`, for example) stops neither at
//! the maximum duration nor at the memory ceiling, and a fatal error (stack, memory) would take the whole bridge down.
//!
//! Each request of the embedded Oxigraph architecture is therefore computed by a child process, the same program
//! launched with `compute`:
//! - the bridge keeps the connections, the admission, the token, the per-client throttle, the counters and the log;
//! - the child receives the request on its input, computes it, and writes the response on its output;
//! - a watchdog thread of the child stops the whole process at the deadline or at the memory ceiling, whether a
//!   computation is running or not, after writing the error response;
//! - if the child dies without answering (crash), only its request fails: the client receives 500, the bridge goes on;
//! - the bridge kills the child if the client leaves, or if it overruns the deadline by several seconds.
//!
//! The computation happens in two steps (see `protocol::read_ahead`):
//! 1. the child reads everything the request will read with an Oxigraph parser, under the read timeout, then tells the
//!    bridge it has read (a `{"read":true}` line) and waits for its go-ahead (one byte on its input). Beyond the timeout,
//!    its watchdog thread stops it after writing 400;
//! 2. the bridge gives its go-ahead: at once for a read, after taking the write lock for a write of the embedded
//!    Oxigraph architecture (`listen.rs`). The child then computes with what it has read, without reading again.
//!
//! A child whose go-ahead the bridge withdraws (its input closes: client gone, lock refused) stops without doing anything.
//!
//! Under the write lock, the computation has its own bound (`BRIDGE_WRITE_LOCK_HOLD_MAX_SECONDS`):
//! the bridge's go-ahead says the lock is taken (the byte `L`), and the watchdog thread stops the computation beyond the
//! bound, as long as the send of the changes to GreyCat has not left. The changes leave in a single call, after the
//! whole computation (`update`): stopped before, the computation has written nothing. The send counts within the same
//! bound: its duration is estimated before it leaves, and a send that does not fit in the time left does not leave.
//! Once left, the send carries the time left under the bound: GreyCat stops it at that deadline and writes none of it
//! (`load_api::apply_within`). The bridge never cuts a send that has left.
//!
//! During the read, the wait for a `LOAD` document is reported to the bridge (a `{"network":true}` line, then
//! `{"network":false}`): the request keeps its read place, but writes waiting for a document hold no more than half of
//! these places; beyond that, the child is stopped (503). The child reads the document after the bridge's go-ahead (one
//! byte on its input). Without the half limit, eight `LOAD`s towards a slow server would hold all eight places, and
//! every write from other clients would receive 503. The places stay held during the wait: if they were given back,
//! 64 slow `LOAD`s would fill the write queue and the memory.
//!
//! What passes through the pipes between the bridge and its child: the request as the client sent it, authorisation
//! header included, and the bridge's GreyCat sessions. Nothing is written to disk or on a command line.
//!
//! In the GreyCat-native architecture the bridge computes nothing for `/sparql`: the request is passed to GreyCat
//! without a child process. The Graph Store protocol (`/store`) and every request with a token go through a child
//! process in both architectures.
//!
//! What the child writes on its error output (trace, GreyCat failures, fatal error) is read by the bridge and goes
//! through the queue of its log: a log reader that stops reading never blocks a child.

use crate::{Bridge, Call, Outcome, protocol};
use serde_json::{Value, json};
use std::io::{BufRead, Read, Write};
use std::process::{Command, Stdio};
use std::sync::Mutex;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc;
use std::time::{Duration, Instant};

/// The time given to the child, after the deadline, to answer by itself before its watchdog thread stops it.
const GRACE: Duration = Duration::from_millis(300);
/// The time given to the child, after the deadline, before the bridge kills it.
const KILLED_AFTER: Duration = Duration::from_secs(5);

/// The deadline of the request running in this child process, token limits included.
static HARD_DEADLINE: Mutex<Option<Instant>> = Mutex::new(None);
/// The response is being written, or has been written: a single thread returns it.
static ANSWERED: AtomicBool = AtomicBool::new(false);

/// The GreyCat sessions of this child process, noted at the end of the computation.
static SESSIONS: Mutex<(Option<String>, Option<String>)> = Mutex::new((None, None));

/// This process is a compute process.
static IN_CHILD: AtomicBool = AtomicBool::new(false);
/// The failure of a `SERVICE` block that makes the request fail: the watchdog thread returns this response at once.
static STOPPED_BY_REMOTE: Mutex<Option<(u16, String)>> = Mutex::new(None);
/// The remote calls the request of this process may still send: they go back to the bridge with the response.
static REMOTE_LEFT: Mutex<Option<std::sync::Arc<std::sync::atomic::AtomicU64>>> = Mutex::new(None);

/// A `SERVICE` block failed, and the request will fail: in a compute process, the watchdog thread returns this
/// response without waiting for the end of the computation. No effect in the bridge itself.
pub fn stop_with(response: &protocol::Response) {
    if IN_CHILD.load(Ordering::Relaxed) {
        crate::ops::locked(&STOPPED_BY_REMOTE, "failure of a SERVICE block").get_or_insert_with(
            || {
                (
                    response.status,
                    String::from_utf8_lossy(&response.body).into_owned(),
                )
            },
        );
    }
}

/// The computation of a federated request has started in this process (`federated_calculation`).
static SPARED: AtomicBool = AtomicBool::new(false);

/// The computation of a request that carries a `SERVICE` block starts: its form refusals, its token and its rights are
/// passed. Whatever ends the request from here on does not count against the client (`Outcome::spared`), whatever its
/// status: otherwise, a value returned by a source could make a 406, a 403 or a 400 count against the holder of a
/// token, through a new path each time. No effect in the bridge itself.
pub fn federated_calculation() {
    if IN_CHILD.load(Ordering::Relaxed) {
        SPARED.store(true, Ordering::Relaxed);
    }
}

/// Notes the remote calls reserved for the request of this process, to give them back to the bridge whatever the outcome.
pub fn remote_left_is(left: std::sync::Arc<std::sync::atomic::AtomicU64>) {
    *crate::ops::locked(&REMOTE_LEFT, "reserved remote calls") = Some(left);
}

/// Notes the deadline of the request, for the watchdog thread. No effect in the bridge itself.
pub fn deadline_is(deadline: Option<Instant>) {
    *crate::ops::locked(&HARD_DEADLINE, "deadline of the computation") = deadline;
}

fn outcome_of(status: u16, message: impl Into<String>) -> Outcome {
    Outcome::plain(status, message, None)
}

/// The architecture of the request running in this child process: 0 while it is not known, then 1 (embedded Oxigraph)
/// or 2 (GreyCat-native).
static ARCHITECTURE: std::sync::atomic::AtomicU8 = std::sync::atomic::AtomicU8::new(0);
/// The request running in this child process writes a document: the message of the memory ceiling mentions it.
static DOCUMENT: AtomicBool = AtomicBool::new(false);
/// The bridge has signalled that the client has left.
static GONE: AtomicBool = AtomicBool::new(false);

/// Notes the architecture of the request, for the watchdog thread. No effect in the bridge itself.
pub fn architecture_is(architecture: &str) {
    ARCHITECTURE.store(
        if architecture == "greycat" { 2 } else { 1 },
        Ordering::Relaxed,
    );
}

/// The refusal returned by the watchdog thread in place of the computation it stops. It carries the request's
/// architecture and what it has already read from GreyCat: without them, these refusals would be logged with 0 calls
/// and 0 triples.
fn stopped(status: u16, message: impl Into<String>) -> Outcome {
    let architecture = match ARCHITECTURE.load(Ordering::Relaxed) {
        1 => "oxigraph",
        2 => "greycat",
        _ => "bridge",
    };
    Outcome {
        architecture,
        calls: crate::source::CALLS_HERE.load(Ordering::Relaxed),
        rows: crate::source::ROWS_HERE.load(Ordering::Relaxed),
        ..outcome_of(status, message)
    }
}

/// Receives the signal by which the bridge says the client has left. Only raises a flag.
extern "C" fn told_gone(_signal: libc::c_int) {
    GONE.store(true, Ordering::Relaxed);
}

/// Writes the response on the output and stops the process. The first thread that arrives here writes, the others
/// wait for the end of the process.
fn answer_and_exit(outcome: Outcome) -> ! {
    if ANSWERED.swap(true, Ordering::SeqCst) {
        loop {
            std::thread::sleep(Duration::from_secs(1));
        }
    }
    let head = json!({
        "status": outcome.response.status,
        "content_type": outcome.response.content_type,
        "location": outcome.response.location,
        "retry_after": outcome.retry_after,
        "architecture": outcome.architecture,
        "calls": outcome.calls,
        "rows": outcome.rows,
        // the conflicting writes this computation replayed
        "replays": protocol::REPLAYS_HERE.load(Ordering::Relaxed),
        // the calls to another instance this computation requested, and those left unanswered
        "remote_calls": crate::federation::CALLS_HERE.load(Ordering::Relaxed),
        "remote_failures": crate::federation::FAILURES_HERE.load(Ordering::Relaxed),
        // what the token cost, whatever the outcome: the bridge counts from this figure, not from the status
        "token_ms": token_cost(),
        // the remote calls reserved and not sent, which the bridge gives back to the client, whatever the outcome
        "remote_left": crate::ops::locked(&REMOTE_LEFT, "reserved remote calls").as_ref().map_or(0, |left| left.load(Ordering::Relaxed)),
        // the response came during the computation of a federated request: nothing counts against the client
        "spared": SPARED.load(Ordering::Relaxed),
        // the `LOAD` documents received after the request was read: the bridge counts them against the client's quota
        "loaded_late": LOADED_LATE.load(Ordering::Relaxed),
        // what an update computed by GreyCat wrote: zero if no write call left, null if a call left without an
        // answer (the bridge then counts the whole reservation)
        "written": outcome.written.or_else(|| (!GREYCAT_WRITE_SENT.load(Ordering::Relaxed)).then_some(0)),
        "body": outcome.response.body.len(),
        // the GreyCat sessions opened during this computation go back to the bridge: the next child does not reconnect
        "reader_session": crate::ops::locked(&SESSIONS, "GreyCat sessions of the computation").0.clone(),
        "writer_session": crate::ops::locked(&SESSIONS, "GreyCat sessions of the computation").1.clone(),
    });
    let mut out = std::io::stdout().lock();
    let written = writeln!(out, "{head}")
        .and_then(|()| out.write_all(&outcome.response.body))
        .and_then(|()| out.flush());
    std::process::exit(i32::from(written.is_err()));
}

/// The request has been read (`protocol::read_ahead`): in a compute process, the bridge learns it, and this
/// process waits for its go-ahead to compute. Without a go-ahead (input closed), it stops without doing anything: the
/// bridge no longer has a response to wait for. No effect in the bridge itself.
pub fn read_done() {
    if !IN_CHILD.load(Ordering::Relaxed) {
        return;
    }
    crate::parse::all_read();
    // (the watchdog thread may already have answered: nothing more leaves)
    tell(READ);
    if agreed() == UNDER_LOCK {
        let most = Duration::from_millis(LOCK_MAX_MS.load(Ordering::Relaxed));
        *crate::ops::locked(&LOCK_UNTIL, "bound of the computation under the lock") =
            Some((Instant::now() + most, most));
    }
}

/// The line by which a child says it has read its request.
const READ: &str = "{\"read\":true}";
/// The lines by which a child says it is waiting for a `LOAD` document, then that it has received it, with its size
/// (`{"network":false,"bytes":N}`, zero for a document not received): the bridge counts it against the client's write
/// volume quota before letting the child go on.
const NETWORK_ON: &str = "{\"network\":true}";
const NETWORK_OFF: &str = "{\"network\":false,\"bytes\":";

/// The bytes of the `LOAD` documents this process received after its request was read, without telling the
/// bridge beforehand: returned in its header line, counted by the bridge at closing (`Outcome::loaded_late`).
static LOADED_LATE: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);

/// The received size a `NETWORK_OFF` line states, nothing for another line.
fn received(line: &[u8]) -> Option<u64> {
    number_after(line, NETWORK_OFF)
}

/// The number of a `{…:N}` line that starts with `start`, nothing for another line.
fn number_after(line: &[u8], start: &str) -> Option<u64> {
    let digits = line.strip_prefix(start.as_bytes())?.strip_suffix(b"}")?;
    (!digits.is_empty() && digits.iter().all(u8::is_ascii_digit))
        .then(|| std::str::from_utf8(digits).ok()?.parse().ok())
        .flatten()
}

/// The line by which a child asks the bridge to take from the client's quota the bytes of the changes it is about to
/// send to GreyCat, beyond what is already counted for the request (`{"writing":N}`). The bridge takes them and gives its
/// go-ahead, or stops the child with the quota refusal: nothing leaves.
const WRITING: &str = "{\"writing\":";

/// What is already counted against the quota for the request of this process and not yet used by a send: its body
/// (at least `ops::WRITE_FLOOR`) and the `LOAD` documents received. A send takes it first, then asks for the rest.
static PAID: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);

/// A write call of an update computed by GreyCat has left this process: without a response, what it wrote is not
/// known (`source::write_leaving`).
static GREYCAT_WRITE_SENT: AtomicBool = AtomicBool::new(false);

/// Notes that a write call computed by GreyCat is leaving. No effect in the bridge itself.
pub fn greycat_write_sent() {
    if IN_CHILD.load(Ordering::Relaxed) {
        GREYCAT_WRITE_SENT.store(true, Ordering::Relaxed);
    }
}

/// The bytes of the triples of a batch of changes: subject, predicate and object of each added or removed triple.
/// This is what the quota counts of what GreyCat writes; the same measure as GreyCat's for an update it computes
/// (`SpWrites`).
pub fn written_bytes(changes: &[crate::source::Change]) -> u64 {
    use crate::source::Change;
    changes
        .iter()
        .map(|change| match change {
            Change::Add(_, rows) | Change::Remove(_, rows) => rows
                .iter()
                .map(|row| (row.subject.len() + row.predicate.len() + row.object.len()) as u64)
                .sum(),
            Change::Create(_) | Change::Clear(_) | Change::Drop(_) => 0,
        })
        .sum()
}

/// Takes the bytes of a send from the client's quota, beyond what is already counted for the request: the bridge
/// decides, and stops this process if the quota is used up (nothing leaves). No effect in the bridge itself.
fn pay_for(bytes: u64) {
    if !IN_CHILD.load(Ordering::Relaxed) {
        return;
    }
    let paid = PAID.load(Ordering::Relaxed);
    if bytes <= paid {
        PAID.store(paid - bytes, Ordering::Relaxed);
        return;
    }
    tell(&format!("{WRITING}{}}}", bytes - paid));
    agreed();
    PAID.store(0, Ordering::Relaxed);
}
/// The go-ahead byte that says the write lock is taken: the computation then has its bound (`BRIDGE_WRITE_LOCK_HOLD_MAX_SECONDS`).
const UNDER_LOCK: u8 = b'L';

/// Writes a line to the bridge, unless the watchdog thread has already answered: nothing more leaves then, and this
/// thread waits for the end of the process.
fn tell(line: &str) {
    let mut out = std::io::stdout().lock();
    if ANSWERED.load(Ordering::SeqCst)
        || writeln!(out, "{line}").and_then(|()| out.flush()).is_err()
    {
        drop(out);
        loop {
            std::thread::sleep(Duration::from_secs(1));
        }
    }
}

/// Waits for one byte from the bridge: its go-ahead. Without a go-ahead (input closed), the process stops without doing anything.
fn agreed() -> u8 {
    let mut go = [0u8; 1];
    if !matches!(std::io::stdin().lock().read(&mut go), Ok(1)) {
        std::process::exit(0);
    }
    go[0]
}

/// Fetches a `LOAD` document through `fetch`. In a compute process that is reading its request, the bridge learns it:
/// it counts the write among those waiting for a document, or stops it if they are already too many, and does not
/// count the network time in the wait for the lock. Elsewhere, `fetch` only.
///
/// The size of the received document leaves with the end of the wait: the bridge counts it against the client's write
/// volume quota, and stops the child if the quota is used up. A document received after the request was read
/// (under the lock) is counted at closing, without a refusal (`LOADED_LATE`).
pub fn network(
    fetch: impl FnOnce() -> Result<crate::update::Loaded, String>,
) -> Result<crate::update::Loaded, String> {
    if !IN_CHILD.load(Ordering::Relaxed) {
        return fetch();
    }
    let size = |fetched: &Result<crate::update::Loaded, String>| {
        fetched
            .as_ref()
            .map_or(0, |(content, _)| content.len() as u64)
    };
    // (counted against the quota, the document pays in advance for what its triples will make GreyCat write)
    if crate::parse::done() {
        let fetched = fetch();
        LOADED_LATE.fetch_add(size(&fetched), Ordering::Relaxed);
        PAID.fetch_add(size(&fetched), Ordering::Relaxed);
        return fetched;
    }
    tell(NETWORK_ON);
    let fetched = fetch();
    tell(&format!("{NETWORK_OFF}{}}}", size(&fetched)));
    agreed();
    PAID.fetch_add(size(&fetched), Ordering::Relaxed);
    fetched
}

/// The computation under the write lock: 0 while it computes, 1 during the send of the changes to GreyCat, 2 when the
/// watchdog thread has stopped it. The move from 0 to 1 or to 2 happens once: stopped, the computation sends nothing;
/// once left, the send is not cut.
static LOCK_PHASE: std::sync::atomic::AtomicU8 = std::sync::atomic::AtomicU8::new(0);
/// The instant beyond which the computation under the lock is stopped, and its bound (`BRIDGE_WRITE_LOCK_HOLD_MAX_SECONDS`).
static LOCK_UNTIL: Mutex<Option<(Instant, Duration)>> = Mutex::new(None);
static LOCK_MAX_MS: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);

/// The rate of sending changes to GreyCat that the bridge counts, as time per triple and per triple byte (subject,
/// predicate, object written). On an Apple M4 Mac, an upload by `PUT /store` into a new graph, reading and
/// computation included, takes GreyCat 8.4.666 (`GC_CACHE=1GB`, `GREYCAT_WORKERS=2`) up to 3.8 s for 100,000 short
/// triples (44 bytes), 10.4 s for 400,000, 8.0 s for 20,000 triples of 2,000 bytes (40 MB), and 12.6 s for 200,000
/// triples with twenty predicates and language-tagged literals (104 bytes, 20.9 MB).
///
/// Triples of the last form cost the most. The bridge counts 40 µs per triple and 200 ns per byte: 12.2 s for that
/// form, and more than GreyCat takes for every other one. With the default bound (10 s), an admitted write sends at
/// most 160,000 to 200,000 ordinary triples, or 45 MB of long literals, below the 600,000 triples beyond which the
/// duration stops following a straight line (one million triples take 67 to 90 s).
///
/// A long IRI costs more than a literal of the same size (key formatting, two SHA-256 passes, dictionary). 20,000
/// triples whose subject or object is a 2,000-byte IRI (40 MB, counted 8.9 s) take 11.8 s, against 4.4 s for long
/// literals: 280 ns per IRI byte against 90. The bytes of an IRI or of a blank node beyond its first 64 therefore
/// count three times as much (`SEND_NANOS_PER_LONG_IRI_BYTE`), the margin of long literals. Short terms keep the same
/// count.
pub const SEND_MICROS_PER_TRIPLE: u64 = 40;
pub const SEND_NANOS_PER_BYTE: u64 = 200;
pub const SEND_NANOS_PER_LONG_IRI_BYTE: u64 = 600;
/// The bytes of an IRI counted at the price of other bytes.
pub const SEND_SHORT_IRI: usize = 64;
/// A `Create`, `Clear` or `Drop` change costs GreyCat a graph to create, empty or remove, so it counts: an 11-byte
/// `CLEAR NAMED` over many graphs is one `Clear` per graph, and without this count it would be estimated at 0 s while
/// holding the lock for as long as GreyCat takes. On an Apple M4 Mac, with GreyCat 8.4.666 and `GREYCAT_WORKERS=2`,
/// through a direct call to `load_api::apply_within`, a `clear` takes up to 50 µs (200,000 in 10.1 s), a `drop` 25 µs
/// and a `create` 12 µs. The bridge counts 60 µs per change, above the costliest: 200,000 are counted 12 s and refused
/// under the default bound.
pub const SEND_MICROS_PER_GRAPH_CHANGE: u64 = 60;

/// The time a send of these changes is counted to take (`SEND_MICROS_PER_TRIPLE`, `SEND_NANOS_PER_BYTE`,
/// `SEND_NANOS_PER_LONG_IRI_BYTE`, `SEND_MICROS_PER_GRAPH_CHANGE`).
pub fn send_estimate(changes: &[crate::source::Change]) -> Duration {
    use crate::source::Change;
    // a literal starts with a quotation mark; any other term is an IRI or a blank node
    let long_iri = |term: &str| {
        if term.starts_with('"') {
            0
        } else {
            term.len().saturating_sub(SEND_SHORT_IRI) as u64
        }
    };
    let (mut triples, mut bytes, mut long, mut graphs) = (0u64, 0u64, 0u64, 0u64);
    for change in changes {
        match change {
            Change::Add(_, rows) | Change::Remove(_, rows) => {
                triples += rows.len() as u64;
                bytes += rows
                    .iter()
                    .map(|row| (row.subject.len() + row.predicate.len() + row.object.len()) as u64)
                    .sum::<u64>();
                long += rows
                    .iter()
                    .map(|row| {
                        long_iri(&row.subject) + long_iri(&row.predicate) + long_iri(&row.object)
                    })
                    .sum::<u64>();
            }
            Change::Create(_) | Change::Clear(_) | Change::Drop(_) => graphs += 1,
        }
    }
    Duration::from_nanos(
        graphs
            .saturating_mul(SEND_MICROS_PER_GRAPH_CHANGE * 1000)
            .saturating_add(triples.saturating_mul(SEND_MICROS_PER_TRIPLE * 1000))
            .saturating_add(bytes.saturating_mul(SEND_NANOS_PER_BYTE))
            .saturating_add(
                long.saturating_mul(SEND_NANOS_PER_LONG_IRI_BYTE - SEND_NANOS_PER_BYTE),
            ),
    )
}

/// Sends changes to GreyCat through `send`, a single call. In a compute process, the watchdog thread can no longer stop
/// the computation once the send has left; if it stopped it before, nothing leaves. A send refused as a conflicting
/// write (409: nothing was written) hands control back to the computation, which replays it, under the same bound.
///
/// Under the write lock, the send counts within the bound (`BRIDGE_WRITE_LOCK_HOLD_MAX_SECONDS`): its duration is estimated before it
/// leaves (`send_estimate`). If the computation already done plus the estimated send exceeds the bound, nothing leaves:
/// 413, the lock is released. Without this estimate, a 43.8 MB upload (a million short triples) would hold the lock
/// for its whole send, several times the bound.
///
/// The bridge never cuts a send that has left: GreyCat applies it in one transaction, and cutting it midway would leave
/// a write the bridge does not know to be done or not. GreyCat is what stops it: the send carries the time left under
/// the bound (`time_left_under_lock`), and `load_api::apply_within` reads this deadline at each change (`create`,
/// `clear` and `drop` included), in the loops over its rows, and in the splitting and writing of the words of a text.
/// Past the deadline, GreyCat writes nothing of the call, and the bridge returns 413 and releases the lock. This
/// deadline covers what the estimate does not see: two GreyCat loops costing "triples times the size of a list" would
/// hold the lock far beyond the bound for an 82-byte update.
pub fn sending(
    changes: &[crate::source::Change],
    send: impl FnOnce() -> Result<(), crate::source::SourceError>,
) -> Result<(), crate::source::SourceError> {
    // an IRI longer than its ceiling: nothing leaves, the request receives 400 (`protocol::write_held_off`)
    if let Some(refused) = crate::source::too_long(changes, crate::source::iri_max()) {
        return Err(crate::source::SourceError(refused));
    }
    if !IN_CHILD.load(Ordering::Relaxed) {
        return send();
    }
    let bound = *crate::ops::locked(&LOCK_UNTIL, "bound of the computation under the lock");
    if let Some((until, most)) = bound {
        let estimate = send_estimate(changes);
        if Instant::now() + estimate > until
            && LOCK_PHASE
                .compare_exchange(0, 2, Ordering::SeqCst, Ordering::SeqCst)
                .is_ok()
        {
            answer_and_exit(stopped(413, too_big_to_send(most, estimate)));
        }
    }
    // The bytes of the triples GreyCat is about to write or remove, taken from the client's quota before the send:
    // beyond it, the bridge stops this process with its refusal, and nothing leaves.
    let bytes = written_bytes(changes);
    pay_for(bytes);
    if LOCK_PHASE
        .compare_exchange(0, 1, Ordering::SeqCst, Ordering::SeqCst)
        .is_err()
    {
        // the watchdog thread has stopped the computation and is answering: nothing leaves
        loop {
            std::thread::sleep(Duration::from_secs(1));
        }
    }
    let sent = send();
    if let (Err(refused), Some((_, most))) = (&sent, bound)
        && protocol::stopped_by_greycat_deadline(&refused.0)
    {
        answer_and_exit(stopped(413, too_long_in_greycat(most)));
    }
    if sent
        .as_ref()
        .is_err_and(|refused| matches!(protocol::write_held_off(&refused.0), Some((409, _))))
    {
        LOCK_PHASE.store(0, Ordering::SeqCst);
        // nothing is written: the replay uses what is already paid
        PAID.fetch_add(bytes, Ordering::Relaxed);
    }
    sent
}

/// The time left under the bound of the write lock, in milliseconds: the deadline the send of the changes carries to
/// GreyCat (`load_api::apply_within`). 0 outside the lock (no deadline), at least 1 under it.
pub fn time_left_under_lock() -> u64 {
    let Some((until, _)) =
        *crate::ops::locked(&LOCK_UNTIL, "bound of the computation under the lock")
    else {
        return 0;
    };
    let left = until.saturating_duration_since(Instant::now()).as_millis();
    u64::try_from(left).unwrap_or(u64::MAX).max(1)
}

/// The refusal of a write that GreyCat stopped at the deadline of the send.
pub const STOPPED_IN_GREYCAT: &str = "write too long to apply in GreyCat under the write lock";

fn too_long_in_greycat(most: Duration) -> String {
    format!(
        "{STOPPED_IN_GREYCAT}: GreyCat stopped it when the computation and the send reached {} s (BRIDGE_WRITE_LOCK_HOLD_MAX_SECONDS). Nothing was written, and the lock is released to the other writes. Sending the same write again would get the same refusal: split it into smaller writes, or load large volumes with the loading tools (bulk load, load_api).",
        most.as_secs()
    )
}

/// The refusal of a write whose estimated send to GreyCat would exceed the bound of the lock.
pub const TOO_BIG_UNDER_LOCK: &str = "write too large to be sent to GreyCat under the write lock";

fn too_big_to_send(most: Duration, estimate: Duration) -> String {
    format!(
        "{TOO_BIG_UNDER_LOCK}: its send is estimated at {:.1} s, and the computation and the send under the lock never exceed {} s (BRIDGE_WRITE_LOCK_HOLD_MAX_SECONDS). Nothing was written, and the lock is released to the other writes. Send it in several parts, or load large volumes with the loading tools (bulk load, load_api).",
        estimate.as_secs_f64(),
        most.as_secs()
    )
}

/// The bound of the computation under the lock, if it has passed and nothing has left: the computation is then stopped
/// (the move to 2 prevents any send). Read by the watchdog thread.
fn lock_over() -> Option<Duration> {
    let (until, most) =
        (*crate::ops::locked(&LOCK_UNTIL, "bound of the computation under the lock"))?;
    (Instant::now() >= until
        && LOCK_PHASE
            .compare_exchange(0, 2, Ordering::SeqCst, Ordering::SeqCst)
            .is_ok())
    .then_some(most)
}

/// The refusal of a write whose computation exceeded its bound under the write lock.
pub const TOO_LONG_UNDER_LOCK: &str = "write too costly to compute under the write lock";

fn too_long_under_lock(most: Duration) -> String {
    format!(
        "{TOO_LONG_UNDER_LOCK}: its computation exceeded {} s (BRIDGE_WRITE_LOCK_HOLD_MAX_SECONDS). Nothing was written, and the lock is released to the other writes. Sending the same write again would get the same refusal: split it into smaller writes, or load large volumes with the loading tools (bulk load, load_api).",
        most.as_secs()
    )
}

fn text_of(value: &Value, name: &str) -> Option<String> {
    value[name].as_str().map(str::to_owned)
}

/// The child process: reads a request on its input, computes it, writes the response on its output, and stops.
pub fn child(bridge: Bridge) -> ! {
    let bridge = std::sync::Arc::new(bridge);
    IN_CHILD.store(true, Ordering::Relaxed);
    crate::mem::harden();
    // A stop signal sent to the whole group does not kill the computation: the bridge decides (it lets it finish, or kills it).
    // SAFETY: `signal` with SIG_IGN only ignores these signals for this process.
    unsafe {
        libc::signal(libc::SIGTERM, libc::SIG_IGN);
        libc::signal(libc::SIGINT, libc::SIG_IGN);
        libc::signal(libc::SIGHUP, libc::SIG_IGN);
        // the bridge signals through this that the client has left: the watchdog thread then returns what was counted
        libc::signal(
            libc::SIGUSR1,
            told_gone as extern "C" fn(libc::c_int) as libc::sighandler_t,
        );
    }
    // If the bridge disappears, this process has nobody left to answer: it stops instead of computing for nothing.
    // SAFETY: `getppid` only reads the parent process's number.
    let parent = unsafe { libc::getppid() };
    std::thread::spawn(move || {
        loop {
            std::thread::sleep(Duration::from_millis(100));
            // SAFETY: as above.
            if unsafe { libc::getppid() } != parent {
                std::process::exit(1);
            }
        }
    });
    let mut input = std::io::stdin().lock();
    let mut line = String::new();
    let read = input
        .read_line(&mut line)
        .ok()
        .and_then(|_| serde_json::from_str::<Value>(&line).ok());
    let Some(head) = read else {
        answer_and_exit(outcome_of(
            500,
            "internal bridge error: request unreadable by the compute process",
        ))
    };
    // Fail fast: a field missing from the request passed by the bridge is a bridge error, reported as such. Read as
    // zero, an instant at zero would see no expired token, and a body of size zero would be read empty.
    let unreadable = |what: &str| -> ! {
        answer_and_exit(outcome_of(
            500,
            format!("internal bridge error: request unreadable by the compute process ({what})"),
        ))
    };
    let number = |name: &str| {
        head[name]
            .as_u64()
            .unwrap_or_else(|| unreadable(&format!("{name} missing")))
    };
    if head["job"].as_str() == Some("token") {
        let now = number("now_s");
        let mut token = Vec::new();
        if let Err(e) = input.take(64 << 10).read_to_end(&mut token) {
            unreadable(&format!("token: {e}"));
        }
        identity_child(&bridge, &token, now);
    }
    drop(input);
    // its reads are timed and guarded (see `protocol::read_ahead`)
    crate::parse::timed_here(u64::try_from(bridge.config.read_max.as_millis()).unwrap_or(u64::MAX));
    LOCK_MAX_MS.store(
        u64::try_from(bridge.config.lock_max.as_millis()).unwrap_or(u64::MAX),
        Ordering::Relaxed,
    );
    let body_size =
        usize::try_from(number("body")).unwrap_or_else(|_| unreadable("body too large"));
    // the body of a write is already counted against the quota, at least `WRITE_FLOOR` (`listen.rs`)
    PAID.store(
        (body_size as u64).max(crate::ops::WRITE_FLOOR),
        Ordering::Relaxed,
    );
    // the instant the request arrived in the bridge: the time already spent counts in its deadline
    // (a duration longer than the machine's uptime: the oldest instant the clock can express)
    let started = Instant::now()
        .checked_sub(Duration::from_millis(number("elapsed_ms")))
        .unwrap_or_else(Instant::now);
    let call = Call::carried(&head, started).unwrap_or_else(|missing| unreadable(&missing));
    DOCUMENT.store(call.writes_document(), Ordering::Relaxed);
    bridge.source.take_sessions(
        text_of(&head, "reader_session"),
        text_of(&head, "writer_session"),
    );
    let account = text_of(&head, "account");
    // the bridge's deadline, until the handling notes its own (a token may lower it)
    deadline_is(
        bridge
            .config
            .request_time
            .and_then(|time| started.checked_add(time)),
    );
    // the watchdog thread: it stops the process at the deadline or at the memory ceiling, whether the computation checks or not
    let per_minute = bridge.config.federation_per_minute;
    std::thread::spawn(move || {
        loop {
            std::thread::sleep(Duration::from_millis(2));
            let now = Instant::now();
            let stopped_by_remote =
                crate::ops::locked(&STOPPED_BY_REMOTE, "failure of a SERVICE block").take();
            if let Some((status, message)) = stopped_by_remote {
                // (429: the client's ceiling of federated calls, as `Bridge::handle` states it; the bridge replaces this delay)
                answer_and_exit(Outcome {
                    retry_after: (status == 429).then(|| 60u64.div_ceil(per_minute.max(1))),
                    ..stopped(status, message)
                });
            }
            if token_over() {
                answer_and_exit(outcome_of(403, crate::tokens::TOO_HEAVY));
            }
            if let Some(allowed) = crate::parse::over() {
                // a `LOAD` document is served by a third party: 502, which does not count against the client
                if crate::parse::third_party() {
                    answer_and_exit(stopped(502, crate::parse::too_costly_document(allowed)));
                }
                answer_and_exit(stopped(400, crate::parse::too_costly(allowed)));
            }
            // 413: the same write sent again would get the same refusal (a 503 or a 504 invites a resend, and each
            // resend would take the lock again for the whole bound)
            if let Some(most) = lock_over() {
                answer_and_exit(stopped(413, too_long_under_lock(most)));
            }
            let deadline = *crate::ops::locked(&HARD_DEADLINE, "deadline of the computation");
            if deadline.is_some_and(|deadline| now >= deadline + GRACE) {
                answer_and_exit(stopped(
                    504,
                    format!(
                        "the query failed: {}: the request has reached its maximum duration",
                        crate::source::TOO_LONG
                    ),
                ));
            }
            if crate::mem::over_anywhere() {
                // the computation thread is stopped before exceeding its ceiling (see `mem::held_back`): nothing to wait for
                answer_and_exit(stopped(
                    500,
                    format!(
                        "the query failed: {}: {}",
                        crate::source::TOO_MUCH,
                        crate::mem::too_big(DOCUMENT.load(Ordering::Relaxed))
                    ),
                ));
            }
            if GONE.load(Ordering::Relaxed) {
                answer_and_exit(stopped(499, "client gone during the computation"));
            }
        }
    });
    let work = {
        let bridge = std::sync::Arc::clone(&bridge);
        move || {
            // from the start, before the token check: nothing in this process exceeds the memory ceiling
            let _memory = crate::mem::watch(bridge.config.memory_max, None);
            // the body is read here, under this ceiling: a large document counts in the memory of its request
            let mut body = vec![0u8; body_size];
            if std::io::stdin().lock().read_exact(&mut body).is_err() {
                return outcome_of(
                    500,
                    "internal bridge error: body unreadable by the compute process",
                );
            }
            let body = bytes::Bytes::from(body);
            let handling = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                bridge.handle(
                    &call,
                    account,
                    &body,
                    spareval::CancellationToken::new(),
                    None,
                )
            }));
            // the sessions are read before taking the lock: nothing is allocated while it is held, so the watchdog
            // thread cannot wait for it behind a thread stopped by the memory ceiling
            let held = bridge.source.sessions();
            *crate::ops::locked(&SESSIONS, "GreyCat sessions of the computation") = held;
            handling.unwrap_or_else(|_| outcome_of(500, "internal bridge error"))
        }
    };
    // a thread that fails to start is reported in the bridge's log (this process's error output goes there); a panic
    // has already written its message there
    let outcome = match std::thread::Builder::new()
        .stack_size(crate::WORKER_STACK)
        .spawn(work)
    {
        Ok(running) => running.join().ok(),
        Err(e) => {
            crate::ops::warn(&format!("computation thread could not be started: {e}"));
            None
        }
    };
    answer_and_exit(outcome.unwrap_or_else(|| outcome_of(500, "internal bridge error")))
}

/// The memory and the time given to reading the name of a token.
const IDENTITY_MEMORY: u64 = 32 << 20;
/// The wall-clock time given to reading the name of a token, and its processor time.
const IDENTITY_TIME: Duration = Duration::from_secs(3);
const IDENTITY_CPU_MS: u64 = 500;
/// The processor time given to checking a token for a request, and its wall-clock time at worst.
/// The cut is based on the process's own work, which does not depend on the load of others: by the clock, an honest
/// token could be cut on a saturated machine.
const TOKEN_CPU_MS: u64 = 1000;
const TOKEN_WALL: Duration = Duration::from_secs(5);
/// Beyond this processor time, the computation of a token counts as heavy, whether it succeeded or not, and whatever
/// the client received. An honest token takes a few milliseconds.
pub const HEAVY_MS: u64 = 250;
/// The token check running in this child process, while it lasts: the processor time already taken at its start, and
/// its instant.
static TOKEN_PHASE: Mutex<Option<(u64, Instant)>> = Mutex::new(None);
/// The processor time taken by the token checks finished in this child process, in milliseconds.
static TOKEN_COST: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);

/// The processor time taken by this process since its launch, in milliseconds.
pub fn cpu_ms() -> u64 {
    let mut spent = libc::timespec {
        tv_sec: 0,
        tv_nsec: 0,
    };
    // SAFETY: `clock_gettime` only writes into the structure passed, which lives until the end of the call.
    if unsafe { libc::clock_gettime(libc::CLOCK_PROCESS_CPUTIME_ID, &mut spent) } != 0 {
        return 0;
    }
    u64::try_from(spent.tv_sec)
        .unwrap_or(0)
        .saturating_mul(1000)
        .saturating_add(u64::try_from(spent.tv_nsec).unwrap_or(0) / 1_000_000)
}

/// The check of a token starts: it runs rules written by its holder. The library cannot stop a rule in the middle of a
/// round: the watchdog thread cuts it. No effect in the bridge.
pub fn token_check_begins() {
    *crate::ops::locked(&TOKEN_PHASE, "token check") = Some((cpu_ms(), Instant::now()));
}

/// The check of the token is finished: its cost is kept, to report it to the bridge with the response.
pub fn token_check_ends() {
    let ended = crate::ops::locked(&TOKEN_PHASE, "token check").take();
    if let Some((began, _)) = ended {
        TOKEN_COST.fetch_add(cpu_ms().saturating_sub(began), Ordering::Relaxed);
    }
}

/// What the token checks have cost this process so far, the running one included.
fn token_cost() -> u64 {
    let running = crate::ops::locked(&TOKEN_PHASE, "token check")
        .map_or(0, |(began, _)| cpu_ms().saturating_sub(began));
    TOKEN_COST.load(Ordering::Relaxed).saturating_add(running)
}

/// True if the running check has exceeded what it is given.
fn token_over() -> bool {
    crate::ops::locked(&TOKEN_PHASE, "token check").is_some_and(|(began, since)| {
        cpu_ms().saturating_sub(began) >= TOKEN_CPU_MS || since.elapsed() >= TOKEN_WALL
    })
}

/// The "token" job of the child process: read the name and the own rate of a token whose signature the bridge has
/// already verified. The token's rules run here, under a hard ceiling of memory and duration.
fn identity_child(bridge: &std::sync::Arc<Bridge>, token: &[u8], now: u64) -> ! {
    deadline_is(Some(Instant::now() + IDENTITY_TIME));
    std::thread::spawn(|| {
        loop {
            std::thread::sleep(Duration::from_millis(2));
            if crate::mem::over_anywhere()
                || cpu_ms() >= IDENTITY_CPU_MS
                || crate::ops::locked(&HARD_DEADLINE, "deadline of the computation")
                    .is_some_and(|deadline| Instant::now() >= deadline)
            {
                answer_and_exit(outcome_of(401, crate::tokens::TOO_HEAVY));
            }
        }
    });
    let bridge = std::sync::Arc::clone(bridge);
    let token = String::from_utf8_lossy(token).into_owned();
    let work = move || {
        let _memory = crate::mem::watch(IDENTITY_MEMORY, None);
        bridge.identity_of(&token, now)
    };
    let found = match std::thread::Builder::new().spawn(work) {
        Ok(running) => running.join().ok().flatten(),
        Err(e) => {
            crate::ops::warn(&format!("token reading thread could not be started: {e}"));
            None
        }
    };
    match found {
        Some(Ok((user, rate))) => answer_and_exit(outcome_of(
            200,
            json!({"user": user, "rate": rate, "cpu_ms": cpu_ms()}).to_string(),
        )),
        // the reason for the refusal goes back to the bridge, which returns it to the holder
        Some(Err(reason)) => answer_and_exit(outcome_of(401, reason)),
        None => answer_and_exit(outcome_of(401, "token refused")),
    }
}

/// What a token says about its holder: its name, the rate set by the issuer, and the processor time the reading cost.
pub struct Named {
    pub user: String,
    pub rate: Option<u64>,
    pub cost_ms: u64,
}

/// A token whose name was not returned: the computation exceeded the limits (`heavy`), or the token is refused for a
/// reason to return to the holder.
pub struct Unnamed {
    pub heavy: bool,
    pub reason: Option<String>,
    /// The bridge could not have the token read (compute process could not be launched): the reason, for the log.
    /// The client receives 500, not a refusal of its token.
    pub internal: Option<String>,
    /// The system refused to launch the reading process for now (`NotLaunched::Busy`): the reason, for the log. The
    /// client receives 503 with `Retry-After`, nothing is judged about its token.
    pub busy: Option<String>,
}

/// Has a child process read the name and the rate of a token. `now`: the instant, in seconds since 1970.
pub fn identity(token: &str, now: u64) -> Result<Named, Unnamed> {
    let silent = || Unnamed {
        heavy: false,
        reason: None,
        internal: None,
        busy: None,
    };
    let head = json!({"job": "token", "body": token.len(), "now_s": now});
    let last = Instant::now() + IDENTITY_TIME + KILLED_AFTER;
    let (answered, ended, killed) = exchange(
        &head,
        bytes::Bytes::copy_from_slice(token.as_bytes()),
        Some(last),
        None,
        None,
        "token reading process",
    )
    .map_err(|not| match not {
        NotLaunched::Busy(what) => Unnamed {
            busy: Some(format!("token reading process: {what}")),
            ..silent()
        },
        NotLaunched::Broken(what) => Unnamed {
            internal: Some(format!("token reading process: {what}")),
            ..silent()
        },
    })?;
    if killed.is_some() {
        return Err(Unnamed {
            heavy: true,
            ..silent()
        });
    }
    // A process that stops without a response may have been stopped by the token itself (stack exhausted by its rules):
    // the token stays refused, and the log records it.
    let (outcome, _, _) = read_outcome(answered).ok_or_else(|| {
        crate::ops::warn(&format!(
            "token reading process: stopped without a readable answer ({ended}): token refused"
        ));
        silent()
    })?;
    if outcome.response.status != 200 {
        let heavy = outcome
            .response
            .body
            .starts_with(crate::tokens::TOO_HEAVY.as_bytes());
        // only the reasons the bridge writes itself are returned as they are
        let said = String::from_utf8_lossy(&outcome.response.body).into_owned();
        let reason = [crate::tokens::RATE_ADDED, crate::tokens::EXPIRED]
            .into_iter()
            .find(|known| said == *known)
            .map(str::to_owned);
        return Err(Unnamed {
            heavy,
            reason,
            ..silent()
        });
    }
    // the response is written by the bridge itself (`identity_child`): a missing field is a bridge error
    let broken = |what: &str| Unnamed {
        internal: Some(format!("token reading process: response without {what}")),
        ..silent()
    };
    let found: Value =
        serde_json::from_slice(&outcome.response.body).map_err(|_| broken("readable JSON"))?;
    Ok(Named {
        user: found["user"]
            .as_str()
            .ok_or_else(|| broken("name"))?
            .to_owned(),
        rate: found["rate"].as_u64(),
        cost_ms: found["cpu_ms"]
            .as_u64()
            .ok_or_else(|| broken("processor time"))?,
    })
}

/// What a child returned: its header line, its body, and what this body took from the bridge's budget.
#[derive(Default)]
struct Answered {
    head: Vec<u8>,
    body: Vec<u8>,
    held: Option<crate::ops::Held>,
    /// The bridge's budget had no room for the body: it was not read. Says whether coming back may help.
    no_room: Option<crate::ops::NoRoom>,
}

/// Where a body returned by a child takes its room: the bridge's budget, and the client.
struct Taking {
    budget: std::sync::Arc<crate::ops::Budget>,
    client: String,
    /// The keys under which the client's share is counted (`Caller::keys`).
    shares: Vec<String>,
}

/// The response of a child, header line included: for tests.
#[cfg(test)]
fn read_answer(output: impl Read, budget: Option<&Taking>) -> Answered {
    let mut output = std::io::BufReader::new(output);
    let mut head = Vec::new();
    let _ = output.read_until(b'\n', &mut head);
    answer_after(head, output, budget)
}

/// Reads what a child writes: a header line (already read, `head`) that announces the size of the body, then the body.
/// The room for the body is taken from the budget BEFORE reading it: the bridge never holds in memory a response it has
/// no room to send. Without room, the response is not read, and the request is refused at once.
fn answer_after(head: Vec<u8>, output: impl BufRead, budget: Option<&Taking>) -> Answered {
    let mut answered = Answered {
        head,
        body: Vec::new(),
        held: None,
        no_room: None,
    };
    if answered.head.is_empty() {
        return answered;
    }
    let announced = serde_json::from_slice::<Value>(&answered.head)
        .ok()
        .and_then(|head| head["body"].as_u64())
        .unwrap_or(0);
    if let (Some(taking), true) = (budget, announced > 64 << 10) {
        match taking
            .budget
            .try_take_as(&taking.client, &taking.shares, announced)
        {
            Ok(held) => answered.held = Some(held),
            Err(why) => {
                answered.no_room = Some(why);
                return answered;
            }
        }
    }
    // the announced size bounds the read: a child does not make the bridge read more than it said
    let _ = output.take(announced).read_to_end(&mut answered.body);
    answered
}

/// What a child says: it has read its request and waits for the bridge's go-ahead, it waits for a `LOAD` document, it
/// has received it (its size), or it has finished. `Refused` does not come from the child: the bridge stopped it while
/// it waited for a document (too many writes already wait for one, or the document exceeds the client's write volume
/// quota), with the response to return.
enum Said {
    Read,
    Leaving,
    Received(u64),
    Writing(u64),
    Answered(Answered),
    Refused(Outcome),
}

/// What the bridge learns from a write that fetches a `LOAD` document: it is leaving, or it has received it. Or else it
/// is about to send its changes to GreyCat, which will write these bytes beyond what is already counted for it.
pub enum Seated {
    Leaving,
    Received(u64),
    Writing(u64),
}

/// A launched child process: what it says arrives through `said`, the go-ahead to compute leaves through `go`. Dropped
/// without having been waited for, it is killed: the bridge expects nothing more from it.
struct Launched {
    child: std::process::Child,
    /// Each byte sent here goes onto the child's input: a go-ahead.
    go: Option<mpsc::Sender<u8>>,
    said: mpsc::Receiver<Said>,
    waited: bool,
}

impl Drop for Launched {
    fn drop(&mut self) {
        if !self.waited {
            let _ = self.child.kill();
            let _ = self.child.wait();
        }
    }
}

impl Launched {
    /// Waits for the end of the child, and says how it ended.
    fn ended(&mut self) -> String {
        self.waited = true;
        self.child
            .wait()
            .map_or_else(|e| format!("unknown end: {e}"), |status| status.to_string())
    }
}

/// Why a child process was not launched. The reason is for the bridge's log, never for the client.
#[derive(Debug, PartialEq, Eq)]
pub enum NotLaunched {
    /// The system refuses for now: too many processes (`EAGAIN`), out of memory (`ENOMEM`), no descriptors left for the
    /// pipes (`EMFILE`, `ENFILE`). A passing saturation: the client receives 503 with `Retry-After`. The bridge does not
    /// retry by itself: under heavy load, a new attempt would add to it.
    Busy(String),
    /// The bridge itself is at fault (program not found, pipes missing): coming back would change nothing, 500.
    Broken(String),
}

impl NotLaunched {
    /// Classifies the launch failure: only the system errors that say "not now" are a saturation.
    fn of(e: &std::io::Error) -> Self {
        let what = format!("launch impossible: {e}");
        if matches!(
            e.raw_os_error(),
            Some(libc::EAGAIN | libc::ENOMEM | libc::EMFILE | libc::ENFILE)
        ) {
            NotLaunched::Busy(what)
        } else {
            NotLaunched::Broken(what)
        }
    }
}

/// The refusal of a write that would fetch a `LOAD` document when half of the read places already wait for one.
pub const LOADS_BUSY: &str = "too many writes are already waiting for a LOAD document: come back in a moment. They hold no more than half of the read places (BRIDGE_CONCURRENT_REQUESTS). Nothing was written.\n";

/// The message of a request whose compute process could not be launched for lack of system resources.
pub const NOT_LAUNCHED: &str = "the system is saturated: it could not launch the computation of this request (too many processes or out of memory). Come back in a moment. Nothing was written.\n";

/// The next launches the bridge refuses as a saturated system would (`EAGAIN`): test setting
/// `BRIDGE_TEST_LAUNCH_REFUSALS`, read at start-up. Zero outside tests.
static REFUSED_FOR_TESTS: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);

/// Sets the number of launches to refuse (`BRIDGE_TEST_LAUNCH_REFUSALS`). Called at the bridge's start-up only.
pub fn refuse_launches_for_tests(count: u64) {
    REFUSED_FOR_TESTS.store(count, Ordering::SeqCst);
}

/// Launches a child process and passes it a header and a body. Its input is written and its output read by two
/// threads of its own: the thread that waits for it watches the deadline and the client's departure from start to
/// finish, even if the child does not read what is sent to it.
fn launch(
    head: &Value,
    body: bytes::Bytes,
    budget: Option<Taking>,
    named: &str,
) -> Result<Launched, NotLaunched> {
    let program = std::env::current_exe()
        .map_err(|e| NotLaunched::Broken(format!("program not found: {e}")))?;
    if REFUSED_FOR_TESTS
        .try_update(Ordering::SeqCst, Ordering::SeqCst, |left| {
            left.checked_sub(1)
        })
        .is_ok()
    {
        return Err(NotLaunched::of(&std::io::Error::from_raw_os_error(
            libc::EAGAIN,
        )));
    }
    let mut child = Command::new(program)
        .arg("compute")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(|e| NotLaunched::of(&e))?;
    let (Some(mut input), Some(output), Some(errors)) =
        (child.stdin.take(), child.stdout.take(), child.stderr.take())
    else {
        let _ = child.kill();
        let _ = child.wait();
        return Err(NotLaunched::Broken("child pipes missing".into()));
    };
    let head = format!("{head}\n");
    let (go, agreed) = mpsc::channel::<u8>();
    let (told, said) = mpsc::channel();
    std::thread::spawn(move || {
        if input
            .write_all(head.as_bytes())
            .and_then(|()| input.write_all(&body))
            .and_then(|()| input.flush())
            .is_ok()
        {
            while let Ok(byte) = agreed.recv() {
                if input
                    .write_all(&[byte])
                    .and_then(|()| input.flush())
                    .is_err()
                {
                    break;
                }
            }
        }
        // (go-ahead withdrawn: the input closes, the child stops without doing anything)
    });
    std::thread::spawn(move || {
        let mut output = std::io::BufReader::new(output);
        let mut head = Vec::new();
        loop {
            head.clear();
            let _ = output.read_until(b'\n', &mut head);
            let line = head.trim_ascii_end();
            let said = if line == READ.as_bytes() {
                Said::Read
            } else if line == NETWORK_ON.as_bytes() {
                Said::Leaving
            } else if let Some(bytes) = received(line) {
                Said::Received(bytes)
            } else if let Some(bytes) = number_after(line, WRITING) {
                Said::Writing(bytes)
            } else {
                break;
            };
            if told.send(said).is_err() {
                return;
            }
        }
        let _ = told.send(Said::Answered(answer_after(head, output, budget.as_ref())));
    });
    // The child's error output goes through this thread, not straight through the bridge's: if the bridge's reader does
    // not read, the child would stay blocked on a trace line until the deadline of its request.
    let named = named.to_owned();
    std::thread::spawn(move || forward(errors, &named));
    Ok(Launched {
        child,
        go: Some(go),
        said,
        waited: false,
    })
}

/// What the bridge does with a request that fetches a `LOAD` document, then has received it. `Err`: the response to
/// return, and the child is stopped without writing anything (on leaving: too many writes already wait for a document;
/// on receipt: the document exceeds the client's write volume quota).
pub type Seat<'a> = &'a dyn Fn(Seated) -> Result<(), Outcome>;

/// Waits for what the child says, and the status to return if the bridge killed it (499: client gone, 504: deadline,
/// 503 and 500: no room left for its response). `Said::Read` is only returned if the child was not killed. Nothing:
/// the child finished without saying anything. A network wait goes through `seat`, on leaving and on return, before
/// letting the child go on; without `seat`, the child goes on at once.
// The error of a `seat` is the response to the client (`Outcome`), built once, on the refusal path: boxing it would
// add an allocation and change every caller, for nothing.
#[allow(clippy::result_large_err)]
fn wait(
    launched: &mut Launched,
    last: Option<Instant>,
    gone: Option<&spareval::CancellationToken>,
    killed: &mut Option<u16>,
    seat: Option<Seat<'_>>,
) -> Option<Said> {
    // When the client has left, the child is notified, and has a moment to return what it counted before being killed.
    let mut told: Option<Instant> = None;
    loop {
        match launched.said.recv_timeout(Duration::from_millis(20)) {
            Ok(Said::Read) if killed.is_none() => return Some(Said::Read),
            Ok(Said::Read | Said::Refused(_)) => {}
            Ok(Said::Leaving) => {
                if let (None, Some(seat)) = (*killed, seat)
                    && let Err(refused) = seat(Seated::Leaving)
                {
                    let _ = launched.child.kill();
                    return Some(Said::Refused(refused));
                }
            }
            Ok(Said::Received(bytes)) => {
                if let (None, Some(seat)) = (*killed, seat)
                    && let Err(refused) = seat(Seated::Received(bytes))
                {
                    let _ = launched.child.kill();
                    return Some(Said::Refused(refused));
                }
                let _ = launched.go.as_ref().map(|go| go.send(b'\n'));
            }
            // A send of changes: its bytes are taken from the client's quota before the child goes on. Without
            // `seat`, nobody can take them: the child is stopped, nothing leaves (fail fast).
            Ok(Said::Writing(bytes)) => {
                if killed.is_none() {
                    let charged = seat.map_or_else(|| Err(outcome_of(500, "internal bridge error: a send of changes without a quota to count it")), |seat| seat(Seated::Writing(bytes)));
                    if let Err(refused) = charged {
                        let _ = launched.child.kill();
                        return Some(Said::Refused(refused));
                    }
                }
                let _ = launched.go.as_ref().map(|go| go.send(b'\n'));
            }
            Ok(Said::Answered(answered)) => {
                if let (Some(why), None) = (answered.no_room, *killed) {
                    *killed = Some(if why == crate::ops::NoRoom::Never {
                        500
                    } else {
                        503
                    });
                }
                if answered.no_room.is_some() {
                    let _ = launched.child.kill();
                }
                return Some(Said::Answered(answered));
            }
            Err(mpsc::RecvTimeoutError::Disconnected) => return None,
            Err(mpsc::RecvTimeoutError::Timeout) => {}
        }
        if killed.is_none() && gone.is_some_and(spareval::CancellationToken::is_cancelled) {
            *killed = Some(499);
            told = Some(Instant::now());
            // SAFETY: `kill` sends a signal to the child process, which this thread holds and has not yet waited for.
            let sent = i32::try_from(launched.child.id())
                .map_or(-1, |pid| unsafe { libc::kill(pid, libc::SIGUSR1) });
            if sent != 0 {
                let _ = launched.child.kill();
            }
        }
        if told.is_some_and(|told| told.elapsed() >= TOLD_GRACE) {
            told = None;
            let _ = launched.child.kill();
        }
        if killed.is_none() && last.is_some_and(|last| Instant::now() >= last) {
            *killed = Some(504);
            let _ = launched.child.kill();
        }
    }
}

/// Launches a child process, passes it a header and a body, and returns what it wrote, how it ended, and the status to
/// return if the bridge killed it. For a child that reads no request (reading the name of a token): if it asked for the
/// go-ahead to compute, it would be stopped.
fn exchange(
    head: &Value,
    body: bytes::Bytes,
    last: Option<Instant>,
    gone: Option<&spareval::CancellationToken>,
    budget: Option<Taking>,
    named: &str,
) -> Result<(Answered, String, Option<u16>), NotLaunched> {
    let mut launched = launch(head, body, budget, named)?;
    // no go-ahead to wait for: the input closes after the body, the child reads to the end
    launched.go = None;
    let mut killed = None;
    let answered = match wait(&mut launched, last, gone, &mut killed, None) {
        Some(Said::Answered(answered)) => answered,
        _ => {
            let _ = launched.child.kill();
            Answered::default()
        }
    };
    Ok((answered, launched.ended(), killed))
}

/// The time given to a child notified of the client's departure to return what it counted, before being killed.
const TOLD_GRACE: Duration = Duration::from_millis(300);

/// The longest line a child passes to the bridge's log: the rest of the line is dropped.
const ERROR_LINE_MAX: u64 = 16 << 10;

/// Reads to the end what a child writes on its error output, and passes it to the bridge's log, which never blocks:
/// if its queue is full, the lines are lost and counted.
///
/// Each line is written under the name of the compute process (`named`). What a child writes comes partly from the
/// caller (the message of a fatal error quotes its request): without this name at the start, a line shaped like a log
/// line would pass for a bridge line. An overlong line is cut, not passed as several lines: each piece would start a
/// new line at the caller's will.
fn forward(errors: impl Read, named: &str) {
    forward_to(errors, named, &|line| crate::ops::warn(line));
}

fn forward_to(errors: impl Read, named: &str, write: &dyn Fn(&str)) {
    let mut errors = std::io::BufReader::new(errors);
    loop {
        let mut line = Vec::new();
        match (&mut errors)
            .take(ERROR_LINE_MAX)
            .read_until(b'\n', &mut line)
        {
            Ok(0) | Err(_) => return,
            Ok(_) => {}
        }
        let whole = line.last() == Some(&b'\n');
        if !whole {
            // the rest of the line is read and dropped, in bounded pieces, up to its end
            loop {
                let mut rest = Vec::new();
                match (&mut errors)
                    .take(ERROR_LINE_MAX)
                    .read_until(b'\n', &mut rest)
                {
                    Ok(0) | Err(_) => break,
                    Ok(_) if rest.last() == Some(&b'\n') => break,
                    Ok(_) => {}
                }
            }
        }
        let text = String::from_utf8_lossy(&line);
        // (a last line without a line break, under the maximum size, is whole)
        let cut = !whole && line.len() as u64 >= ERROR_LINE_MAX;
        write(&format!(
            "{named}: {}{}",
            text.trim_end_matches(['\n', '\r']),
            if cut { "… (line cut)" } else { "" }
        ));
    }
}

/// Reads the response written by a child, and the GreyCat sessions it returns.
fn read_outcome(answered: Answered) -> Option<(Outcome, Option<String>, Option<String>)> {
    let head: Value = serde_json::from_slice(&answered.head).ok()?;
    if answered.body.len() as u64 != head["body"].as_u64()? {
        return None;
    }
    let architecture = match head["architecture"].as_str()? {
        "oxigraph" => "oxigraph",
        "greycat" => "greycat",
        _ => "bridge",
    };
    let sessions = (
        text_of(&head, "reader_session"),
        text_of(&head, "writer_session"),
    );
    let outcome = Outcome {
        response: protocol::Response {
            status: u16::try_from(head["status"].as_u64()?).ok()?,
            content_type: head["content_type"].as_str()?.to_owned(),
            body: answered.body,
            location: text_of(&head, "location"),
        },
        retry_after: head["retry_after"].as_u64(),
        architecture,
        // (counts written by `answer_and_exit`: if absent, the response is unreadable, not "zero")
        calls: head["calls"].as_u64()?,
        rows: head["rows"].as_u64()?,
        held: answered.held,
        token_ms: head["token_ms"].as_u64()?,
        remote_left: head["remote_left"].as_u64()?,
        spared: head["spared"].as_bool()?,
        loaded_late: head["loaded_late"].as_u64()?,
        // (always present: null when the write left without a response)
        written: match head.get("written")? {
            Value::Null => None,
            value => Some(value.as_u64()?),
        },
    };
    Some((outcome, sessions.0, sessions.1))
}

/// The message of a request whose compute process was stopped by the bridge, or stopped by itself, without returning a
/// response. If it was writing, the write may have left before: the message warns of it, including the 504 of a write
/// killed after its deadline.
fn unsure_if_writing(message: String, writing: bool) -> String {
    if writing {
        format!(
            "{}. {}",
            message.trim_end_matches('.'),
            protocol::MAY_HAVE_GONE
        )
    } else {
        message
    }
}

/// A compute process that has read its request, and waits for the bridge's go-ahead to compute it (`finish`). Dropped
/// without a go-ahead, it is killed without having computed anything.
pub struct Running {
    launched: Launched,
    call: Call,
    account: Option<String>,
    body: bytes::Bytes,
    architecture: &'static str,
    last: Option<Instant>,
}

/// Launches the computation of a request by a child process, and waits until it has read the request: under the read
/// timeout, before any call to GreyCat. Returns the process, which waits for the bridge's go-ahead, or the response if
/// it finished during the read (refusal of the form, of the token, read too costly, client gone, deadline). Nothing has
/// been written yet: the client's departure stops the child, even for a write.
/// `architecture` is the request's: a failure outcome is logged and counted under this architecture, like a
/// response, a token request of the GreyCat-native architecture included.
/// `seat`: what the bridge does with a request waiting for a `LOAD` document (see `wait`). If too many writes already
/// wait for one, the child is stopped and the response is 503.
// The error is the response to the client (`Outcome`), returned once per request: boxing it would add an allocation
// and change every caller, for nothing.
#[allow(clippy::result_large_err)]
pub fn start(
    bridge: &Bridge,
    call: &Call,
    account: Option<&str>,
    body: &bytes::Bytes,
    gone: &spareval::CancellationToken,
    architecture: &'static str,
    seat: Option<Seat<'_>>,
) -> Result<Running, Outcome> {
    // nothing remains of this thread's previous request
    let (reader_session, writer_session) = bridge.source.sessions();
    let mut head = call.carry();
    head["account"] = json!(account);
    head["body"] = json!(body.len());
    head["reader_session"] = json!(reader_session);
    head["writer_session"] = json!(writer_session);
    let last = bridge
        .config
        .request_time
        .and_then(|time| call.started.checked_add(time + KILLED_AFTER));
    let shares = crate::ops::Caller {
        account: account.map(str::to_owned),
        address: call.address.clone(),
    }
    .keys();
    let taking = Taking {
        budget: std::sync::Arc::clone(&bridge.bytes),
        client: call.address.clone(),
        shares,
    };
    let mut launched = match launch(
        &head,
        body.clone(),
        Some(taking),
        &format!("compute process of request {}", call.id),
    ) {
        Ok(launched) => launched,
        // A launch the system refuses for now is a passing saturation: 503, like the bridge's other saturations.
        // Nothing was written, the computation has not started. No retry here.
        Err(NotLaunched::Busy(what)) => {
            crate::ops::warn(&format!(
                "compute process of request {}: {what}: 503, system saturated",
                call.id
            ));
            return Err(Outcome {
                architecture,
                ..Outcome::plain(503, NOT_LAUNCHED, Some(1))
            });
        }
        Err(NotLaunched::Broken(what)) => {
            crate::ops::warn(&format!("compute process of request {}: {what}", call.id));
            return Err(Outcome {
                architecture,
                ..outcome_of(
                    500,
                    "internal bridge error: the computation of the request could not take place",
                )
            });
        }
    };
    let mut killed = None;
    match wait(&mut launched, last, Some(gone), &mut killed, seat) {
        Some(Said::Read) => Ok(Running {
            launched,
            call: call.clone(),
            account: account.map(str::to_owned),
            body: body.clone(),
            architecture,
            last,
        }),
        Some(Said::Refused(refused)) => {
            launched.ended();
            Err(Outcome {
                architecture,
                ..refused
            })
        }
        said => Err(settled(
            bridge,
            call,
            architecture,
            &mut launched,
            said,
            killed,
            false,
        )),
    }
}

impl Running {
    /// Gives the process the go-ahead to compute, and returns its response. `gone` is raised when the client leaves:
    /// the child is then notified, then killed, unless the request may write: GreyCat may apply a write whose client
    /// leaves during the call. It therefore runs to its end, and the log states its real status, not 499.
    pub fn finish(self, bridge: &Bridge, gone: &spareval::CancellationToken) -> Outcome {
        self.agreed(bridge, gone, b'\n')
    }

    /// The same for a write for which the bridge holds the write lock: the computation has its bound under the lock
    /// (`BRIDGE_WRITE_LOCK_HOLD_MAX_SECONDS`).
    pub fn finish_under_lock(self, bridge: &Bridge, gone: &spareval::CancellationToken) -> Outcome {
        self.agreed(bridge, gone, UNDER_LOCK)
    }

    /// The bytes of a send of changes are taken here from the client's quota (`Seated::Writing`): beyond it, the child
    /// is stopped before sending anything, and the client receives the quota refusal (429 or 413).
    fn agreed(mut self, bridge: &Bridge, gone: &spareval::CancellationToken, go: u8) -> Outcome {
        let _ = self.launched.go.as_ref().map(|agree| agree.send(go));
        let writes = self.call.writes(&self.body);
        let leaving = (!writes).then_some(gone);
        let mut killed = None;
        let (call, account) = (&self.call, self.account.as_deref());
        // a `Seat`: its error is the response to the client (`Outcome`), as in `wait`
        #[allow(clippy::result_large_err)]
        let charge = |seated: Seated| match seated {
            Seated::Writing(bytes) => bridge
                .write_volume_refused(call, account, self.body.len() as u64, bytes)
                .map_or(Ok(()), Err),
            Seated::Leaving | Seated::Received(_) => Ok(()),
        };
        let said = wait(
            &mut self.launched,
            self.last,
            leaving,
            &mut killed,
            Some(&charge),
        );
        if let Some(Said::Refused(refused)) = said {
            self.launched.ended();
            return Outcome {
                architecture: self.architecture,
                ..refused
            };
        }
        settled(
            bridge,
            &self.call,
            self.architecture,
            &mut self.launched,
            said,
            killed,
            writes,
        )
    }
}

/// Has a child process compute a request, and returns its response: `start`, then `finish` at once.
pub fn run(
    bridge: &Bridge,
    call: &Call,
    account: Option<&str>,
    body: &bytes::Bytes,
    gone: &spareval::CancellationToken,
    architecture: &'static str,
) -> Outcome {
    match start(bridge, call, account, body, gone, architecture, None) {
        Ok(running) => running.finish(bridge, gone),
        Err(outcome) => outcome,
    }
}

/// The response of a child that has finished, or that the bridge killed. `writing`: the child may have written (it was
/// computing a write, go-ahead given); a refusal without a response then warns that the write may have gone through.
fn settled(
    bridge: &Bridge,
    call: &Call,
    architecture: &'static str,
    launched: &mut Launched,
    said: Option<Said>,
    killed: Option<u16>,
    writing: bool,
) -> Outcome {
    let answered = match said {
        Some(Said::Answered(answered)) => answered,
        _ => Answered::default(),
    };
    let ended = launched.ended();
    // What the token cost the compute process, according to its header line: known whatever the outcome (response,
    // refusal, deadline, client gone), and returned with the result of this request, never kept for another.
    let token_ms = serde_json::from_slice::<Value>(&answered.head)
        .ok()
        .and_then(|head| head["token_ms"].as_u64())
        .unwrap_or(0);
    // what the child counted before being stopped, if it could report it: its header line is enough
    let counted = serde_json::from_slice::<Value>(&answered.head)
        .ok()
        .map_or((0, 0, 0), |head| {
            (
                head["calls"].as_u64().unwrap_or(0),
                head["rows"].as_u64().unwrap_or(0),
                head["body"].as_u64().unwrap_or(0),
            )
        });
    // the replays of conflicting writes of this computation, whatever its outcome
    let replays = serde_json::from_slice::<Value>(&answered.head)
        .ok()
        .and_then(|head| head["replays"].as_u64())
        .unwrap_or(0);
    bridge.metrics.replays.fetch_add(replays, Ordering::Relaxed);
    // its calls to another instance, likewise
    let remote = |name: &str| {
        serde_json::from_slice::<Value>(&answered.head)
            .ok()
            .and_then(|head| head[name].as_u64())
            .unwrap_or(0)
    };
    bridge
        .metrics
        .remote_calls
        .fetch_add(remote("remote_calls"), Ordering::Relaxed);
    bridge
        .metrics
        .remote_failures
        .fetch_add(remote("remote_failures"), Ordering::Relaxed);
    // the remote calls reserved and not sent: without a header line, none is given back
    let remote_left = remote("remote_left");
    let cut = |outcome: Outcome| Outcome {
        architecture,
        calls: counted.0,
        rows: counted.1,
        token_ms,
        remote_left,
        ..outcome
    };
    match killed {
        Some(499) => return cut(outcome_of(499, "client gone during the computation")),
        // a response larger than one client's share will never pass: 500, not an endless "503, come back"
        Some(500) => {
            return cut(outcome_of(
                500,
                crate::no_room_ever(counted.2, bridge.bytes.most_at_once()),
            ));
        }
        Some(503) => {
            return cut(Outcome::plain(
                503,
                "the bridge holds too many responses waiting to be sent, for this client or for all: come back in a moment (BRIDGE_PENDING_MEMORY_MAX_MIB)\n",
                Some(2),
            ));
        }
        Some(_) => {
            return cut(outcome_of(
                504,
                unsure_if_writing(
                    format!(
                        "the query failed: {}: the request has reached its maximum duration",
                        crate::source::TOO_LONG
                    ),
                    writing,
                ),
            ));
        }
        None => {}
    }
    match read_outcome(answered) {
        Some((outcome, reader, writer)) => {
            bridge.source.take_sessions(reader, writer);
            outcome
        }
        None => {
            crate::ops::warn(&format!(
                "compute process of request {}: stopped without a response ({ended})",
                call.id
            ));
            Outcome { architecture, token_ms, remote_left, ..outcome_of(500, unsure_if_writing("the query failed: its computation stopped abruptly (fatal engine error or memory exhausted). The bridge goes on.".into(), writing)) }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// A line of more than 16 KiB written by a compute process stays one log line, and each line says where it comes
    /// from.
    #[test]
    fn what_a_child_writes_on_its_errors_is_named_and_a_long_line_stays_one_line() {
        let long = "x".repeat(50_000);
        let written = format!(
            "fatal error\n{{\"event\":\"request\",\"status\":200}}\n{long}\nlast line without an end"
        );
        let lines = std::sync::Mutex::new(Vec::new());
        forward_to(
            written.as_bytes(),
            "compute process of request r1",
            &|line| lines.lock().unwrap().push(line.to_owned()),
        );
        let lines = lines.into_inner().unwrap();
        assert_eq!(lines.len(), 4, "{lines:?}");
        assert!(
            lines
                .iter()
                .all(|line| line.starts_with("compute process of request r1: "))
        );
        assert!(lines[1].ends_with("{\"event\":\"request\",\"status\":200}"));
        assert!(
            lines[2].len() < 17_000 && lines[2].ends_with("… (line cut)"),
            "{}",
            lines[2].len()
        );
        assert!(
            lines[3].ends_with("last line without an end… (line cut)")
                || lines[3].ends_with("last line without an end")
        );
    }

    /// A launch the system refuses for now (processes, memory, descriptors) is a saturation: 503.
    /// Any other launch error stays a bridge failure: 500.
    #[test]
    fn a_launch_refused_by_a_busy_system_is_a_saturation_and_nothing_else_is() {
        let of = |code: i32| NotLaunched::of(&std::io::Error::from_raw_os_error(code));
        for busy in [libc::EAGAIN, libc::ENOMEM, libc::EMFILE, libc::ENFILE] {
            assert!(
                matches!(of(busy), NotLaunched::Busy(what) if what.starts_with("launch impossible: ")),
                "{busy}"
            );
        }
        for broken in [libc::ENOENT, libc::EACCES, libc::ENOEXEC, libc::E2BIG] {
            assert!(matches!(of(broken), NotLaunched::Broken(_)), "{broken}");
        }
        assert!(matches!(
            NotLaunched::of(&std::io::Error::other("without a system code")),
            NotLaunched::Broken(_)
        ));
        // the system's reason never goes into the response
        assert!(
            !NOT_LAUNCHED.contains("launch impossible")
                && NOT_LAUNCHED.contains("saturated")
                && NOT_LAUNCHED.contains("Come back in a moment")
                && NOT_LAUNCHED.contains("Nothing was written")
        );
    }

    /// A write whose computation is stopped without a response may have gone through, a read may not.
    #[test]
    fn a_write_stopped_without_an_answer_says_it_may_have_gone() {
        assert!(
            unsure_if_writing("the request has reached its maximum duration".into(), true)
                .ends_with(protocol::MAY_HAVE_GONE)
        );
        assert_eq!(
            unsure_if_writing("The bridge goes on.".into(), true),
            format!("The bridge goes on. {}", protocol::MAY_HAVE_GONE)
        );
        assert_eq!(
            unsure_if_writing("The bridge goes on.".into(), false),
            "The bridge goes on."
        );
    }

    #[test]
    fn an_answer_of_a_child_is_read_back_or_refused_if_it_is_cut() {
        let head = json!({"status": 200, "content_type": "text/csv", "location": null, "retry_after": null, "architecture": "oxigraph", "calls": 3, "rows": 40, "body": 5, "reader_session": "s1", "token_ms": 0, "remote_left": 0, "spared": false, "loaded_late": 0, "written": 0});
        let read = |written: &[u8]| read_outcome(read_answer(written, None));
        let (outcome, reader, writer) = read(format!("{head}\na,b\r\n").as_bytes()).unwrap();
        assert_eq!((reader.as_deref(), writer), (Some("s1"), None));
        assert_eq!(
            (
                outcome.response.status,
                outcome.response.content_type.as_str(),
                outcome.response.body.as_slice()
            ),
            (200, "text/csv", b"a,b\r\n".as_slice())
        );
        assert_eq!(
            (
                outcome.architecture,
                outcome.calls,
                outcome.rows,
                outcome.retry_after
            ),
            ("oxigraph", 3, 40, None)
        );
        // the cost of the token comes back with the response of its request
        assert_eq!(outcome.token_ms, 0);
        let costly = json!({"status": 403, "content_type": "text/plain", "architecture": "oxigraph", "body": 0, "calls": 0, "rows": 0, "token_ms": 1004, "remote_left": 0, "spared": false, "loaded_late": 0, "written": 0});
        assert_eq!(
            read(format!("{costly}\n").as_bytes()).unwrap().0.token_ms,
            1004
        );
        // a response that came during the computation of a federated request tells the bridge so
        let spared = json!({"status": 406, "content_type": "text/plain", "architecture": "oxigraph", "body": 0, "calls": 0, "rows": 0, "token_ms": 0, "remote_left": 0, "spared": true, "loaded_late": 0, "written": 0});
        assert!(
            read(format!("{spared}\n").as_bytes()).unwrap().0.spared
                && !read(format!("{costly}\n").as_bytes()).unwrap().0.spared
        );
        // the LOAD documents received under the lock come back to the bridge, which counts them against the client's quota
        let late = json!({"status": 200, "content_type": "text/plain", "architecture": "oxigraph", "body": 0, "calls": 0, "rows": 0, "token_ms": 0, "remote_left": 0, "spared": false, "loaded_late": 4096, "written": 0});
        assert_eq!(
            read(format!("{late}\n").as_bytes()).unwrap().0.loaded_late,
            4096
        );
        // what an update computed by GreyCat wrote comes back to the bridge; null: left without a response
        let wrote = json!({"status": 200, "content_type": "text/plain", "architecture": "greycat", "body": 0, "calls": 0, "rows": 0, "token_ms": 0, "remote_left": 0, "spared": false, "loaded_late": 0, "written": 6_000_000});
        assert_eq!(
            read(format!("{wrote}\n").as_bytes()).unwrap().0.written,
            Some(6_000_000)
        );
        let unknown = json!({"status": 504, "content_type": "text/plain", "architecture": "greycat", "body": 0, "calls": 0, "rows": 0, "token_ms": 0, "remote_left": 0, "spared": false, "loaded_late": 0, "written": null});
        assert_eq!(
            read(format!("{unknown}\n").as_bytes()).unwrap().0.written,
            None
        );
        // the request to take the bytes of a send from the quota
        assert_eq!(
            (
                number_after(b"{\"writing\":6000000}", WRITING),
                number_after(b"{\"writing\":}", WRITING),
                number_after(b"{\"writing\":-1}", WRITING)
            ),
            (Some(6_000_000), None, None)
        );
        // the size of a received document, told to the bridge during the read
        assert_eq!(
            (
                received(b"{\"network\":false,\"bytes\":0}"),
                received(b"{\"network\":false,\"bytes\":12345}")
            ),
            (Some(0), Some(12_345))
        );
        for wrong in [
            &b"{\"network\":false}"[..],
            b"{\"network\":false,\"bytes\":}",
            b"{\"network\":false,\"bytes\":-1}",
            b"{\"network\":false,\"bytes\":1}x",
            b"{\"network\":true}",
        ] {
            assert_eq!(received(wrong), None, "{}", String::from_utf8_lossy(wrong));
        }
        // Fail fast: a count missing from the header line is not worth zero. `answer_and_exit` always writes them: a
        // line that does not carry them is unreadable, and the request ends in 500 with its line in the log.
        for name in [
            "calls",
            "rows",
            "token_ms",
            "remote_left",
            "spared",
            "loaded_late",
            "written",
        ] {
            let mut cut = costly.clone();
            cut.as_object_mut().unwrap().remove(name);
            assert!(read(format!("{cut}\n").as_bytes()).is_none(), "{name}");
        }
        // a cut response (the child died while writing it) is not a response
        assert!(read(format!("{head}\na,b").as_bytes()).is_none());
        assert!(read(b"").is_none());
        assert!(read(b"not json\n").is_none());
        // what follows the announced size is not read
        assert_eq!(
            read(format!("{head}\na,b\r\nextra").as_bytes())
                .unwrap()
                .0
                .response
                .body,
            b"a,b\r\n"
        );
    }

    /// The send to GreyCat is estimated from its triples and their bytes. An upload of a million short triples
    /// (43.8 MB) does not fit under the default bound (10 s); 150,000 short triples fit.
    #[test]
    fn a_send_is_estimated_from_its_triples_and_their_bytes() {
        use crate::source::{Change, Row};
        let rows = |n: usize, object: &str| {
            (0..n)
                .map(|i| Row {
                    graph: None,
                    subject: format!("<http://example.org/s{i}>"),
                    predicate: "<http://example.org/p>".into(),
                    object: object.into(),
                })
                .collect::<Vec<_>>()
        };
        let short = |n: usize| send_estimate(&[Change::Add(None, rows(n, "\"v123456\""))]);
        assert!(
            short(1_000_000) > Duration::from_secs(10),
            "{:?}",
            short(1_000_000)
        );
        assert!(
            short(150_000) < Duration::from_secs(10) && short(150_000) > Duration::from_secs(5),
            "{:?}",
            short(150_000)
        );
        // 20,000 triples of 2,000 bytes (40 MB) take GreyCat 8.4.666 up to 8.0 s on an Apple M4 Mac (see
        // `SEND_MICROS_PER_TRIPLE`)
        let long = send_estimate(&[Change::Remove(
            None,
            rows(20_000, &format!("\"{}\"", "x".repeat(1998))),
        )]);
        assert!(
            long > Duration::from_secs(8) && long < Duration::from_secs(10),
            "{long:?}"
        );
    }

    /// A `CLEAR NAMED` or a `DROP NAMED` of a few bytes becomes one change per graph. Each `Create`, `Clear` and
    /// `Drop` counts: 400,000 do not leave under the default bound, a few weigh nothing.
    #[test]
    fn creating_clearing_and_dropping_graphs_count_in_the_estimate() {
        use crate::source::Change;
        let of = |n: usize, change: fn(usize) -> Change| {
            send_estimate(&(0..n).map(change).collect::<Vec<_>>())
        };
        let clear = |i: usize| Change::Clear(Some(format!("http://example.org/g{i}")));
        let drop = |i: usize| Change::Drop(Some(format!("http://example.org/g{i}")));
        let create = |i: usize| Change::Create(format!("http://example.org/g{i}"));
        for change in [clear, drop, create] {
            assert_eq!(of(400_000, change), Duration::from_secs(24));
            assert!(of(400_000, change) > Duration::from_secs(10));
            assert_eq!(of(10, change), Duration::from_micros(600));
        }
        // a graph change adds to the triples of the send
        let row = crate::source::Row {
            graph: None,
            subject: "<http://example.org/s>".into(),
            predicate: "<http://example.org/p>".into(),
            object: "\"v\"".into(),
        };
        let bytes = (row.subject.len() + row.predicate.len() + row.object.len()) as u64;
        assert_eq!(
            send_estimate(&[Change::Clear(None), Change::Add(None, vec![row])]),
            Duration::from_nanos(60_000 + 40_000 + 200 * bytes)
        );
    }

    /// On an Apple M4 Mac, GreyCat 8.4.666 takes 11.8 s for 20,000 triples whose subject or object is a 2,000-byte
    /// IRI, 2.7 times literals of the same size (4.4 s). They count more than the default bound, with the margin of
    /// long literals; a long blank node too. A long literal and the short IRIs of ordinary triples keep their count.
    #[test]
    fn long_iris_count_more_than_literals_of_the_same_size() {
        use crate::source::{Change, Row};
        let pad = "a".repeat(1992);
        let row = |subject: String, object: String| Row {
            graph: None,
            subject,
            predicate: "<http://example.org/p>".into(),
            object,
        };
        let literals: Vec<_> = (0..20_000)
            .map(|i| {
                row(
                    format!("<http://example.org/s{i}>"),
                    format!("\"{i:08}{pad}\""),
                )
            })
            .collect();
        let subjects: Vec<_> = (0..20_000)
            .map(|i| row(format!("<http://example.org/{i:08}{pad}>"), "\"v\"".into()))
            .collect();
        let objects: Vec<_> = (0..20_000)
            .map(|i| {
                row(
                    format!("<http://example.org/s{i}>"),
                    format!("<http://example.org/{i:08}{pad}>"),
                )
            })
            .collect();
        let blanks: Vec<_> = (0..20_000)
            .map(|i| row(format!("_:b{i:08}{pad}"), "\"v\"".into()))
            .collect();
        let of = |rows: Vec<Row>| send_estimate(&[Change::Add(None, rows)]).as_secs_f64();
        let (literals, subjects, objects, blanks) =
            (of(literals), of(subjects), of(objects), of(blanks));
        assert!((8.0..10.0).contains(&literals), "{literals}");
        // twice what GreyCat takes (11.8 s), like long literals (4.4 s taken, 8.9 counted)
        for long in [subjects, objects, blanks] {
            assert!((20.0..30.0).contains(&long), "{long}");
        }
        // an ordinary triple, with terms under 64 bytes, keeps its count
        let (subject, object) = (
            "<http://example.org/subject/123456>",
            "<http://example.org/object/1>",
        );
        let ordinary =
            send_estimate(&[Change::Add(None, vec![row(subject.into(), object.into())])]);
        assert_eq!(
            ordinary,
            Duration::from_nanos(
                40_000
                    + 200 * (subject.len() + "<http://example.org/p>".len() + object.len()) as u64
            )
        );
    }

    /// The room for a response is taken from the bridge's budget before it is read.
    #[test]
    fn a_big_answer_is_read_only_if_the_bridge_has_room_for_it() {
        let body = vec![b'x'; 200 << 10];
        let head = json!({"status": 200, "content_type": "text/csv", "architecture": "oxigraph", "body": body.len()});
        let written = [format!("{head}\n").into_bytes(), body].concat();
        let budget = crate::ops::Budget::new(4 * (300 << 10));
        let of = |client: &str| Taking {
            budget: std::sync::Arc::clone(&budget),
            client: client.to_owned(),
            shares: vec![client.to_owned()],
        };
        let (a, b, c) = (of("a"), of("b"), of("c"));
        let first = read_answer(written.as_slice(), Some(&a));
        assert!(
            first.no_room.is_none() && first.body.len() == 200 << 10 && budget.held() == 200 << 10
        );
        // this client's share is taken: its next response is not read, another client's is
        assert!(read_answer(written.as_slice(), Some(&b)).no_room.is_none());
        let second = read_answer(written.as_slice(), Some(&a));
        assert!(second.no_room == Some(crate::ops::NoRoom::NotNow) && second.body.is_empty());
        // a response larger than one client's share will never pass, and the bridge knows it
        let huge = format!(
            "{}\n",
            json!({"status": 200, "content_type": "text/csv", "architecture": "oxigraph", "body": 2 << 20})
        );
        assert_eq!(
            read_answer(huge.as_bytes(), Some(&c)).no_room,
            Some(crate::ops::NoRoom::Never)
        );
        drop(first);
        assert_eq!(budget.held(), 0);
    }
}
