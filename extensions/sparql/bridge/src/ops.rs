//! Operating the bridge: knowing who calls, holding them back when needed, counting what happens, and
//! keeping a machine-readable record of it.
//!
//! - `caller`: the account and address of the caller.
//! - `Throttle`: a rate and a number of concurrent requests per client.
//! - `Metrics`: the bridge counters, rendered in the Prometheus text format on `/metrics`.
//! - `line`: the log line of a request, in JSON or in text.
//! - `operation`: what a request does, for the write audit log.
//! - `compressed`: the response in gzip, when the client accepts it.

use base64::Engine;
use std::collections::{BTreeMap, HashMap};
use std::io::Write;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

/// Takes a lock, even a poisoned one. A lock is poisoned when a thread panicked while holding it: the bridge catches
/// these panics and carries on. An `if let Ok(..) = lock()` would then skip its work silently, for ever:
/// the per-client throttle would let everything through, a counter would freeze, the list of revoked tokens would read as empty.
/// What the lock guards is taken back as the thread left it (counters, lists: each write to them is
/// made in a single step), the poison is cleared, and the log records it once per panic. `what` names the lock.
pub fn locked<'a, T>(mutex: &'a Mutex<T>, what: &str) -> std::sync::MutexGuard<'a, T> {
    mutex.lock().unwrap_or_else(|poisoned| {
        mutex.clear_poison();
        warn(&format!("lock recovered after a panic in a thread that held it: {what}. The bridge carries on with the state that thread left; the panic is further up in the log."));
        poisoned.into_inner()
    })
}

/// How many different messages a `Quiet` remembers at once.
const QUIET_ENTRIES: usize = 8;

/// A log line that would repeat several times a second, kept quiet: the same message is written at most once per
/// interval, and the line written after repeats says how many were not written. Up to `QUIET_ENTRIES` messages are
/// remembered at once, so that failures which alternate (the `reader` and `writer` accounts at start-up) are each
/// quieted. A new message beyond that replaces the one written longest ago, and its line says how many repeats of the
/// replaced message were not written.
pub struct Quiet {
    interval: Duration,
    /// Each message, when it was last written, and how many times it has repeated since without a line.
    entries: Vec<(String, Instant, u64)>,
}

impl Quiet {
    pub const fn new(interval: Duration) -> Self {
        Self {
            interval,
            entries: Vec::new(),
        }
    }

    /// The line to write for the message `what` at instant `now`, or nothing if the same message was written less
    /// than an interval ago.
    pub fn line(&mut self, what: &str, now: Instant) -> Option<String> {
        if let Some((_, at, repeats)) = self.entries.iter_mut().find(|(said, _, _)| said == what) {
            if now.saturating_duration_since(*at) < self.interval {
                *repeats += 1;
                return None;
            }
            *at = now;
            return Some(match std::mem::take(repeats) {
                0 => what.to_owned(),
                repeats => format!("{what} (repeats not logged since the last line: {repeats})"),
            });
        }
        let mut replaced = String::new();
        if self.entries.len() >= QUIET_ENTRIES
            && let Some(oldest) = (0..self.entries.len()).min_by_key(|index| self.entries[*index].1)
        {
            let (_, _, repeats) = self.entries.swap_remove(oldest);
            if repeats > 0 {
                replaced = format!(
                    " (repeats of an older message, no longer tracked, not logged: {repeats})"
                );
            }
        }
        self.entries.push((what.to_owned(), now, 0));
        Some(format!("{what}{replaced}"))
    }
}

/// The caller: their account if they present one, and their address.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Caller {
    pub account: Option<String>,
    pub address: String,
}

impl Caller {
    /// What tells one client from another for the per-client throttle: their account, otherwise their address, IPv6 by /64
    /// (`guess_scope`), like the limit on refused passwords and the ceiling on federated calls.
    ///
    /// An IPv6 client holds at least a /64, which it can walk through one address per request: counted by its full
    /// address, it would get 40 requests out of 40 through under a rate of 5 per minute.
    pub fn key(&self) -> String {
        self.account
            .clone()
            .unwrap_or_else(|| crate::guess_scope(&self.address))
    }

    /// Every key under which this client is counted: `key`, and for an IPv6 client without an account also its /48,
    /// which has a single share for all its /64s. This is the only function that says who a client is for the write
    /// turn, the large-body slots and each client's memory share.
    ///
    /// Counted by full address, the large-body slots and the memory share would let one account using two
    /// addresses, or two addresses in the same /64, hold all eight slots.
    pub fn keys(&self) -> Vec<String> {
        let own = self.key();
        match self
            .account
            .is_none()
            .then(|| crate::guess_scope_48(&self.address))
            .flatten()
        {
            Some(wide) => vec![own, wide],
            None => vec![own],
        }
    }
}

/// The account name a `Basic` header presents: what precedes the first colon.
/// Nothing if the header is not of the form `name:password`: without a colon, the whole text could be
/// a password, and it must not end up in the log.
pub fn basic_name(authorization: Option<&str>) -> Option<String> {
    let decoded = authorization
        .and_then(|value| value.strip_prefix("Basic "))
        .and_then(|encoded| {
            base64::engine::general_purpose::STANDARD
                .decode(encoded.trim())
                .ok()
        })
        .and_then(|bytes| String::from_utf8(bytes).ok())?;
    let (name, _) = decoded.split_once(':')?;
    (!name.is_empty() && !name.chars().any(char::is_control)).then(|| name.to_owned())
}

/// The caller's address. `trusted` is the number of trusted proxies placed in front of the
/// bridge (the platform load balancer is one). Each appends to `X-Forwarded-For` the address
/// of whoever talks to it: the client address is therefore the `trusted`-th from the end.
/// What the client writes into this header itself comes before, and is not believed. Without a trusted
/// proxy, the header is ignored: the connection address is what counts.
pub fn client_address(forwarded: Option<&str>, peer: Option<&str>, trusted: usize) -> String {
    let from_proxy = (trusted > 0)
        .then(|| {
            forwarded.map(|list| {
                list.split(',')
                    .map(str::trim)
                    .filter(|a| !a.is_empty())
                    .collect::<Vec<_>>()
            })
        })
        .flatten()
        .and_then(|addresses| {
            addresses
                .len()
                .checked_sub(trusted)
                .and_then(|index| addresses.get(index).copied())
        });
    let address = from_proxy.or(peer).unwrap_or("unknown");
    // an address contains neither whitespace nor a control character: anything that does is not an address
    if address.chars().any(|c| c.is_control() || c.is_whitespace()) {
        "unknown".to_owned()
    } else {
        address.to_owned()
    }
}

/// What the per-client throttle decides for an incoming request.
#[derive(Debug, PartialEq, Eq)]
pub enum Verdict {
    Go,
    /// Too many requests in the minute: come back in this many seconds.
    Wait(u64),
    /// Too many requests from this client running at the same time.
    Busy,
}

struct Bucket {
    tokens: f64,
    at: Instant,
    running: u64,
}

impl Bucket {
    /// Credits the units earned since its last reading, at `full` per minute, up to `full`. Time does not go
    /// backwards: a request that started earlier and finished later credits nothing back.
    fn refill(&mut self, full: f64, now: Instant) {
        self.tokens = self.tokens.min(full);
        if now > self.at {
            let gained = now.duration_since(self.at).as_secs_f64() * full / 60.0;
            self.tokens = (self.tokens + gained).min(full);
            self.at = now;
        }
    }
}

/// A rate per client, kept by a token bucket: `per_minute` requests per minute, with a reserve
/// of the same size for a burst. And a number of running requests per client. 0 turns a limit off.
pub struct Throttle {
    per_minute: u64,
    running_max: u64,
    buckets: Mutex<HashMap<String, Bucket>>,
}

/// Beyond this number of tracked clients, those with nothing running and a full bucket are forgotten.
const KNOWN_MAX: usize = 10_000;

impl Throttle {
    pub fn new(per_minute: u64, running_max: u64) -> Self {
        Self {
            per_minute,
            running_max,
            buckets: Mutex::new(HashMap::new()),
        }
    }

    #[cfg(test)]
    pub fn off(&self) -> bool {
        self.per_minute == 0 && self.running_max == 0
    }

    /// A request arrives. `Go`: it counts as running until `leave`.
    #[cfg(test)]
    pub fn enter(&self, key: &str, now: Instant) -> Verdict {
        self.enter_at(key, now, None)
    }

    /// The same, for a client with its own rate, lower than the bridge rate: the one its token carries.
    pub fn enter_at(&self, key: &str, now: Instant, own_rate: Option<u64>) -> Verdict {
        let per_minute = self.rate(own_rate);
        if per_minute == 0 && self.running_max == 0 {
            return Verdict::Go;
        }
        let mut buckets = locked(&self.buckets, "per-client throttle");
        let full = per_minute as f64;
        if buckets.len() >= KNOWN_MAX {
            // (a bucket in debt, `again`, is kept until the debt is paid: forgetting it would cancel it. The debt never
            // goes below minus the bucket's size, and the bucket refills its size in a minute: two minutes after its
            // last reading, it is full again, and forgetting it cancels nothing)
            buckets.retain(|_, bucket| {
                let idle = now.saturating_duration_since(bucket.at).as_secs();
                bucket.running > 0 || idle < 60 || (bucket.tokens < 0.0 && idle < 120)
            });
        }
        let bucket = buckets.entry(key.to_owned()).or_insert(Bucket {
            tokens: full,
            at: now,
            running: 0,
        });
        if self.running_max > 0 && bucket.running >= self.running_max {
            return Verdict::Busy;
        }
        if per_minute > 0 {
            bucket.refill(full, now);
            if bucket.tokens < 1.0 {
                let wait = ((1.0 - bucket.tokens) * 60.0 / full).ceil() as u64;
                return Verdict::Wait(wait.max(1));
            }
            bucket.tokens -= 1.0;
        }
        bucket.running += 1;
        Verdict::Go
    }

    /// One more rate unit for a request already running (admitted by `enter_at`): the second run of an update GreyCat
    /// computes. Its place among the running requests is the one it already holds. Never refused: an empty bucket goes
    /// into debt by one unit, which the client pays back by waiting before its next request. A client whose rate is one
    /// request per minute can therefore still get such an update through. The debt never takes the bucket below minus
    /// its size, and a bucket in debt is not forgotten before it is full again (two minutes). Bound: over any sliding
    /// minute, a client at rate R with C requests running at once is served at most 2R + min(C, R) runs, never more
    /// than twice what it would be served with one run per request (2R, the full bucket then its refill).
    pub fn again(&self, key: &str, now: Instant, own_rate: Option<u64>) {
        let per_minute = self.rate(own_rate);
        if per_minute == 0 {
            return;
        }
        let full = per_minute as f64;
        if let Some(bucket) = locked(&self.buckets, "per-client throttle").get_mut(key) {
            bucket.refill(full, now);
            bucket.tokens = (bucket.tokens - 1.0).max(-full);
        }
    }

    /// The rate that applies: the bridge's, or the client's own when it is lower. 0: off.
    fn rate(&self, own_rate: Option<u64>) -> u64 {
        match own_rate {
            Some(own) if self.per_minute == 0 || own < self.per_minute => own,
            _ => self.per_minute,
        }
    }

    /// The number of seconds to wait if this client's bucket is empty, without taking anything from it.
    /// Used to refuse an address that has tried too many passwords before even checking the one it presents.
    pub fn spent(&self, key: &str, now: Instant, own_rate: Option<u64>) -> Option<u64> {
        let per_minute = self.rate(own_rate);
        if per_minute == 0 {
            return None;
        }
        let buckets = locked(&self.buckets, "per-client throttle");
        let bucket = buckets.get(key)?;
        let full = per_minute as f64;
        let gained = if now > bucket.at {
            now.duration_since(bucket.at).as_secs_f64() * full / 60.0
        } else {
            0.0
        };
        let tokens = (bucket.tokens + gained).min(full);
        (tokens < 1.0).then(|| (((1.0 - tokens) * 60.0 / full).ceil() as u64).max(1))
    }

    /// Gives the client back the rate unit taken by `enter_at`: for a request that should not have counted against it.
    pub fn give_back(&self, key: &str) {
        if let Some(bucket) = locked(&self.buckets, "per-client throttle").get_mut(key) {
            bucket.tokens += 1.0;
        }
    }

    /// The request admitted by `enter` is finished.
    pub fn leave(&self, key: &str) {
        if let Some(bucket) = locked(&self.buckets, "per-client throttle").get_mut(key) {
            bucket.running = bucket.running.saturating_sub(1);
        }
    }
}

/// What a client has had sent to other instances, for `Window`.
#[derive(Default)]
struct Sent {
    /// The calls reserved by its running requests: counted until their request ends.
    held: u64,
    /// The sends of its finished requests, dated at the end of their request: a send leaves at that instant at the latest.
    done: std::collections::VecDeque<(Instant, u64)>,
}

impl Sent {
    /// Forgets the sends that have left the one-minute window.
    fn forget_before(&mut self, now: Instant) {
        while self
            .done
            .front()
            .is_some_and(|(at, _)| now.saturating_duration_since(*at) >= Duration::from_secs(60))
        {
            self.done.pop_front();
        }
    }

    fn counted(&self) -> u64 {
        self.held + self.done.iter().map(|(_, count)| count).sum::<u64>()
    }
}

/// The ceiling on federated calls per client (`BRIDGE_FEDERATION_CALLS_PER_MINUTE`): never more than `per_minute`
/// sends over any one-minute sliding window, bursts included.
///
/// A token bucket full at `per_minute`, refilling `per_minute` per minute, lets up to twice the ceiling through in
/// one minute: full at the start, it regains the ceiling within the minute. Here, each call counts from its
/// reservation until one minute after its request ends: a send, which leaves between the two, is
/// therefore counted for the whole minute that follows it. A client's count never exceeds the ceiling: over any
/// minute, neither do its sends.
pub struct Window {
    per_minute: u64,
    clients: Mutex<HashMap<String, Sent>>,
}

impl Window {
    pub fn new(per_minute: u64) -> Self {
        Self {
            per_minute,
            clients: Mutex::new(HashMap::new()),
        }
    }

    /// Reserves up to `most` calls for a request from this client: returns the number reserved, zero if the ceiling is
    /// reached. They stay counted until `settle`.
    pub fn take_up_to(&self, key: &str, now: Instant, most: u64) -> u64 {
        let mut clients = locked(&self.clients, "ceiling on federated calls");
        if clients.len() >= KNOWN_MAX {
            // (only a client with nothing left counted is forgotten: forgetting it gives it nothing back)
            clients.retain(|_, sent| {
                sent.forget_before(now);
                sent.held > 0 || !sent.done.is_empty()
            });
        }
        let sent = clients.entry(key.to_owned()).or_default();
        sent.forget_before(now);
        let taken = self.per_minute.saturating_sub(sent.counted()).min(most);
        sent.held += taken;
        taken
    }

    /// The request that reserved `taken` calls is finished, and leaves `left` of them unsent: the others count
    /// as sent at this instant, for one minute.
    pub fn settle(&self, key: &str, now: Instant, taken: u64, left: u64) {
        if let Some(sent) = locked(&self.clients, "ceiling on federated calls").get_mut(key) {
            sent.held = sent.held.saturating_sub(taken);
            let used = taken - left.min(taken);
            if used > 0 {
                sent.done.push_back((now, used));
            }
        }
    }

    /// The seconds to wait before a call frees up for this client: 1 if one is left, otherwise until its oldest send
    /// leaves the window, one minute if only running requests hold the ceiling.
    pub fn wait(&self, key: &str, now: Instant) -> u64 {
        let mut clients = locked(&self.clients, "ceiling on federated calls");
        let Some(sent) = clients.get_mut(key) else {
            return 1;
        };
        sent.forget_before(now);
        if sent.counted() < self.per_minute {
            return 1;
        }
        sent.done.front().map_or(60, |(at, _)| {
            (Duration::from_secs(60)
                .saturating_sub(now.saturating_duration_since(*at))
                .as_secs_f64()
                .ceil() as u64)
                .max(1)
        })
    }
}

/// The minimum each write counts against the write volume quota (`Volume`), whatever its body: 64 KiB.
/// Without this floor, the quota would not bound the number of writes, and a write of a few bytes can make
/// GreyCat rewrite a whole block or leaf. With it, an account makes at most `BRIDGE_WRITE_MIB_PER_MINUTE`
/// times 16 writes per minute (1,024 at the default of 64 MiB).
pub const WRITE_FLOOR: u64 = 64 << 10;

/// The `Retry-After` of every refusal of the write volume quota: the length of its window, whatever holds the room.
/// A byte in the window leaves it within a minute; a reservation or a held write leaves when its request ends, which
/// the bridge cannot date. A finer delay would depend on when the other requests of the client end, which the bridge
/// cannot know: this one is simple and the same for every refusal. It can be up to 59 s too long, and a write that
/// waits for another long request of its client may be refused again, several times, until that request has ended
/// and a minute has passed. The quota is never exceeded.
pub const WRITE_VOLUME_RETRY_SECONDS: u64 = 60;

/// What the write volume quota decides for an incoming write.
#[derive(Debug, PartialEq, Eq)]
pub enum Charge {
    /// Counted: it goes through.
    Taken,
    /// The quota for the minute is used up: come back after `WRITE_VOLUME_RETRY_SECONDS`.
    Wait,
    /// Larger than the quota for a whole minute, with what the same request already holds (its body, its `LOAD`
    /// documents, the triples it writes): it will never go through.
    Never,
}

/// A write admitted by the write volume quota (`Volume::hold`): a body, a `LOAD` document, a send of changes. Its bytes
/// are held as a reservation of its client until the write ends, then dated in the client's window at that instant
/// (`end`, or the drop of the ticket), for one minute: GreyCat may write them at any moment until then, up to
/// `BRIDGE_REQUEST_TIMEOUT_SECONDS` after their receipt. Refused with nothing written, before anything is sent to
/// GreyCat or by GreyCat itself, the write is given back (`give_back`): its bytes leave the reservations without
/// entering the window.
pub struct Ticket {
    volume: Arc<Volume>,
    key: String,
    bytes: u64,
    /// Given back or ended: nothing more to do.
    done: AtomicBool,
}

impl Ticket {
    /// The bytes held.
    pub fn bytes(&self) -> u64 {
        self.bytes
    }

    /// The write was refused with nothing written: its bytes leave the held writes, uncounted.
    pub fn give_back(&self) {
        if !self.done.swap(true, Ordering::SeqCst) {
            self.volume
                .release_held(&self.key, self.bytes, 0, Instant::now());
        }
    }

    /// The write is over at `now`: its bytes leave the held writes and enter the window at that instant.
    pub fn end(self, now: Instant) {
        self.ended(now);
    }

    fn ended(&self, now: Instant) {
        if !self.done.swap(true, Ordering::SeqCst) {
            self.volume
                .release_held(&self.key, self.bytes, self.bytes, now);
        }
    }
}

/// A ticket is dropped when its request ends, whatever the path (response, refusal, panic caught further up): its
/// write ends then.
impl Drop for Ticket {
    fn drop(&mut self) {
        self.ended(Instant::now());
    }
}

/// The write volume quota per client (`BRIDGE_WRITE_MIB_PER_MINUTE`): never more than `per_minute` bytes written
/// over any one-minute sliding window, bursts included. Each client has its own window: a client under its quota is
/// never hindered by another.
///
/// What counts: the body of each write (SPARQL update, upload to `/store` and `/greycat/store`), at least
/// `WRITE_FLOOR`, each `LOAD` document received, and the bytes of the triples the write makes GreyCat write or remove
/// beyond what is already counted for it. A write the quota refuses adds nothing: the bytes of that refusal are not
/// counted, though the `LOAD` documents the same request already received stay counted.
/// A write refused before anything is sent to GreyCat, or refused with nothing written (per-client throttle, client
/// turn, full queue, token right, GreyCat's refusal of a token right or of the quota, the quota's own 413 and 409),
/// is given back (`Ticket::give_back`): otherwise a read-only token derived from another would drain its holder's
/// quota, which it shares. Any other counted write stays counted, whatever its outcome.
///
/// A body, a `LOAD` document and a send of changes are held (`hold`) from their admission to the end of their request,
/// as a reservation, then dated in the window at that end (`Ticket`): GreyCat may write them at any moment until then,
/// which can be minutes after their receipt (a write waits for the lock, an update of the GreyCat-native architecture
/// has no lock and lasts up to `BRIDGE_REQUEST_TIMEOUT_SECONDS`). Dated at their receipt, they would leave the window
/// while still being written, and a second body would be admitted into the same minute.
///
/// The written bytes are taken in two ways:
/// - the bridge knows the changes before sending them (the embedded Oxigraph architecture, uploads): it holds them
///   with `hold` before sending, and refuses everything beyond;
/// - GreyCat computes the update (the GreyCat-native architecture): the bridge first reserves a small slice of the
///   client's quota (`reserve`: a sixteenth of it, or what is left if less), GreyCat refuses outright an update that
///   would write more and says what it needs, the bridge then reserves exactly that, all or nothing
///   (`Reservation::exactly`), and the bridge counts what GreyCat says it wrote (`Reservation::settle`).
///
/// Invariant, per client, at every instant, outside what `force` counts: the bytes in its sliding minute plus its
/// running reservations never exceed `per_minute`. Every admission (`hold`, `reserve`, `Reservation::exactly` and
/// `at_least`) checks it all or nothing, under the one lock that holds both the window and the reservations of every
/// client; `Reservation::settle` and `Ticket::end` replace a reservation by what was written, which never exceeds it
/// (GreyCat refuses beyond), dated at the end of the write. A byte written at instant `w` is therefore reserved until
/// its write ends, at `e` after `w`, then in the window until `e` plus one minute: at the last instant of any sliding
/// minute that holds `w`, it is still counted. No sliding minute holds more than the quota, however late GreyCat
/// writes. `force` alone counts without refusal (a `LOAD` document received under the lock, see the table of
/// overshoots in operations.md): the client's next writes then wait for these bytes to leave its window.
///
/// The counters name no identity: one series per client kind (`token`, `password`, `anonymous`).
/// `/metrics` is readable by every bridge account and by the platform collector: a token name there would say who writes.
///
/// This is the safety net against disk exhaustion: GreyCat 8.4 rewrites a whole block or leaf at each
/// change and never releases the copy of a block larger than about 4 MB. Whatever path is found, what an
/// account makes GreyCat write is bounded by its quota.
pub struct Volume {
    per_minute: u64,
    /// Per client: its sliding minute and its running reservations, under one lock.
    clients: Mutex<HashMap<String, Account>>,
    /// Per client kind (`token`, `password`, `anonymous`): bytes counted, and writes refused by the quota.
    counted: Mutex<BTreeMap<String, (u64, u64)>>,
}

/// One client of the write volume quota.
#[derive(Default)]
struct Account {
    /// What was counted in the last minute, oldest first.
    window: std::collections::VecDeque<(Instant, u64)>,
    /// The bytes reserved for the updates GreyCat is computing for it right now (`Reservation`): what an update does
    /// not write comes back when it ends.
    reserved: u64,
    /// The bytes of its writes held until their request ends (`Ticket`): they then enter the window, for a minute.
    held: u64,
}

impl Account {
    fn forget(&mut self, now: Instant) {
        while self
            .window
            .front()
            .is_some_and(|(at, _)| now.saturating_duration_since(*at) >= Duration::from_secs(60))
        {
            self.window.pop_front();
        }
    }

    fn in_window(&self) -> u64 {
        self.window.iter().map(|(_, n)| n).sum()
    }

    /// Everything counted for the client now: its window, its reservations and its held writes.
    fn counted(&self) -> u64 {
        self.in_window()
            .saturating_add(self.reserved)
            .saturating_add(self.held)
    }

    /// What `bytes` more would get, all or nothing, against the window, the reservations and the held writes: `Taken`
    /// if they fit. Nothing is changed.
    fn admits(&self, bytes: u64, per_minute: u64) -> Charge {
        if bytes > per_minute {
            Charge::Never
        } else if self.counted().saturating_add(bytes) <= per_minute {
            Charge::Taken
        } else {
            Charge::Wait
        }
    }
}

/// A reservation on a client's write volume quota, for an update GreyCat computes. It is settled once, by `settle`
/// with what GreyCat wrote; dropped without being settled (a panic caught further up, a path that forgot it), it
/// counts as written whole: GreyCat may have applied the update within it. It never stays reserved for ever.
pub struct Reservation<'a> {
    volume: &'a Volume,
    key: String,
    label: String,
    bytes: u64,
    settled: bool,
}

impl Reservation<'_> {
    /// The bytes reserved.
    pub fn bytes(&self) -> u64 {
        self.bytes
    }

    /// Gives back this reservation and reserves exactly `bytes` in its place, all or nothing, in one step. Refused
    /// (`Wait`, `Never`), it no longer holds anything: the refusal is counted as a quota refusal.
    pub fn exactly(&mut self, bytes: u64, now: Instant) -> Charge {
        self.replaced(bytes, false, now)
    }

    /// The same, but reserves the whole free rest of the client's quota once at least `bytes` fit: for an update that
    /// may need more than it has stated so far. `settle` gives back what it does not write.
    pub fn at_least(&mut self, bytes: u64, now: Instant) -> Charge {
        self.replaced(bytes, true, now)
    }

    fn replaced(&mut self, bytes: u64, whole_rest: bool, now: Instant) -> Charge {
        let charge = {
            let mut clients = locked(&self.volume.clients, "write volume quota");
            let account = self.volume.account(&mut clients, &self.key, now);
            account.reserved = account.reserved.saturating_sub(self.bytes);
            let charge = account.admits(bytes, self.volume.per_minute);
            self.bytes = if charge == Charge::Taken {
                let held = if whole_rest {
                    self.volume.per_minute.saturating_sub(account.counted())
                } else {
                    bytes
                };
                account.reserved += held;
                held
            } else {
                0
            };
            charge
        };
        if charge != Charge::Taken {
            self.volume.refused(&self.label);
        }
        charge
    }

    /// Releases the reservation, and counts in its place the bytes `used` the write really took, with no refusal:
    /// they fitted within the reservation.
    pub fn settle(mut self, used: u64, now: Instant) {
        self.settled = true;
        self.volume
            .settle(&self.key, &self.label, self.bytes, used, now);
    }
}

impl Drop for Reservation<'_> {
    fn drop(&mut self) {
        if !self.settled {
            self.volume.settle(
                &self.key,
                &self.label,
                self.bytes,
                self.bytes,
                Instant::now(),
            );
        }
    }
}

impl Volume {
    pub fn new(per_minute: u64) -> Self {
        Self {
            per_minute,
            clients: Mutex::new(HashMap::new()),
            counted: Mutex::new(BTreeMap::new()),
        }
    }

    /// The quota for one minute, in bytes.
    pub fn per_minute(&self) -> u64 {
        self.per_minute
    }

    /// The slice first reserved for an update GreyCat computes: a sixteenth of the quota (4 MiB at the default). Four
    /// updates running at once for one client (`BRIDGE_CLIENT_CONCURRENCY_LIMIT`) hold a quarter of its quota at most.
    pub fn slice(&self) -> u64 {
        (self.per_minute / 16).max(1)
    }

    /// The client's account, its window cleared of what is older than a minute. Beyond `KNOWN_MAX` clients, those
    /// with nothing counted and nothing reserved are forgotten: forgetting them gives them nothing back.
    fn account<'a>(
        &self,
        clients: &'a mut HashMap<String, Account>,
        key: &str,
        now: Instant,
    ) -> &'a mut Account {
        if clients.len() >= KNOWN_MAX {
            clients.retain(|_, account| {
                account.forget(now);
                !account.window.is_empty() || account.reserved > 0 || account.held > 0
            });
        }
        let account = clients.entry(key.to_owned()).or_default();
        account.forget(now);
        account
    }

    /// Reserves for client `key`, at instant `now`, the slice (`slice`), or what is left of its quota if that is
    /// less (window, running reservations and held writes deducted).
    pub fn reserve(&self, key: &str, label: &str, now: Instant) -> Reservation<'_> {
        let mut clients = locked(&self.clients, "write volume quota");
        let account = self.account(&mut clients, key, now);
        let left = self.per_minute.saturating_sub(account.counted());
        let bytes = left.min(self.slice());
        account.reserved += bytes;
        Reservation {
            volume: self,
            key: key.to_owned(),
            label: label.to_owned(),
            bytes,
            settled: false,
        }
    }

    /// Releases `reserved` bytes of the client's reservations, and counts in their place the bytes `used`, in the same
    /// step: nothing can slip in between.
    fn settle(&self, key: &str, label: &str, reserved: u64, used: u64, now: Instant) {
        self.release(key, reserved, used, now);
        if used > 0 {
            locked(&self.counted, "write quota counters")
                .entry(label.to_owned())
                .or_insert((0, 0))
                .0 += used;
        }
    }

    /// `settle` without the counters.
    fn release(&self, key: &str, reserved: u64, used: u64, now: Instant) {
        let mut clients = locked(&self.clients, "write volume quota");
        let account = self.account(&mut clients, key, now);
        account.reserved = account.reserved.saturating_sub(reserved);
        if used > 0 {
            account.window.push_back((now, used));
        }
    }

    /// The same for a held write (`Ticket`), whose bytes were counted at its admission: `held` bytes leave the held
    /// writes, and `used` enter the window.
    fn release_held(&self, key: &str, held: u64, used: u64, now: Instant) {
        let mut clients = locked(&self.clients, "write volume quota");
        let account = self.account(&mut clients, key, now);
        account.held = account.held.saturating_sub(held);
        if used > 0 {
            account.window.push_back((now, used));
        }
    }

    /// Counts a write refused by the quota after it was sent to GreyCat.
    pub fn refused(&self, label: &str) {
        locked(&self.counted, "write quota counters")
            .entry(label.to_owned())
            .or_insert((0, 0))
            .1 += 1;
    }

    /// Admits `bytes` bytes for client `key`, at instant `now`, if they fit within its sliding minute, its running
    /// reservations and held writes deducted, and holds them until the write ends (`Ticket`). All or nothing: a write
    /// that would exceed it is not counted at all. `own`: the bytes the same request already holds (its body, its
    /// documents), which leave only after it: beyond the quota with them, the request can never pass (`Never`), and
    /// waiting would not help. `label` is the client kind the counters name, never a name; the counters take the bytes
    /// at once, and keep them even if the write is given back.
    pub fn hold(
        volume: &Arc<Self>,
        key: &str,
        label: &str,
        (own, bytes): (u64, u64),
        now: Instant,
    ) -> Result<Ticket, Charge> {
        let charge = {
            let mut clients = locked(&volume.clients, "write volume quota");
            let account = volume.account(&mut clients, key, now);
            let charge = if own.saturating_add(bytes) > volume.per_minute {
                Charge::Never
            } else {
                account.admits(bytes, volume.per_minute)
            };
            if charge == Charge::Taken {
                account.held += bytes;
            }
            charge
        };
        volume.counts(label, &charge, bytes);
        match charge {
            Charge::Taken => Ok(Ticket {
                volume: Arc::clone(volume),
                key: key.to_owned(),
                bytes,
                done: AtomicBool::new(false),
            }),
            refused => Err(refused),
        }
    }

    /// `hold`, for a write that ends at the instant it is admitted: its bytes go straight into the window.
    #[cfg(test)]
    pub fn take(&self, key: &str, label: &str, bytes: u64, now: Instant) -> Charge {
        let charge = {
            let mut clients = locked(&self.clients, "write volume quota");
            let account = self.account(&mut clients, key, now);
            let charge = account.admits(bytes, self.per_minute);
            if charge == Charge::Taken {
                account.window.push_back((now, bytes));
            }
            charge
        };
        self.counts(label, &charge, bytes);
        charge
    }

    fn counts(&self, label: &str, charge: &Charge, bytes: u64) {
        let mut counted = locked(&self.counted, "write quota counters");
        let of = counted.entry(label.to_owned()).or_insert((0, 0));
        match charge {
            Charge::Taken => of.0 += bytes,
            _ => of.1 += 1,
        }
    }

    /// Counts `bytes` bytes received without being able to refuse them: a `LOAD` document read after its request was
    /// read, under the lock. The write is done. The client's next writes wait until these bytes leave its window.
    pub fn force(&self, key: &str, label: &str, bytes: u64, now: Instant) {
        self.settle(key, label, 0, bytes, now);
    }

    /// The quota counters in the Prometheus text format.
    pub fn render(&self) -> String {
        let counted = locked(&self.counted, "write quota counters").clone();
        let mut out = String::from(
            "# HELP bridge_write_bytes_total Bytes counted against the write volume quota, by client kind: bodies received (at least 64 KiB per write), LOAD documents, and triples written or removed beyond that.\n# TYPE bridge_write_bytes_total counter\n",
        );
        for (label, (bytes, _)) in &counted {
            out.push_str(&format!(
                "bridge_write_bytes_total{{kind=\"{}\"}} {bytes}\n",
                label_value(label)
            ));
        }
        out.push_str("# HELP bridge_write_quota_refusals_total Writes refused by the write volume quota (BRIDGE_WRITE_MIB_PER_MINUTE), by client kind.\n# TYPE bridge_write_quota_refusals_total counter\n");
        for (label, (_, refused)) in &counted {
            out.push_str(&format!(
                "bridge_write_quota_refusals_total{{kind=\"{}\"}} {refused}\n",
                label_value(label)
            ));
        }
        out
    }
}

/// A Prometheus label value: backslash, double quote and newline escaped.
fn label_value(text: &str) -> String {
    text.replace('\\', "\\\\")
        .replace('"', "\\\"")
        .replace('\n', "\\n")
}

/// The size of GreyCat storage on disk, read by the bridge (`Bridge::survey_storage`): the bytes of the
/// zone files, including copies GreyCat does not release (`runtime::Runtime::info`, `disk_data_bytes`, read by
/// `diagnostic::storage_bytes`). `GC_STORE_SIZE` does not count these copies: this size is what fills the disk.
#[derive(Default)]
pub struct Storage {
    bytes: AtomicU64,
    known: std::sync::atomic::AtomicBool,
    failures: AtomicU64,
    failing: std::sync::atomic::AtomicBool,
}

impl Storage {
    /// Records a reading. A failed reading keeps the last known size and is counted. The log reports the first failure
    /// of a run, then the recovery.
    pub fn surveyed(&self, read: Result<u64, String>) {
        match read {
            Ok(bytes) => {
                self.bytes.store(bytes, Ordering::Relaxed);
                self.known.store(true, Ordering::Relaxed);
                if self.failing.swap(false, Ordering::Relaxed) {
                    say("GreyCat storage size reading working again");
                }
            }
            Err(why) => {
                self.failures.fetch_add(1, Ordering::Relaxed);
                if !self.failing.swap(true, Ordering::Relaxed) {
                    warn(&format!(
                        "GreyCat storage size reading failed, the last known size is kept (counter bridge_greycat_store_poll_failures_total): {why}"
                    ));
                }
            }
        }
    }

    /// The size and the failed readings in the Prometheus text format. The size is only written after a first
    /// successful reading: a zero would pass for empty storage.
    pub fn render(&self) -> String {
        let mut out = String::new();
        if self.known.load(Ordering::Relaxed) {
            out.push_str(&format!("# HELP bridge_greycat_store_bytes Bytes of the GreyCat storage zone files, unreleased copies included (last successful reading).\n# TYPE bridge_greycat_store_bytes gauge\nbridge_greycat_store_bytes {}\n", self.bytes.load(Ordering::Relaxed)));
        }
        out.push_str(&format!("# HELP bridge_greycat_store_poll_failures_total Failed readings of the GreyCat storage size.\n# TYPE bridge_greycat_store_poll_failures_total counter\nbridge_greycat_store_poll_failures_total {}\n", self.failures.load(Ordering::Relaxed)));
        out
    }
}

/// The duration watchdog: a thread that interrupts the computation of any request that has reached its deadline.
///
/// The Oxigraph engine only stops by itself when it asks the source for something again. A
/// pure computation request (a product of `VALUES`, a sort) never does. The watchdog then raises
/// the interruption flag the engine checks while computing.
pub struct Watchdog {
    watched: Mutex<
        Vec<(
            Instant,
            spareval::CancellationToken,
            std::sync::Arc<std::sync::atomic::AtomicBool>,
        )>,
    >,
}

/// While this guard lives, the request is watched. Dropping it, at the end of the request, removes it.
pub struct Watched {
    done: std::sync::Arc<std::sync::atomic::AtomicBool>,
}

impl Drop for Watched {
    fn drop(&mut self) {
        self.done.store(true, Ordering::Relaxed);
    }
}

impl Watchdog {
    /// Starts the watchdog thread, which checks the deadlines every `every`.
    pub fn start(every: std::time::Duration) -> std::sync::Arc<Self> {
        let watchdog = std::sync::Arc::new(Self {
            watched: Mutex::new(Vec::new()),
        });
        let held = std::sync::Arc::clone(&watchdog);
        std::thread::spawn(move || {
            loop {
                std::thread::sleep(every);
                held.sweep(Instant::now());
            }
        });
        watchdog
    }

    /// Watches a request until its deadline.
    pub fn watch(&self, deadline: Instant, cancel: spareval::CancellationToken) -> Watched {
        let done = std::sync::Arc::new(std::sync::atomic::AtomicBool::new(false));
        locked(&self.watched, "duration watchdog").push((
            deadline,
            cancel,
            std::sync::Arc::clone(&done),
        ));
        Watched { done }
    }

    /// Interrupts the requests that have reached their deadline, and forgets those that are finished.
    pub fn sweep(&self, now: Instant) {
        let mut watched = locked(&self.watched, "duration watchdog");
        watched.retain(|(deadline, cancel, done)| {
            if done.load(Ordering::Relaxed) {
                return false;
            }
            if now >= *deadline {
                cancel.cancel();
                return false;
            }
            true
        });
    }

    #[cfg(test)]
    fn count(&self) -> usize {
        self.watched
            .lock()
            .map(|watched| watched.len())
            .unwrap_or(0)
    }
}

/// Upper bounds of the counted durations, in seconds: the duration histogram.
const DURATION_BOUNDS: [f64; 10] = [0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 10.0, 60.0, 300.0];

/// The bridge counters since it started.
pub struct Metrics {
    started: Instant,
    pub running: AtomicU64,
    by_architecture_and_status: Mutex<BTreeMap<(String, u16), u64>>,
    durations: [AtomicU64; 10],
    duration_ms: AtomicU64,
    count: AtomicU64,
    calls: AtomicU64,
    rows: AtomicU64,
    bytes: AtomicU64,
    pub throttled: AtomicU64,
    /// The received requests that do not have their response yet: admission, body reading and waiting included.
    pub open_requests: AtomicU64,
    /// The connections closed without a response because the connection ceiling was reached.
    pub refused_connections: AtomicU64,
    /// The responses whose send was cut: a client that no longer reads, or reads too slowly.
    pub cut_sends: AtomicU64,
    /// The replays of conflicting writes made by the compute processes. Those the bridge makes itself are counted
    /// in `protocol::REPLAYS_HERE`.
    pub replays: AtomicU64,
    /// The writes of the embedded Oxigraph architecture waiting for the write lock, and those refused for lack of room
    /// or time.
    pub writes_waiting: AtomicU64,
    pub writes_refused: AtomicU64,
    /// The calls to another instance (`SERVICE`) requested by the compute processes, and those without a response.
    /// Those the bridge makes itself are counted in `federation::CALLS_HERE` and `FAILURES_HERE`.
    pub remote_calls: AtomicU64,
    pub remote_failures: AtomicU64,
}

impl Metrics {
    pub fn new(now: Instant) -> Self {
        Self {
            started: now,
            running: AtomicU64::new(0),
            by_architecture_and_status: Mutex::new(BTreeMap::new()),
            durations: std::array::from_fn(|_| AtomicU64::new(0)),
            duration_ms: AtomicU64::new(0),
            count: AtomicU64::new(0),
            calls: AtomicU64::new(0),
            rows: AtomicU64::new(0),
            bytes: AtomicU64::new(0),
            throttled: AtomicU64::new(0),
            open_requests: AtomicU64::new(0),
            refused_connections: AtomicU64::new(0),
            cut_sends: AtomicU64::new(0),
            replays: AtomicU64::new(0),
            writes_waiting: AtomicU64::new(0),
            writes_refused: AtomicU64::new(0),
            remote_calls: AtomicU64::new(0),
            remote_failures: AtomicU64::new(0),
        }
    }

    /// Counts a finished request. `architecture` says who answered: "oxigraph", "greycat", or "bridge" for what the
    /// bridge settles alone.
    pub fn record(
        &self,
        architecture: &str,
        status: u16,
        milliseconds: u64,
        calls: u64,
        rows: u64,
        bytes: u64,
    ) {
        *locked(&self.by_architecture_and_status, "request counters")
            .entry((architecture.to_owned(), status))
            .or_insert(0) += 1;
        let seconds = milliseconds as f64 / 1000.0;
        for (bound, counter) in DURATION_BOUNDS.iter().zip(&self.durations) {
            if seconds <= *bound {
                counter.fetch_add(1, Ordering::Relaxed);
            }
        }
        self.duration_ms.fetch_add(milliseconds, Ordering::Relaxed);
        self.count.fetch_add(1, Ordering::Relaxed);
        self.calls.fetch_add(calls, Ordering::Relaxed);
        self.rows.fetch_add(rows, Ordering::Relaxed);
        self.bytes.fetch_add(bytes, Ordering::Relaxed);
    }

    /// The counters in the Prometheus text format.
    pub fn render(&self, now: Instant) -> String {
        let mut out = String::new();
        let mut metric = |name: &str, kind: &str, help: &str| {
            out.push_str(&format!("# HELP {name} {help}\n# TYPE {name} {kind}\n"));
        };
        metric(
            "bridge_requests_total",
            "counter",
            "Finished requests, by architecture and by HTTP status.",
        );
        let counts = locked(&self.by_architecture_and_status, "request counters").clone();
        let mut lines = String::new();
        for ((architecture, status), count) in &counts {
            lines.push_str(&format!(
                "bridge_requests_total{{architecture=\"{architecture}\",status=\"{status}\"}} {count}\n"
            ));
        }
        metric(
            "bridge_request_duration_seconds",
            "histogram",
            "Request duration.",
        );
        for (bound, counter) in DURATION_BOUNDS.iter().zip(&self.durations) {
            lines.push_str(&format!(
                "bridge_request_duration_seconds_bucket{{le=\"{bound}\"}} {}\n",
                counter.load(Ordering::Relaxed)
            ));
        }
        let count = self.count.load(Ordering::Relaxed);
        lines.push_str(&format!(
            "bridge_request_duration_seconds_bucket{{le=\"+Inf\"}} {count}\n"
        ));
        lines.push_str(&format!(
            "bridge_request_duration_seconds_sum {}\n",
            self.duration_ms.load(Ordering::Relaxed) as f64 / 1000.0
        ));
        lines.push_str(&format!("bridge_request_duration_seconds_count {count}\n"));
        metric(
            "bridge_requests_open",
            "gauge",
            "Received requests without a response yet: admission, body reading and waiting included.",
        );
        lines.push_str(&format!(
            "bridge_requests_open {}\n",
            self.open_requests.load(Ordering::Relaxed)
        ));
        metric(
            "bridge_connections_refused_total",
            "counter",
            "Connections closed without a response: connection ceiling reached.",
        );
        lines.push_str(&format!(
            "bridge_connections_refused_total {}\n",
            self.refused_connections.load(Ordering::Relaxed)
        ));
        metric(
            "bridge_sends_cut_total",
            "counter",
            "Responses whose send was cut: a client that no longer reads, or reads too slowly.",
        );
        lines.push_str(&format!(
            "bridge_sends_cut_total {}\n",
            self.cut_sends.load(Ordering::Relaxed)
        ));
        metric(
            "bridge_abandoned_reads",
            "gauge",
            "Reads their client has left that GreyCat is still computing: each holds a bridge thread, not a worker thread.",
        );
        lines.push_str(&format!(
            "bridge_abandoned_reads {}\n",
            LEFT_READS.load(Ordering::Relaxed)
        ));
        metric(
            "bridge_writes_replayed_total",
            "counter",
            "Replays of writes GreyCat refused because they conflicted with another write to the same graph.",
        );
        lines.push_str(&format!(
            "bridge_writes_replayed_total {}\n",
            self.replays.load(Ordering::Relaxed)
                + crate::protocol::REPLAYS_HERE.load(Ordering::Relaxed)
        ));
        metric(
            "bridge_writes_waiting",
            "gauge",
            "Writes of the embedded Oxigraph architecture waiting for the write lock: they go through one at a time.",
        );
        lines.push_str(&format!(
            "bridge_writes_waiting {}\n",
            self.writes_waiting.load(Ordering::Relaxed)
        ));
        metric(
            "bridge_writes_refused_total",
            "counter",
            "Writes of the embedded Oxigraph architecture refused (503): lock waited for too long, or too many writes waiting.",
        );
        lines.push_str(&format!(
            "bridge_writes_refused_total {}\n",
            self.writes_refused.load(Ordering::Relaxed)
        ));
        metric(
            "bridge_federation_calls_total",
            "counter",
            "Calls to another instance requested by SERVICE blocks, refusals included.",
        );
        lines.push_str(&format!(
            "bridge_federation_calls_total {}\n",
            self.remote_calls.load(Ordering::Relaxed)
                + crate::federation::CALLS_HERE.load(Ordering::Relaxed)
        ));
        metric(
            "bridge_federation_failures_total",
            "counter",
            "Calls to another instance without a response: address refused, loop, call ceiling, instance unreachable, status other than 200, response too large or too late.",
        );
        lines.push_str(&format!(
            "bridge_federation_failures_total {}\n",
            self.remote_failures.load(Ordering::Relaxed)
                + crate::federation::FAILURES_HERE.load(Ordering::Relaxed)
        ));
        metric(
            "bridge_log_lines_lost_total",
            "counter",
            "Log lines lost: the log queue was full (reader too slow).",
        );
        lines.push_str(&format!(
            "bridge_log_lines_lost_total {}\n",
            LOG_LOST.load(Ordering::Relaxed)
        ));
        metric(
            "bridge_greycat_calls_total",
            "counter",
            "Calls made to GreyCat.",
        );
        lines.push_str(&format!(
            "bridge_greycat_calls_total {}\n",
            self.calls.load(Ordering::Relaxed)
        ));
        metric(
            "bridge_triples_read_total",
            "counter",
            "Triples read from GreyCat.",
        );
        lines.push_str(&format!(
            "bridge_triples_read_total {}\n",
            self.rows.load(Ordering::Relaxed)
        ));
        metric(
            "bridge_response_bytes_total",
            "counter",
            "Bytes returned to clients, before compression.",
        );
        lines.push_str(&format!(
            "bridge_response_bytes_total {}\n",
            self.bytes.load(Ordering::Relaxed)
        ));
        metric(
            "bridge_rate_limited_total",
            "counter",
            "Requests refused by the per-client rate limit (429).",
        );
        lines.push_str(&format!(
            "bridge_rate_limited_total {}\n",
            self.throttled.load(Ordering::Relaxed)
        ));
        metric(
            "bridge_requests_processing",
            "gauge",
            "Requests being processed.",
        );
        lines.push_str(&format!(
            "bridge_requests_processing {}\n",
            self.running.load(Ordering::Relaxed)
        ));
        metric(
            "bridge_uptime_seconds",
            "gauge",
            "Seconds since the bridge started.",
        );
        lines.push_str(&format!(
            "bridge_uptime_seconds {}\n",
            now.duration_since(self.started).as_secs()
        ));
        // the headers were written in metric order: each block of lines follows its own header
        let mut merged = String::new();
        let mut blocks = lines.lines().peekable();
        for header in out.lines().collect::<Vec<_>>().chunks(2) {
            let name = header[0].split(' ').nth(2).unwrap_or("");
            merged.push_str(header[0]);
            merged.push('\n');
            merged.push_str(header[1]);
            merged.push('\n');
            while blocks.peek().is_some_and(|line| line.starts_with(name)) {
                merged.push_str(blocks.next().unwrap_or(""));
                merged.push('\n');
            }
        }
        merged
    }
}

/// What a request does, for the log: its kind, and for a write what it touches.
/// Kinds: `query`, `update`, `graph_read`, `graph_write`, `description`, `other`.
/// The detail of an update is the sequence of its operations (`INSERT`, `DELETE`, `LOAD`...), never its data.
pub fn operation(
    method: &str,
    url: &str,
    content_type: Option<&str>,
    body: &[u8],
) -> (&'static str, String) {
    let (path, query) = url.split_once('?').unwrap_or((url, ""));
    if path.starts_with("/store") {
        let target = form_urlencoded::parse(query.as_bytes())
            .find_map(|(key, value)| match key.as_ref() {
                "graph" => Some(value.into_owned()),
                "default" => Some("default graph".to_owned()),
                _ => None,
            })
            .unwrap_or_else(|| {
                if path.len() > "/store".len() {
                    path.to_owned()
                } else {
                    "whole dataset".to_owned()
                }
            });
        let kind = if matches!(method, "GET" | "HEAD") {
            "graph_read"
        } else {
            "graph_write"
        };
        return (kind, format!("{method} {target}"));
    }
    if path != "/sparql" {
        return ("other", String::new());
    }
    let kind = content_type
        .map(|k| {
            k.split(';')
                .next()
                .unwrap_or("")
                .trim()
                .to_ascii_lowercase()
        })
        .unwrap_or_default();
    let form = |name: &str| -> Option<String> {
        let in_url = form_urlencoded::parse(query.as_bytes())
            .find(|(key, _)| key == name)
            .map(|(_, value)| value.into_owned());
        let in_body = (kind == "application/x-www-form-urlencoded")
            .then(|| {
                form_urlencoded::parse(body)
                    .find(|(key, _)| key == name)
                    .map(|(_, value)| value.into_owned())
            })
            .flatten();
        in_url.or(in_body)
    };
    let update = if kind == "application/sparql-update" {
        Some(String::from_utf8_lossy(body).into_owned())
    } else {
        form("update")
    };
    if let Some(text) = update {
        return ("update", operations(&text).join(" "));
    }
    if method == "GET" && form("query").is_none() {
        return ("description", String::new());
    }
    ("query", String::new())
}

/// The operations of an update, in order, a repeat in a row written once: the keywords `INSERT`, `DELETE`, `LOAD`,
/// `CLEAR`, `DROP`, `CREATE`, `COPY`, `MOVE`, `ADD`, in any case. Only a whole word outside IRIs, literals and comments
/// counts: `DROP SILENT GRAPH <urn:x:load>` is `DROP`, and neither `"load"`, `?load`, `ex:load` nor `"x"@load` is an
/// operation.
fn operations(text: &str) -> Vec<&'static str> {
    const KNOWN: [&str; 9] = [
        "INSERT", "DELETE", "LOAD", "CLEAR", "DROP", "CREATE", "COPY", "MOVE", "ADD",
    ];
    // a character of a name: a prefixed name, a variable, a language tag or a number is one run of these
    let in_name =
        |c: char| c.is_alphanumeric() || matches!(c, '_' | ':' | '?' | '$' | '@' | '-' | '.');
    // the text is walked in place, by byte offsets that always fall on a character boundary: nothing is copied, even
    // for an update of tens of mebibytes
    let mut words: Vec<&'static str> = Vec::new();
    let mut at = 0;
    while let Some(c) = text[at..].chars().next() {
        if c == '<' {
            // an IRI has no space, quote or brace before its `>`; otherwise `<` is the comparison
            let end = text[at + 1..]
                .find(|c: char| {
                    c.is_whitespace()
                        || matches!(c, '<' | '>' | '"' | '{' | '}' | '|' | '^' | '`' | '\\')
                })
                .map(|offset| at + 1 + offset);
            at = match end {
                Some(end) if text.as_bytes()[end] == b'>' => end + 1,
                _ => at + 1,
            };
        } else if c == '"' || c == '\'' {
            let triple = if c == '"' { "\"\"\"" } else { "'''" };
            let long = text[at..].starts_with(triple);
            let mut next = at + if long { 3 } else { 1 };
            loop {
                match text[next..].chars().next() {
                    None => break,
                    // an escape: the backslash and the character it escapes
                    Some('\\') => {
                        next += 1 + text[next + 1..].chars().next().map_or(0, char::len_utf8);
                    }
                    Some(q) if q == c && (!long || text[next..].starts_with(triple)) => {
                        next += if long { 3 } else { 1 };
                        break;
                    }
                    Some(q) => next += q.len_utf8(),
                }
            }
            at = next;
        } else if c == '#' {
            at = text[at..]
                .find(['\n', '\r'])
                .map_or(text.len(), |offset| at + offset);
        } else if in_name(c) {
            let end = text[at..]
                .find(|c: char| !in_name(c))
                .map_or(text.len(), |offset| at + offset);
            let word = text[at..end].trim_matches('.');
            if let Some(known) = KNOWN.iter().find(|known| known.eq_ignore_ascii_case(word))
                && words.last() != Some(known)
            {
                words.push(known);
            }
            at = end;
        } else {
            at += c.len_utf8();
        }
    }
    words
}

/// What the log keeps of a request.
pub struct Record<'a> {
    pub id: &'a str,
    pub method: &'a str,
    pub path: &'a str,
    pub architecture: &'a str,
    pub kind: &'a str,
    pub detail: &'a str,
    pub status: u16,
    pub milliseconds: u64,
    pub calls: u64,
    pub rows: u64,
    pub bytes: u64,
    pub caller: &'a Caller,
}

/// The instant in ISO 8601, in Coordinated Universal Time, from the seconds elapsed since 1970.
pub fn iso(seconds: u64) -> String {
    let days = (seconds / 86_400) as i64;
    let rest = seconds % 86_400;
    // from the number of days to the calendar date (Howard Hinnant's civil algorithm)
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let day_of_era = z.rem_euclid(146_097);
    let year_of_era =
        (day_of_era - day_of_era / 1_460 + day_of_era / 36_524 - day_of_era / 146_096) / 365;
    let day_of_year = day_of_era - (365 * year_of_era + year_of_era / 4 - year_of_era / 100);
    let shifted_month = (5 * day_of_year + 2) / 153;
    let day = day_of_year - (153 * shifted_month + 2) / 5 + 1;
    let month = if shifted_month < 10 {
        shifted_month + 3
    } else {
        shifted_month - 9
    };
    let year = year_of_era + era * 400 + i64::from(month <= 2);
    format!(
        "{year:04}-{month:02}-{day:02}T{:02}:{:02}:{:02}Z",
        rest / 3600,
        rest % 3600 / 60,
        rest % 60
    )
}

/// The log line of a request: one JSON object per line, or a sentence.
pub fn line(record: &Record<'_>, at_seconds: u64, json: bool) -> String {
    if !json {
        // one line per request, whatever the client wrote: a line break becomes a space
        let flat = |text: &str| {
            text.chars()
                .map(|c| if c.is_control() { ' ' } else { c })
                .collect::<String>()
        };
        return format!(
            "request {}: {} {:?}, architecture {}, {}{}, status {}, {} calls to GreyCat, {} triples read, {} bytes returned, {} ms, {}",
            record.id,
            flat(record.method),
            // the path and the detail come from the client: in quotes, they cannot pass for bridge fields
            flat(record.path),
            record.architecture,
            record.kind,
            if record.detail.is_empty() {
                String::new()
            } else {
                format!(" ({:?})", flat(record.detail))
            },
            record.status,
            record.calls,
            record.rows,
            record.bytes,
            record.milliseconds,
            flat(
                record
                    .caller
                    .account
                    .as_deref()
                    .unwrap_or(&record.caller.address)
            )
        );
    }
    serde_json::json!({
        "timestamp": iso(at_seconds),
        "event": "request",
        "id": record.id,
        "method": record.method,
        "path": record.path,
        "architecture": record.architecture,
        "kind": record.kind,
        "detail": record.detail,
        "status": record.status,
        "duration_milliseconds": record.milliseconds,
        "greycat_calls": record.calls,
        "triples_read": record.rows,
        "bytes": record.bytes,
        "account": record.caller.account,
        "client": record.caller.address,
    })
    .to_string()
}

/// The log goes through a bounded queue and a separate writer thread: writing a line never blocks whoever
/// writes it. Without this, a log reader that no longer reads (full pipe) would block the workers, then the
/// connection thread, and the whole bridge would go silent, health check included.
static LOG_QUEUE: std::sync::OnceLock<std::sync::mpsc::SyncSender<(bool, String)>> =
    std::sync::OnceLock::new();
/// The lines lost because the log queue was full.
pub static LOG_LOST: AtomicU64 = AtomicU64::new(0);
/// The lines waiting to be written, and their bytes.
static LOG_WAITING: AtomicU64 = AtomicU64::new(0);
static LOG_BYTES: AtomicU64 = AtomicU64::new(0);
/// The most the log queue keeps in memory: 8 MiB. Beyond that, lines are lost and counted
/// (10,000 lines of 126 KiB would make 1.2 GiB).
const LOG_BYTES_MAX: u64 = 8 << 20;

/// The bytes the log thread has written: as long as this number moves, the log reader is reading.
static LOG_MOVED: AtomicU64 = AtomicU64::new(0);
/// The bridge is shutting down: the log thread starts no more lines.
static LOG_CLOSED: std::sync::atomic::AtomicBool = std::sync::atomic::AtomicBool::new(false);
/// The log thread is in the middle of a line.
static LOG_MIDLINE: std::sync::atomic::AtomicBool = std::sync::atomic::AtomicBool::new(false);

/// How long a non-blocking log output may stay full while a line is written: beyond that,
/// its reader no longer reads, and the line is lost. A blocking output (the ordinary case) waits in the kernel, and
/// it is then the log queue that loses its lines, counted (`LOG_BYTES_MAX`).
const LOG_STALL: std::time::Duration = std::time::Duration::from_secs(10);
/// The outputs whose last line was left cut in the middle: the next line there starts with a line break,
/// so that the rest of the log reads line by line.
static LOG_TORN: Mutex<Vec<i32>> = Mutex::new(Vec::new());

/// Writes a whole line to standard output (1) or standard error (2), unbuffered: each byte sent is
/// counted, so that shutdown knows whether the reader is still reading. False if the output has no reader left, or
/// if it stays full longer than `LOG_STALL`.
fn put(descriptor: i32, line: &[u8]) -> bool {
    put_within(descriptor, line, LOG_STALL)
}

/// `put`, waiting at most `stall` for a full output.
fn put_within(descriptor: i32, line: &[u8], stall: std::time::Duration) -> bool {
    let torn = locked(&LOG_TORN, "cut log outputs").contains(&descriptor);
    if torn {
        if written_within(descriptor, b"\n", stall) == 0 {
            return false;
        }
        locked(&LOG_TORN, "cut log outputs").retain(|torn| *torn != descriptor);
    }
    let done = written_within(descriptor, line, stall);
    if done > 0 && done < line.len() {
        locked(&LOG_TORN, "cut log outputs").push(descriptor);
    }
    done == line.len()
}

/// Writes `bytes`, and returns the number of bytes sent: fewer than all if the output refuses, or stays full longer
/// than `stall`. A full non-blocking output (`WouldBlock`) is waited for with `poll`, without spinning.
fn written_within(descriptor: i32, bytes: &[u8], stall: std::time::Duration) -> usize {
    let mut done = 0;
    while done < bytes.len() {
        // SAFETY: `write` reads `bytes.len() - done` bytes from a pointer that stays valid for the duration of the call.
        let written = unsafe {
            libc::write(
                descriptor,
                bytes[done..].as_ptr().cast(),
                bytes.len() - done,
            )
        };
        if let Ok(written) = usize::try_from(written) {
            done += written;
            LOG_MOVED.fetch_add(written as u64, Ordering::Relaxed);
            continue;
        }
        match std::io::Error::last_os_error().kind() {
            std::io::ErrorKind::Interrupted => {}
            std::io::ErrorKind::WouldBlock if writable_within(descriptor, stall) => {}
            _ => return done,
        }
    }
    done
}

/// Waits until the output accepts bytes again, at most `stall`. False at the deadline. A closed output or one in
/// error answers at once: the next write says why.
fn writable_within(descriptor: i32, stall: std::time::Duration) -> bool {
    let deadline = Instant::now() + stall;
    loop {
        let left = deadline.saturating_duration_since(Instant::now());
        let mut ask = libc::pollfd {
            fd: descriptor,
            events: libc::POLLOUT,
            revents: 0,
        };
        // `poll` counts in milliseconds: the remainder is rounded up, otherwise the wait ends before the deadline
        let millis = left.as_micros().div_ceil(1000);
        // SAFETY: a single `pollfd`, valid for the duration of the call.
        let ready = unsafe { libc::poll(&mut ask, 1, i32::try_from(millis).unwrap_or(i32::MAX)) };
        if ready > 0 {
            return true;
        }
        if left.is_zero() {
            return false;
        }
        // a signal received during the wait, or a wake-up slightly before the deadline, resumes it, until the deadline
        if ready < 0 && std::io::Error::last_os_error().kind() != std::io::ErrorKind::Interrupted {
            return false;
        }
    }
}

/// Writes a line from the log thread. Fail fast: a line the output refuses (no reader left, disk full) counts as
/// lost: `bridge_log_lines_lost_total`, and exit code 1 at shutdown, so that shutdown never reports an incomplete log
/// as complete.
fn put_counted(descriptor: i32, line: &[u8], lost: &AtomicU64) {
    if !put(descriptor, line) {
        lost.fetch_add(1, Ordering::Relaxed);
    }
}

/// Starts the log writer thread. Without this call (tests, commands), lines are written directly.
/// `Err`: the thread does not start, and the bridge does not start. Otherwise the log would stay silent without
/// any warning: its lines would wait in a queue nobody reads.
pub fn log_in_background(capacity: usize) -> Result<(), String> {
    let (queue, lines) = std::sync::mpsc::sync_channel::<(bool, String)>(capacity);
    let writer = std::thread::Builder::new()
        .name("log".into())
        .spawn(move || {
            for (error, mut line) in lines {
                // the order matters: shutdown reads "in the middle of a line" after closing the log
                LOG_MIDLINE.store(true, Ordering::SeqCst);
                if LOG_CLOSED.load(Ordering::SeqCst) {
                    LOG_MIDLINE.store(false, Ordering::SeqCst);
                    return;
                }
                let size = line.len() as u64;
                line.push('\n');
                put_counted(if error { 2 } else { 1 }, line.as_bytes(), &LOG_LOST);
                LOG_BYTES.fetch_sub(size, Ordering::Relaxed);
                LOG_WAITING.fetch_sub(1, Ordering::Relaxed);
                LOG_MIDLINE.store(false, Ordering::SeqCst);
            }
        });
    writer.map_err(|e| format!("cannot start the log thread: {e}"))?;
    // (a second call keeps the first thread; this one exits at once, its queue closed)
    let _ = LOG_QUEUE.set(queue);
    Ok(())
}

/// Waits for the pending lines to be written, at most `time`: at shutdown, so as not to lose the end of the log.
/// Returns true if the whole log is written, with no line lost since start-up. Otherwise the number of lost lines is
/// reported on standard error, and the bridge exit code must report it too.
pub fn log_flushed(time: std::time::Duration) -> bool {
    let until = Instant::now() + time;
    let second = std::time::Duration::from_secs(1);
    // while the log reader reads, we wait; if it reads no byte for one second, waiting is pointless
    let (mut last, mut moved) = (LOG_MOVED.load(Ordering::Relaxed), Instant::now());
    let mut waited = |still: &dyn Fn() -> bool, until: Instant| {
        while still() && Instant::now() < until && moved.elapsed() < second {
            std::thread::sleep(std::time::Duration::from_millis(5));
            let now = LOG_MOVED.load(Ordering::Relaxed);
            if now != last {
                (last, moved) = (now, Instant::now());
            }
        }
    };
    waited(&|| LOG_WAITING.load(Ordering::Relaxed) > 0, until);
    // The time is up, or the reader no longer reads: the log thread starts no more lines. The one it is writing
    // is finished as long as its reader reads: the last line of the log is not cut in the middle.
    LOG_CLOSED.store(true, Ordering::SeqCst);
    waited(
        &|| LOG_MIDLINE.load(Ordering::SeqCst),
        Instant::now() + 5 * second,
    );
    let (left, lost, cut) = (
        LOG_WAITING.load(Ordering::Relaxed),
        LOG_LOST.load(Ordering::Relaxed),
        LOG_MIDLINE.load(Ordering::SeqCst),
    );
    if left > 0 || lost > 0 {
        // What could not be written is reported directly, bypassing the queue, and without waiting for a standard
        // error reader that may no longer read: shutdown does not stay blocked on this message.
        let (said, saying) = std::sync::mpsc::channel();
        std::thread::spawn(move || {
            let end = if cut {
                ", the last line written is cut"
            } else {
                ""
            };
            let _ = writeln!(
                std::io::stderr(),
                "log: {left} lines not written at shutdown{end}, {lost} lost since start-up (log reader too slow)"
            );
            let _ = said.send(());
        });
        let _ = saying.recv_timeout(second);
    }
    // a log that lost lines earlier is not complete either
    left == 0 && lost == 0
}

/// A log line without line breaks or control characters: each becomes a space. A GreyCat error message, or an
/// address or a name coming from the caller, therefore cannot write a second line that would pass for a bridge line.
fn flat(line: &str) -> std::borrow::Cow<'_, str> {
    // U+2028 and U+2029 separate lines without being control characters: many log readers honour them
    let breaks = |c: char| c.is_control() || matches!(c, '\u{2028}' | '\u{2029}');
    if line.chars().any(breaks) {
        line.chars()
            .map(|c| if breaks(c) { ' ' } else { c })
            .collect::<String>()
            .into()
    } else {
        line.into()
    }
}

fn written(error: bool, line: &str) {
    let line = &*flat(line);
    match LOG_QUEUE.get() {
        Some(queue) => {
            let size = line.len() as u64;
            if LOG_BYTES.load(Ordering::Relaxed) + size > LOG_BYTES_MAX {
                LOG_LOST.fetch_add(1, Ordering::Relaxed);
                return;
            }
            LOG_WAITING.fetch_add(1, Ordering::Relaxed);
            LOG_BYTES.fetch_add(size, Ordering::Relaxed);
            if queue.try_send((error, line.to_owned())).is_err() {
                LOG_WAITING.fetch_sub(1, Ordering::Relaxed);
                LOG_BYTES.fetch_sub(size, Ordering::Relaxed);
                LOG_LOST.fetch_add(1, Ordering::Relaxed);
            }
        }
        None if error => {
            let _ = writeln!(std::io::stderr().lock(), "{line}");
        }
        None => {
            let _ = writeln!(std::io::stdout().lock(), "{line}");
        }
    }
}

/// Writes a line to the log, never blocking or failing. If the log queue is full, the line is
/// lost and counted (`bridge_log_lines_lost_total`).
pub fn say(line: &str) {
    // in a compute process, standard output carries the response: the log goes through standard error
    written(SAY_ON_STDERR.load(Ordering::Relaxed), line);
}

/// True in a compute process: see `say`.
pub static SAY_ON_STDERR: std::sync::atomic::AtomicBool = std::sync::atomic::AtomicBool::new(false);

/// Writes a line to the error log, never blocking or failing.
pub fn warn(line: &str) {
    written(true, line);
}

/// A shared byte budget: what the bridge keeps in memory for received bodies and responses not yet
/// sent. Without it, clients that do not read their responses, or several large sends at once, would make
/// the bridge take more than a gigabyte.
///
/// A take is granted or refused at once: nothing ever waits for room, and no client has a rank.
/// A waiting queue held by the workers would occupy them all, and the bridge would answer nothing more.
/// Its order would starve clients already served and block a take that fits behind a larger one.
///
/// Five rules share it out:
/// - a single client holds no more than a quarter of it;
/// - the last eighth is a reserve: only small takes (1 MiB at most) go into it. Clients that
///   hold large responses therefore do not shut the door on ordinary responses;
/// - a client that leaves a large response without reading it to the end (it leaves, or the bridge cuts its send) is
///   set aside: for ten seconds, then twice as long at each repeat, its large takes cannot raise
///   the budget above a quarter of the room for large takes. Without this, addresses would drop their response
///   before the bridge takes it back, ask for another at once, and thus hold the whole budget without
///   reading a byte;
/// - when responses are left in this way (three in ten seconds), the last quarter of that room is kept for
///   known clients: those that have read a large response to the end in the last ten minutes, and those that,
///   refused, have kept coming back for at least three seconds. Ever-new addresses, which never read anything and
///   never come back, do not get it;
/// - when large takes have been refused for lack of room for more than five seconds, the sends that are not moving
///   are cut, just enough to serve the last refused take (see `listen.rs`).
pub struct Budget {
    most: u64,
    /// What a single client can hold.
    share: u64,
    /// What the large takes leave free.
    reserve: u64,
    held: AtomicU64,
    rooms: Mutex<Rooms>,
    born: Instant,
    /// What places a client in the refusal table: drawn at random at start-up, so that no address can
    /// aim at another's slot.
    hashing: std::hash::RandomState,
}

/// The budget state, under a single lock.
#[derive(Default)]
struct Rooms {
    by_client: HashMap<String, u64>,
    /// The clients that left a large response unread: how many times, when, and until when they
    /// are set aside.
    left: HashMap<String, (u32, Instant, Instant)>,
    /// The instants of the latest large responses left unread, across all clients.
    leavings: std::collections::VecDeque<Instant>,
    /// The clients that read a large response to the end: when, and the size of the largest.
    read: HashMap<String, (Instant, u64)>,
    /// The clients whose large take has just been refused, in a fixed-size table: the client fingerprint,
    /// the instant of its first refusal and of its last, in milliseconds since the budget was created. A client
    /// that comes back keeps its slot. A new address that lands on the same slot takes it over. Nothing is kept there
    /// for anyone: it only says who comes back.
    refused: Vec<(u64, u64, u64)>,
    /// Large takes are being refused for lack of room: since when, the last time, and the full size of the
    /// last one (what its client would hold once served, not the chunk that was refused).
    starved: Option<(Instant, Instant, u64)>,
    /// The sends the bridge has just cut to serve a refused take: the instant, and the bytes they held.
    reclaimed: Vec<(Instant, u64)>,
}

/// The reads their client has left and that GreyCat has not answered yet: each holds a thread of its own
/// (see `listen::handled_aside`).
pub static LEFT_READS: std::sync::atomic::AtomicUsize = std::sync::atomic::AtomicUsize::new(0);

/// Why a take did not get its room.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum NoRoom {
    /// The take exceeds what one client can hold: coming back later will change nothing.
    Never,
    /// The budget, or the client's share, is taken for now.
    NotNow,
}

/// A take of at most this size goes into the budget reserve.
pub const SMALL_TAKE: u64 = 1 << 20;
/// How long a client that left a large response is set aside: doubled at each repeat, up to eight times.
pub const LEFT_ASIDE: std::time::Duration = std::time::Duration::from_secs(10);
/// The time after which a left response is forgotten.
const LEFT_FORGOTTEN: std::time::Duration = std::time::Duration::from_secs(120);
/// The number of left responses, within `LEAVINGS_TIME`, from which a share of the room is kept for clients that read.
const LEAVINGS_ALARM: usize = 3;
const LEAVINGS_TIME: std::time::Duration = std::time::Duration::from_secs(10);
/// How long a client that read a large response to the end counts as a client that reads.
const READ_KEPT: std::time::Duration = std::time::Duration::from_secs(600);
/// A response read to the end makes its client a reading client for takes up to this many times its size.
/// Reading 70 KiB does not open the last quarter of the room to a take of 13 MiB. Being known
/// costs what it brings: having read half of what one asks for.
const READ_VOUCHES: u64 = 2;
/// A refused client that has been coming back for this long is a known client, as long as it comes back at least every fifteen seconds.
const BACK_SINCE: std::time::Duration = std::time::Duration::from_secs(3);
const BACK_KEPT: std::time::Duration = std::time::Duration::from_secs(15);
/// The number of slots in the refusal table: 1.5 MiB, taken at the first refusal.
const REFUSED_SLOTS: usize = 1 << 16;
/// After refusals for lack of room for this long, the sends that are not moving are cut to serve the refused take.
pub const RECLAIM_AFTER: std::time::Duration = std::time::Duration::from_secs(5);
/// With no refusal for this long, nobody lacks room any more. A refused client comes back after two seconds at
/// least, and with the embedded Oxigraph architecture its response is computed again before being refused again: this time covers both.
const STARVED_KEPT: std::time::Duration = std::time::Duration::from_secs(15);

/// Bytes taken from the budget, given back when this value is dropped.
pub struct Held {
    budget: std::sync::Arc<Budget>,
    /// The client address: what it did with its large responses is recorded under it.
    client: String,
    /// The keys under which its share is counted (`Caller::keys`): none of them holds more than `share`.
    shares: Vec<String>,
    bytes: u64,
}

impl Budget {
    /// `most`: the budget for everyone. A single client holds no more than a quarter of it, and the last eighth is kept
    /// for small takes.
    pub fn new(most: u64) -> std::sync::Arc<Self> {
        std::sync::Arc::new(Self {
            most,
            share: (most / 4).max(1),
            reserve: most / 8,
            held: AtomicU64::new(0),
            rooms: Mutex::default(),
            born: Instant::now(),
            hashing: std::hash::RandomState::new(),
        })
    }

    /// Takes `bytes` bytes for this client, or nothing if the budget or the client's share no longer has them.
    pub fn take(self: &std::sync::Arc<Self>, client: &str, bytes: u64) -> Option<Held> {
        self.try_take(client, bytes).ok()
    }

    /// The same, saying why the take is refused.
    pub fn try_take(self: &std::sync::Arc<Self>, client: &str, bytes: u64) -> Result<Held, NoRoom> {
        self.try_take_at(client, bytes, Instant::now())
    }

    fn try_take_at(
        self: &std::sync::Arc<Self>,
        client: &str,
        bytes: u64,
        now: Instant,
    ) -> Result<Held, NoRoom> {
        self.try_take_as_at(client, &[client.to_owned()], bytes, now)
    }

    /// Takes `bytes` bytes for the client at this address, its share counted under each of these keys (`Caller::keys`:
    /// its account, otherwise its /64 and its /48 in IPv6). Counted by full address, the share
    /// would let a client that rotates its addresses hold several shares.
    pub fn try_take_as(
        self: &std::sync::Arc<Self>,
        client: &str,
        shares: &[String],
        bytes: u64,
    ) -> Result<Held, NoRoom> {
        self.try_take_as_at(client, shares, bytes, Instant::now())
    }

    fn try_take_as_at(
        self: &std::sync::Arc<Self>,
        client: &str,
        shares: &[String],
        bytes: u64,
        now: Instant,
    ) -> Result<Held, NoRoom> {
        let mut held = Held {
            budget: std::sync::Arc::clone(self),
            client: client.to_owned(),
            shares: shares.to_vec(),
            bytes: 0,
        };
        held.try_grow_at(bytes, now).map(|()| held)
    }

    pub fn held(&self) -> u64 {
        self.held.load(Ordering::Relaxed)
    }

    /// What a single take can reach when the budget is free: beyond that, coming back later changes nothing.
    pub fn most_at_once(&self) -> u64 {
        self.share.min(self.most - self.reserve)
    }

    /// This client left a large response without reading it to the end: it is set aside, for longer at
    /// each repeat, and no longer counts as a client that reads.
    pub fn left_unread(&self, client: &str) {
        self.left_unread_at(client, Instant::now());
    }

    fn left_unread_at(&self, client: &str, now: Instant) {
        let mut rooms = locked(&self.rooms, "memory budget for pending data");
        if rooms.left.len() >= KNOWN_MAX {
            rooms
                .left
                .retain(|_, (_, last, _)| now.saturating_duration_since(*last) < LEFT_FORGOTTEN);
        }
        let times = match rooms.left.get(client) {
            Some((times, last, _)) if now.saturating_duration_since(*last) < LEFT_FORGOTTEN => {
                times + 1
            }
            _ => 1,
        };
        if rooms.left.len() < KNOWN_MAX || rooms.left.contains_key(client) {
            rooms.left.insert(
                client.to_owned(),
                (times, now, now + LEFT_ASIDE * (1 << (times - 1).min(3))),
            );
        }
        rooms.read.remove(client);
        rooms.leavings.push_back(now);
        while rooms.leavings.len() > LEAVINGS_ALARM {
            rooms.leavings.pop_front();
        }
    }

    /// This client read a large response of `size` bytes to the end.
    pub fn read_whole(&self, client: &str, size: u64) {
        self.read_whole_at(client, size, Instant::now());
    }

    fn read_whole_at(&self, client: &str, size: u64, now: Instant) {
        let mut rooms = locked(&self.rooms, "memory budget for pending data");
        if rooms.read.len() >= KNOWN_MAX {
            rooms
                .read
                .retain(|_, (at, _)| now.saturating_duration_since(*at) < READ_KEPT);
        }
        // the largest response read counts, as long as it is not too old
        let largest = match rooms.read.get(client) {
            Some((at, largest)) if now.saturating_duration_since(*at) < READ_KEPT => {
                size.max(*largest)
            }
            _ => size,
        };
        if rooms.read.len() < KNOWN_MAX || rooms.read.contains_key(client) {
            rooms.read.insert(client.to_owned(), (now, largest));
        }
    }

    /// This client's slot in the refusal table, and its fingerprint.
    fn slot_of(&self, client: &str) -> (usize, u64) {
        let print = std::hash::BuildHasher::hash_one(&self.hashing, client);
        ((print % REFUSED_SLOTS as u64) as usize, print)
    }

    /// Records the refusal of a large take from this client.
    fn refused(&self, rooms: &mut Rooms, client: &str, now: Instant) {
        if rooms.refused.is_empty() {
            rooms.refused = vec![(0, 0, 0); REFUSED_SLOTS];
        }
        let (slot, print) = self.slot_of(client);
        let at =
            u64::try_from(now.saturating_duration_since(self.born).as_millis()).unwrap_or(u64::MAX);
        let (held_by, first, last) = rooms.refused[slot];
        rooms.refused[slot] =
            if held_by == print && at.saturating_sub(last) < BACK_KEPT.as_millis() as u64 {
                (print, first, at)
            } else {
                (print, at, at)
            };
    }

    /// True if this refused client has been coming back for at least `BACK_SINCE`.
    fn comes_back(&self, rooms: &Rooms, client: &str, now: Instant) -> bool {
        let (slot, print) = self.slot_of(client);
        let at =
            u64::try_from(now.saturating_duration_since(self.born).as_millis()).unwrap_or(u64::MAX);
        rooms
            .refused
            .get(slot)
            .is_some_and(|(held_by, first, last)| {
                *held_by == print
                    && at.saturating_sub(*last) < BACK_KEPT.as_millis() as u64
                    && at.saturating_sub(*first) >= BACK_SINCE.as_millis() as u64
            })
    }

    /// A send that holds `held` bytes and is not moving asks whether it must give its room back. True if large takes
    /// have been refused for lack of room for more than `RECLAIM_AFTER`, and the free room, with that of the sends
    /// just cut, is not enough for the last one. The send then counts among those giving their room back:
    /// the bridge cuts only what is needed.
    pub fn reclaims(&self, held: u64, now: Instant) -> bool {
        let mut rooms = locked(&self.rooms, "memory budget for pending data");
        // a cut send gives its room back within a few milliseconds: after two seconds, it is in the free room.
        // Only the room given back by a cut send is deducted from this count, not every room given back.
        rooms
            .reclaimed
            .retain(|(at, _)| now.saturating_duration_since(*at).as_secs() < 2);
        let Some((since, seen, needed)) = rooms.starved else {
            return false;
        };
        if now.saturating_duration_since(seen) >= STARVED_KEPT
            || now.saturating_duration_since(since) < RECLAIM_AFTER
        {
            return false;
        }
        let free = (self.most - self.reserve).saturating_sub(self.held.load(Ordering::Relaxed));
        if needed <= free + rooms.reclaimed.iter().map(|(_, bytes)| bytes).sum::<u64>() {
            return false;
        }
        rooms.reclaimed.push((now, held));
        true
    }
}

impl Held {
    /// Takes `more` more bytes. False if the budget or the client's share no longer has them: nothing is taken.
    pub fn grow(&mut self, more: u64) -> bool {
        self.try_grow(more).is_ok()
    }

    /// Takes `more` more bytes, at once, or says why not. Nothing is taken on a refusal.
    pub fn try_grow(&mut self, more: u64) -> Result<(), NoRoom> {
        self.try_grow_at(more, Instant::now())
    }

    fn try_grow_at(&mut self, more: u64, now: Instant) -> Result<(), NoRoom> {
        let budget = std::sync::Arc::clone(&self.budget);
        let total = self.bytes + more;
        if total > SMALL_TAKE && total > budget.most_at_once() {
            return Err(NoRoom::Never);
        }
        let mut rooms = locked(&budget.rooms, "memory budget for pending data");
        if self
            .shares
            .iter()
            .any(|key| rooms.by_client.get(key).copied().unwrap_or(0) + more > budget.share)
        {
            return Err(NoRoom::NotNow);
        }
        let after = budget.held.load(Ordering::Relaxed) + more;
        if total <= SMALL_TAKE {
            // a small take goes into the reserve
            if after > budget.most {
                return Err(NoRoom::NotNow);
            }
            self.granted(&mut rooms, more);
            return Ok(());
        }
        let room = budget.most - budget.reserve;
        if after > room {
            // large takes lack room: since when, and how much this one needs
            // (the need recorded is the whole take, not the refused chunk: 64 KiB for a response without a declared
            // length or a body being read, and reclaiming would free only that chunk)
            rooms.starved = match rooms.starved {
                Some((since, seen, _)) if now.saturating_duration_since(seen) < STARVED_KEPT => {
                    Some((since, now, total))
                }
                _ => Some((now, now, total)),
            };
            budget.refused(&mut rooms, &self.client, now);
            return Err(NoRoom::NotNow);
        }
        // how high this client may push the budget, given what it did with its large responses
        let aside = rooms
            .left
            .get(&self.client)
            .is_some_and(|(_, _, until)| now < *until);
        let alarm = rooms.leavings.len() >= LEAVINGS_ALARM
            && rooms
                .leavings
                .front()
                .is_some_and(|first| now.saturating_duration_since(*first) < LEAVINGS_TIME);
        let read = rooms.read.get(&self.client).is_some_and(|(at, largest)| {
            now.saturating_duration_since(*at) < READ_KEPT
                && total <= largest.saturating_mul(READ_VOUCHES)
        });
        let known = read || budget.comes_back(&rooms, &self.client, now);
        let up_to = if aside {
            room / 4
        } else if alarm && !known {
            room / 4 * 3
        } else {
            room
        };
        if after > up_to {
            budget.refused(&mut rooms, &self.client, now);
            return Err(NoRoom::NotNow);
        }
        // A take as large as the one that lacked room goes through: nobody counts as lacking room any more,
        // until the next refusal. Without this, the bridge would keep reclaiming sends for a take already served.
        // A smaller take says nothing about the room the larger one lacks: the count goes on. Otherwise, ordinary
        // traffic of 2 MiB responses would defuse the reclaiming, and a 13 MiB request would stay refused
        // for ever behind sends that do not move.
        if rooms.starved.is_some_and(|(_, _, needed)| total >= needed) {
            rooms.starved = None;
        }
        self.granted(&mut rooms, more);
        Ok(())
    }

    fn granted(&mut self, rooms: &mut Rooms, more: u64) {
        if more > 0 {
            for key in &self.shares {
                *rooms.by_client.entry(key.clone()).or_insert(0) += more;
            }
        }
        self.budget.held.fetch_add(more, Ordering::Relaxed);
        self.bytes += more;
    }

    pub fn bytes(&self) -> u64 {
        self.bytes
    }

    /// What a single take can reach on this budget.
    pub fn most_at_once(&self) -> u64 {
        self.budget.most_at_once()
    }
}

impl Drop for Held {
    fn drop(&mut self) {
        self.budget.held.fetch_sub(self.bytes, Ordering::Relaxed);
        let mut rooms = locked(&self.budget.rooms, "memory budget for pending data");
        for key in &self.shares {
            if let Some(of_client) = rooms.by_client.get_mut(key) {
                *of_client = of_client.saturating_sub(self.bytes);
                if *of_client == 0 {
                    rooms.by_client.remove(key);
                }
            }
        }
    }
}

/// A per-client count of what each client holds at once (open requests, large bodies in progress).
#[derive(Default)]
pub struct PerClient {
    held: Mutex<std::collections::HashMap<String, u64>>,
}

/// A slot held by a client, given back when this value is dropped.
pub struct Place {
    all: std::sync::Arc<PerClient>,
    key: String,
}

impl PerClient {
    /// Takes a slot for this client, if it holds fewer than `most`. `most` at 0: no limit.
    pub fn enter(self: &std::sync::Arc<Self>, key: &str, most: u64) -> Option<Place> {
        let mut held = locked(&self.held, "slots held per client");
        let count = held.entry(key.to_owned()).or_insert(0);
        if most > 0 && *count >= most {
            return None;
        }
        *count += 1;
        Some(Place {
            all: std::sync::Arc::clone(self),
            key: key.to_owned(),
        })
    }

    /// Takes a slot under each of these keys (see `Caller::keys`), or none if one of them already holds `most`.
    pub fn enter_all(
        self: &std::sync::Arc<Self>,
        keys: &[String],
        most: u64,
    ) -> Option<Vec<Place>> {
        keys.iter().map(|key| self.enter(key, most)).collect()
    }
}

impl Drop for Place {
    fn drop(&mut self) {
        let mut held = locked(&self.all.held, "slots held per client");
        if let Some(count) = held.get_mut(&self.key) {
            *count = count.saturating_sub(1);
            if *count == 0 {
                held.remove(&self.key);
            }
        }
    }
}

/// True if the client accepts a response in gzip.
fn accepts_gzip(accept_encoding: Option<&str>) -> bool {
    accept_encoding.is_some_and(|value| {
        value.split(',').any(|part| {
            let mut pieces = part.trim().split(';');
            let named = pieces
                .next()
                .is_some_and(|name| name.trim().eq_ignore_ascii_case("gzip"));
            // "q=0", "q=0.0", "q = 0.000": refused
            let refused = pieces.any(|p| {
                p.split_once('=').is_some_and(|(key, value)| {
                    key.trim().eq_ignore_ascii_case("q")
                        && value.trim().parse::<f32>().is_ok_and(|q| q == 0.0)
                })
            });
            named && !refused
        })
    })
}

/// The response in gzip, if the client accepts it and it is worth it. `None`: send it as it is.
pub fn compressed(body: &[u8], accept_encoding: Option<&str>) -> Option<Vec<u8>> {
    let accepted = accepts_gzip(accept_encoding);
    if !accepted || body.len() < 1024 {
        return None;
    }
    let mut encoder = flate2::write::GzEncoder::new(Vec::new(), flate2::Compression::fast());
    encoder.write_all(body).ok()?;
    let packed = encoder.finish().ok()?;
    (packed.len() < body.len()).then_some(packed)
}

/// A buffer that takes its room from the budget as it grows, and refuses to go further without room.
struct Counted<'a> {
    bytes: Vec<u8>,
    room: &'a mut Held,
    most: usize,
}

impl Write for Counted<'_> {
    fn write(&mut self, part: &[u8]) -> std::io::Result<usize> {
        if self.bytes.len() + part.len() >= self.most || !self.room.grow(part.len() as u64) {
            return Err(std::io::ErrorKind::OutOfMemory.into());
        }
        self.bytes.extend_from_slice(part);
        Ok(part.len())
    }

    fn flush(&mut self) -> std::io::Result<()> {
        Ok(())
    }
}

/// The response in gzip, like `compressed`, for a body that holds room on the budget: the compressed copy
/// takes its own from `room` as it is written. Without room, or if it is not smaller, nothing: the
/// response goes out as it is. Without this, eight compressions at once would each hold the original and its copy outside
/// any count.
pub fn compressed_within(
    body: &[u8],
    accept_encoding: Option<&str>,
    room: &mut Held,
) -> Option<Vec<u8>> {
    if !accepts_gzip(accept_encoding) || body.len() < 1024 {
        return None;
    }
    let mut encoder = flate2::write::GzEncoder::new(
        Counted {
            bytes: Vec::new(),
            room,
            most: body.len(),
        },
        flate2::Compression::fast(),
    );
    encoder.write_all(body).ok()?;
    Some(encoder.finish().ok()?.bytes)
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Poisons a lock: a thread panics while holding it, like a request whose panic is caught.
    fn poisoned<T: Send>(mutex: &Mutex<T>) {
        std::thread::scope(|scope| {
            let _ = scope
                .spawn(|| {
                    let _held = mutex.lock();
                    panic!("test panic, lock held");
                })
                .join();
        });
        assert!(mutex.is_poisoned());
    }

    /// The second run of an update GreyCat computes counts as one more request against the per-client throttle, taken
    /// even from an empty bucket: a client limited to one request per minute can still get such an update through, and pays
    /// the unit back by waiting. The debt never exceeds the size of the bucket.
    #[test]
    fn the_second_run_of_an_update_takes_one_more_unit_even_from_an_empty_bucket() {
        // one request per minute: the request takes the only unit, its second run goes into debt
        let throttle = Throttle::new(1, 0);
        let start = Instant::now();
        assert_eq!(throttle.enter("a", start), Verdict::Go);
        throttle.again("a", start, None);
        throttle.leave("a");
        // the debt is paid back by waiting: two minutes before the next request, not one
        assert_eq!(
            throttle.enter("a", start + Duration::from_secs(60)),
            Verdict::Wait(60)
        );
        assert_eq!(
            throttle.enter("a", start + Duration::from_secs(120)),
            Verdict::Go
        );
        // the debt is bounded by the size of the bucket
        let throttle = Throttle::new(2, 0);
        assert_eq!(throttle.enter("b", start), Verdict::Go);
        for _ in 0..10 {
            throttle.again("b", start, None);
        }
        assert_eq!(throttle.enter("b", start), Verdict::Wait(90));
        // its own rate, lower, applies too; a client unknown to the throttle, or a throttle off, is not hindered
        let throttle = Throttle::new(60, 0);
        assert_eq!(throttle.enter_at("c", start, Some(1)), Verdict::Go);
        throttle.again("c", start, Some(1));
        assert_eq!(
            throttle.enter_at("c", start + Duration::from_secs(60), Some(1)),
            Verdict::Wait(60)
        );
        throttle.again("unknown", start, None);
        Throttle::new(0, 0).again("a", start, None);
    }

    /// Beyond `KNOWN_MAX` clients, a bucket in debt is kept while its debt may be unpaid, and
    /// forgotten two minutes after its last reading, when it is full again: the table does not grow for ever, and a
    /// client in debt cannot cancel its debt by making the table overflow.
    #[test]
    fn a_bucket_in_debt_is_forgotten_once_its_debt_is_paid() {
        let throttle = Throttle::new(1, 0);
        let start = Instant::now();
        for n in 0..KNOWN_MAX {
            let key = format!("c{n}");
            assert_eq!(throttle.enter(&key, start), Verdict::Go);
            throttle.again(&key, start, None);
            throttle.leave(&key);
        }
        // a minute and a half later, still in debt: kept, and still waiting
        assert_eq!(
            throttle.enter("late", start + Duration::from_secs(90)),
            Verdict::Go
        );
        assert_eq!(locked(&throttle.buckets, "test").len(), KNOWN_MAX + 1);
        assert_eq!(
            throttle.enter("c0", start + Duration::from_secs(90)),
            Verdict::Wait(30)
        );
        // two minutes after their last reading, the others are full again: forgotten
        assert_eq!(
            throttle.enter("new", start + Duration::from_secs(121)),
            Verdict::Go
        );
        assert!(locked(&throttle.buckets, "test").len() <= 4);
    }

    /// Fail fast: a poisoned lock does not switch off the per-client throttle (`Verdict::Go` for all).
    /// The lock is recovered, and the throttle still holds clients back.
    #[test]
    fn a_poisoned_throttle_still_throttles() {
        let throttle = Throttle::new(1, 0);
        let now = Instant::now();
        assert_eq!(throttle.enter_at("c", now, None), Verdict::Go);
        poisoned(&throttle.buckets);
        assert!(matches!(
            throttle.enter_at("c", now, None),
            Verdict::Wait(_)
        ));
        assert!(throttle.spent("c", now, None).is_some());
        assert!(
            !throttle.buckets.is_poisoned(),
            "the poison is cleared, the recovery is reported only once"
        );
        // the per-client slots and the memory budget likewise: no endless refusal, no slot never given back
        let places = std::sync::Arc::new(PerClient::default());
        let first = places.enter("c", 1).unwrap();
        poisoned(&places.held);
        assert!(places.enter("c", 1).is_none());
        drop(first);
        assert!(places.enter("c", 1).is_some());
        let budget = Budget::new(1 << 30);
        poisoned(&budget.rooms);
        assert!(budget.take("c", 1 << 20).is_some());
    }

    /// Fail fast: a line the log output refuses counts as lost, so that shutdown does not report the log as
    /// complete.
    #[test]
    fn a_log_line_the_output_refuses_is_counted_as_lost() {
        // (a separate counter: the log one is read by other tests at the same time)
        let lost = AtomicU64::new(0);
        put_counted(-1, b"refused line\n", &lost);
        assert_eq!(lost.load(Ordering::Relaxed), 1);
    }

    /// A pipe in non-blocking mode, both its ends: (read, write).
    fn nonblocking_pipe() -> (std::fs::File, std::os::fd::OwnedFd) {
        use std::os::fd::FromRawFd;
        let mut ends = [0i32; 2];
        // SAFETY: `pipe` writes two fresh descriptors into `ends`, which the `OwnedFd` values take over.
        assert_eq!(unsafe { libc::pipe(ends.as_mut_ptr()) }, 0);
        let (read, write) = unsafe {
            (
                std::fs::File::from_raw_fd(ends[0]),
                std::os::fd::OwnedFd::from_raw_fd(ends[1]),
            )
        };
        // SAFETY: `fcntl` on an open descriptor this test holds.
        unsafe {
            assert_eq!(
                libc::fcntl(
                    ends[1],
                    libc::F_SETFL,
                    libc::fcntl(ends[1], libc::F_GETFL) | libc::O_NONBLOCK
                ),
                0
            )
        };
        (read, write)
    }

    /// A non-blocking log output that stays full does not make the log thread spin every 5 ms. It waits for the
    /// output to drain, at most until its deadline: beyond that, the line is lost (and counted by
    /// `put_counted`). An output that drains receives the whole line.
    #[test]
    fn a_full_nonblocking_log_output_is_waited_for_until_a_deadline() {
        use std::io::Read;
        use std::os::fd::AsRawFd;
        let (mut read, write) = nonblocking_pipe();
        let descriptor = write.as_raw_fd();
        // the pipe is full: nothing more goes in
        while written_within(descriptor, &[b'x'; 4096], std::time::Duration::ZERO) > 0 {}
        let asked = Instant::now();
        assert!(!put_within(
            descriptor,
            b"lost line\n",
            std::time::Duration::from_millis(300)
        ));
        let waited = asked.elapsed();
        assert!(
            waited >= std::time::Duration::from_millis(300)
                && waited < std::time::Duration::from_secs(5),
            "{waited:?}"
        );
        // a reader drains the pipe while a line larger than the pipe is written: it goes out whole
        let reader = std::thread::spawn(move || {
            let mut all = Vec::new();
            read.read_to_end(&mut all).unwrap();
            all
        });
        let line = [vec![b'y'; 1 << 20], b"\n".to_vec()].concat();
        assert!(put_within(
            descriptor,
            &line,
            std::time::Duration::from_secs(20)
        ));
        drop(write);
        let all = reader.join().unwrap();
        assert!(all.ends_with(&line) && !String::from_utf8_lossy(&all).contains("lost line"));
    }

    /// A line cut in the middle does not run into the next one: the next one starts with a line break.
    #[test]
    fn the_line_after_a_torn_one_starts_on_its_own_line() {
        use std::io::Read;
        use std::os::fd::AsRawFd;
        let (mut read, write) = nonblocking_pipe();
        let descriptor = write.as_raw_fd();
        locked(&LOG_TORN, "test").push(descriptor);
        assert!(put_within(
            descriptor,
            b"next\n",
            std::time::Duration::from_secs(5)
        ));
        assert!(put_within(
            descriptor,
            b"again\n",
            std::time::Duration::from_secs(5)
        ));
        drop(write);
        let mut all = String::new();
        read.read_to_string(&mut all).unwrap();
        assert_eq!(all, "\nnext\nagain\n");
    }

    #[test]
    fn the_caller_is_its_account_then_its_address() {
        let known = Caller {
            account: Some("alice".into()),
            address: "203.0.113.7".into(),
        };
        assert_eq!(known.key(), "alice");
        let anonymous = Caller {
            account: None,
            address: "203.0.113.7".into(),
        };
        assert_eq!(anonymous.key(), "203.0.113.7");
        // in IPv6, a client without an account is its /64
        let one = Caller {
            account: None,
            address: "2001:db8:aa:bb::1".into(),
        };
        let other = Caller {
            account: None,
            address: "2001:db8:aa:bb:ffff::9".into(),
        };
        assert_eq!(one.key(), "2001:db8:aa:bb::/64");
        assert_eq!(one.key(), other.key());
        assert_ne!(
            one.key(),
            Caller {
                account: None,
                address: "2001:db8:aa:bc::1".into()
            }
            .key()
        );
    }

    /// An account using two addresses, or two /64s of the same /48 without an account, have only one share of the
    /// large-body slots and of the memory.
    #[test]
    fn a_client_has_one_share_whatever_address_it_uses() {
        let keys = |account: Option<&str>, address: &str| {
            Caller {
                account: account.map(str::to_owned),
                address: address.into(),
            }
            .keys()
        };
        assert_eq!(keys(Some("a1"), "10.0.0.1"), keys(Some("a1"), "10.0.0.2"));
        assert_eq!(keys(Some("a1"), "2001:db8:1:2::1"), vec!["a1".to_owned()]);
        assert_eq!(keys(None, "10.0.0.1"), vec!["10.0.0.1".to_owned()]);
        assert_eq!(
            keys(None, "2001:db8:1:2::1"),
            vec!["2001:db8:1:2::/64".to_owned(), "2001:db8:1::/48".to_owned()]
        );
        // the slots: half of eight for one client, wherever it comes from
        let places = std::sync::Arc::new(PerClient::default());
        let held: Vec<_> = ["10.0.0.1", "10.0.0.2", "10.0.0.1", "10.0.0.2"]
            .iter()
            .map(|address| places.enter_all(&keys(Some("a1"), address), 4).unwrap())
            .collect();
        assert!(places.enter_all(&keys(Some("a1"), "10.0.0.3"), 4).is_none());
        assert!(places.enter_all(&keys(Some("a2"), "10.0.0.1"), 4).is_some());
        // without an account in IPv6: another /64 of the same /48 has no share of its own, and a refusal keeps no slot
        let anonymous: Vec<_> = (1..=4)
            .map(|n| {
                places
                    .enter_all(&keys(None, &format!("2001:db8:1:{n}::1")), 4)
                    .unwrap()
            })
            .collect();
        assert!(
            places
                .enter_all(&keys(None, "2001:db8:1:9::1"), 4)
                .is_none()
        );
        assert!(
            places
                .enter_all(&keys(None, "2001:db8:2:1::1"), 4)
                .is_some()
        );
        drop(anonymous);
        assert!(
            places
                .enter_all(&keys(None, "2001:db8:1:9::1"), 4)
                .is_some()
        );
        drop(held);
        // the memory: one share per client, under each of its keys
        let budget = Budget::new(4 << 20);
        let share = 1 << 20;
        let first = budget
            .try_take_as("10.0.0.1", &keys(Some("a1"), "10.0.0.1"), share)
            .unwrap();
        assert_eq!(
            budget
                .try_take_as("10.0.0.2", &keys(Some("a1"), "10.0.0.2"), 1)
                .err(),
            Some(NoRoom::NotNow)
        );
        assert!(
            budget
                .try_take_as("10.0.0.2", &keys(Some("a2"), "10.0.0.2"), 1)
                .is_ok()
        );
        let wide = budget
            .try_take_as("2001:db8:1:1::1", &keys(None, "2001:db8:1:1::1"), share)
            .unwrap();
        assert_eq!(
            budget
                .try_take_as("2001:db8:1:2::1", &keys(None, "2001:db8:1:2::1"), 1)
                .err(),
            Some(NoRoom::NotNow)
        );
        drop((first, wide));
        assert!(
            budget
                .try_take_as("2001:db8:1:2::1", &keys(None, "2001:db8:1:2::1"), share)
                .is_ok()
        );
    }

    /// A header without a colon is not logged whole: it could carry a password.
    #[test]
    fn the_name_of_a_basic_account_is_what_comes_before_the_colon() {
        // "alice:secret", "password" and ":secret" in base64
        assert_eq!(
            basic_name(Some("Basic YWxpY2U6c2VjcmV0")).as_deref(),
            Some("alice")
        );
        assert_eq!(basic_name(Some("Basic cGFzc3dvcmQ=")), None);
        assert_eq!(basic_name(Some("Basic OnNlY3JldA==")), None);
        assert_eq!(basic_name(Some("Basic not-base64")), None);
        assert_eq!(basic_name(Some("Bearer x")), None);
        assert_eq!(basic_name(None), None);
        // a name with a line break is not a name: it would write a fake log line
        let odd = base64::engine::general_purpose::STANDARD.encode("a\nb:x");
        assert_eq!(basic_name(Some(&format!("Basic {odd}"))), None);
    }

    /// The first address of the header, which the client writes itself, is not believed.
    #[test]
    fn the_address_of_the_client_is_the_one_a_trusted_proxy_added() {
        let peer = Some("10.0.0.9");
        // no trusted proxy: the header is ignored
        assert_eq!(client_address(Some("203.0.113.7"), peer, 0), "10.0.0.9");
        // one proxy: the last address, the one it added
        assert_eq!(
            client_address(Some("1.2.3.4, 203.0.113.7"), peer, 1),
            "203.0.113.7"
        );
        assert_eq!(client_address(Some("203.0.113.7"), peer, 1), "203.0.113.7");
        // two proxies: the second to last
        assert_eq!(
            client_address(Some("1.2.3.4, 203.0.113.7, 10.1.1.1"), peer, 2),
            "203.0.113.7"
        );
        // fewer addresses than proxies, or no header: the connection address
        assert_eq!(client_address(Some("203.0.113.7"), peer, 2), "10.0.0.9");
        assert_eq!(client_address(None, peer, 1), "10.0.0.9");
        assert_eq!(client_address(Some(" , "), peer, 1), "10.0.0.9");
        assert_eq!(client_address(None, None, 1), "unknown");
        assert_eq!(
            client_address(Some("1.2.3.4, 203.0\n.113.7"), peer, 1),
            "unknown"
        );
    }

    #[test]
    fn a_client_is_slowed_down_past_its_rate_and_gets_it_back_with_time() {
        let throttle = Throttle::new(2, 0);
        let start = Instant::now();
        assert_eq!(throttle.enter("a", start), Verdict::Go);
        assert_eq!(throttle.enter("a", start), Verdict::Go);
        // the reserve is empty: wait half a minute for a token
        assert_eq!(throttle.enter("a", start), Verdict::Wait(30));
        // another client is not affected
        assert_eq!(throttle.enter("b", start), Verdict::Go);
        assert_eq!(
            throttle.enter("a", start + Duration::from_secs(31)),
            Verdict::Go
        );
        // one second later, almost a whole token is still missing
        assert_eq!(
            throttle.enter("a", start + Duration::from_secs(32)),
            Verdict::Wait(28)
        );
        // the reserve never exceeds one minute's rate
        assert_eq!(
            throttle.enter("a", start + Duration::from_secs(3600)),
            Verdict::Go
        );
        assert_eq!(
            throttle.enter("a", start + Duration::from_secs(3600)),
            Verdict::Go
        );
        assert_eq!(
            throttle.enter("a", start + Duration::from_secs(3600)),
            Verdict::Wait(30)
        );
    }

    #[test]
    fn a_client_cannot_hold_more_requests_at_once_than_allowed() {
        let throttle = Throttle::new(0, 2);
        let now = Instant::now();
        assert_eq!(throttle.enter("a", now), Verdict::Go);
        assert_eq!(throttle.enter("a", now), Verdict::Go);
        assert_eq!(throttle.enter("a", now), Verdict::Busy);
        assert_eq!(throttle.enter("b", now), Verdict::Go);
        throttle.leave("a");
        assert_eq!(throttle.enter("a", now), Verdict::Go);
        // off: everything goes through, nothing is held
        let off = Throttle::new(0, 0);
        assert!(off.off());
        assert_eq!(off.enter("a", now), Verdict::Go);
        off.leave("a");
    }

    /// A request with a slow body does not set the bucket time in the past: the next one regains nothing more.
    #[test]
    fn a_request_that_started_earlier_does_not_refill_the_bucket() {
        let throttle = Throttle::new(2, 0);
        let start = Instant::now();
        let later = start + Duration::from_secs(60);
        assert_eq!(throttle.enter("a", later), Verdict::Go);
        assert_eq!(throttle.enter("a", later), Verdict::Go);
        // a request that started one minute earlier arrives now: it does not turn back time
        assert!(matches!(throttle.enter("a", start), Verdict::Wait(_)));
        assert!(matches!(throttle.enter("a", later), Verdict::Wait(_)));
    }

    #[test]
    fn a_token_can_carry_a_lower_rate_than_the_bridge() {
        let now = Instant::now();
        // the bridge allows 100 requests per minute, this token 2
        let throttle = Throttle::new(100, 0);
        assert_eq!(throttle.enter_at("token", now, Some(2)), Verdict::Go);
        assert_eq!(throttle.enter_at("token", now, Some(2)), Verdict::Go);
        assert_eq!(throttle.enter_at("token", now, Some(2)), Verdict::Wait(30));
        // another client keeps the bridge rate
        for _ in 0..50 {
            assert_eq!(throttle.enter("other", now), Verdict::Go);
        }
        // a rate higher than the bridge rate does not raise it
        let strict = Throttle::new(1, 0);
        assert_eq!(strict.enter_at("token", now, Some(1000)), Verdict::Go);
        assert_eq!(strict.enter_at("token", now, Some(1000)), Verdict::Wait(60));
        // a bridge with its per-client throttle off still applies the token rate
        let open = Throttle::new(0, 0);
        assert_eq!(open.enter_at("token", now, Some(1)), Verdict::Go);
        assert_eq!(open.enter_at("token", now, Some(1)), Verdict::Wait(60));
        open.leave("token");
        assert_eq!(open.enter("no token", now), Verdict::Go);
    }

    /// A pure computation request is stopped at its deadline.
    #[test]
    fn the_watchdog_cancels_what_is_past_its_deadline_and_forgets_what_is_over() {
        let watchdog = Watchdog {
            watched: Mutex::new(Vec::new()),
        };
        let start = Instant::now();
        let (soon, late, over) = (
            spareval::CancellationToken::new(),
            spareval::CancellationToken::new(),
            spareval::CancellationToken::new(),
        );
        let _first = watchdog.watch(start + Duration::from_secs(1), soon.clone());
        let _second = watchdog.watch(start + Duration::from_secs(60), late.clone());
        let third = watchdog.watch(start + Duration::from_secs(1), over.clone());
        // the third request ends before its deadline: it is not interrupted
        drop(third);
        watchdog.sweep(start);
        assert_eq!(watchdog.count(), 2);
        assert!(!soon.is_cancelled());
        watchdog.sweep(start + Duration::from_secs(2));
        assert!(soon.is_cancelled() && !late.is_cancelled() && !over.is_cancelled());
        assert_eq!(watchdog.count(), 1);
    }

    #[test]
    fn an_empty_bucket_is_seen_without_taking_from_it() {
        let throttle = Throttle::new(2, 0);
        let start = Instant::now();
        // an unknown client has spent nothing
        assert_eq!(throttle.spent("a", start, None), None);
        assert_eq!(throttle.enter("a", start), Verdict::Go);
        assert_eq!(throttle.spent("a", start, None), None);
        assert_eq!(throttle.enter("a", start), Verdict::Go);
        // empty bucket: 30 seconds for one request, and looking costs nothing
        assert_eq!(throttle.spent("a", start, None), Some(30));
        assert_eq!(throttle.spent("a", start, None), Some(30));
        assert_eq!(
            throttle.spent("a", start + Duration::from_secs(31), None),
            None
        );
        // with no rate set, a client's own rate applies; with neither, nothing is ever spent
        let off = Throttle::new(0, 0);
        assert_eq!(off.enter_at("b", start, Some(1)), Verdict::Go);
        assert_eq!(off.spent("b", start, Some(1)), Some(60));
        assert_eq!(off.spent("b", start, None), None);
    }

    #[test]
    fn metrics_are_rendered_for_prometheus() {
        let start = Instant::now();
        let metrics = Metrics::new(start);
        metrics.record("oxigraph", 200, 40, 3, 120, 900);
        metrics.record("oxigraph", 200, 700, 10, 5000, 100);
        metrics.record("greycat", 504, 150_000, 1, 0, 60);
        metrics.throttled.fetch_add(2, Ordering::Relaxed);
        let text = metrics.render(start + Duration::from_secs(90));
        assert!(text.contains("# TYPE bridge_requests_total counter\nbridge_requests_total{architecture=\"greycat\",status=\"504\"} 1\nbridge_requests_total{architecture=\"oxigraph\",status=\"200\"} 2\n"));
        assert!(text.contains("bridge_request_duration_seconds_bucket{le=\"0.05\"} 1\n"));
        assert!(text.contains("bridge_request_duration_seconds_bucket{le=\"1\"} 2\n"));
        assert!(text.contains("bridge_request_duration_seconds_bucket{le=\"300\"} 3\n"));
        assert!(text.contains("bridge_request_duration_seconds_bucket{le=\"+Inf\"} 3\nbridge_request_duration_seconds_sum 150.74\nbridge_request_duration_seconds_count 3\n"));
        assert!(text.contains("bridge_greycat_calls_total 14\n"));
        assert!(text.contains("bridge_triples_read_total 5120\n"));
        assert!(text.contains("bridge_rate_limited_total 2\n"));
        assert!(text.contains("# TYPE bridge_uptime_seconds gauge\nbridge_uptime_seconds 90\n"));
        // each value line follows the header of its metric
        for line in text.lines().filter(|l| !l.starts_with('#')) {
            assert!(line.starts_with("bridge_"), "{line}");
        }
    }

    #[test]
    fn the_operation_of_a_request_is_named_without_its_data() {
        assert_eq!(
            operation("GET", "/sparql?query=ASK%20%7B%7D", None, b""),
            ("query", String::new())
        );
        assert_eq!(
            operation("GET", "/sparql", None, b""),
            ("description", String::new())
        );
        assert_eq!(
            operation(
                "POST",
                "/sparql",
                Some("application/sparql-query"),
                b"ASK {}"
            ),
            ("query", String::new())
        );
        let update = b"PREFIX e: <http://example.org/> DELETE { ?s e:secret ?o } INSERT { ?s e:p \"private data\" } WHERE { ?s ?p ?o } ; DROP GRAPH <http://example.org/g>";
        assert_eq!(
            operation(
                "POST",
                "/sparql",
                Some("application/sparql-update; charset=utf-8"),
                update
            ),
            ("update", "DELETE INSERT DROP".to_owned())
        );
        assert_eq!(
            operation(
                "POST",
                "/sparql",
                Some("application/x-www-form-urlencoded"),
                b"update=LOAD%20%3Chttp%3A%2F%2Fexample.org%2Fd%3E"
            ),
            ("update", "LOAD".to_owned())
        );
        assert_eq!(
            operation(
                "PUT",
                "/store?graph=http%3A%2F%2Fexample.org%2Fg",
                Some("text/turtle"),
                b""
            ),
            ("graph_write", "PUT http://example.org/g".to_owned())
        );
        assert_eq!(
            operation("GET", "/store?default", None, b""),
            ("graph_read", "GET default graph".to_owned())
        );
        assert_eq!(
            operation("DELETE", "/store/cities", None, b""),
            ("graph_write", "DELETE /store/cities".to_owned())
        );
        assert_eq!(
            operation("POST", "/store", Some("application/trig"), b""),
            ("graph_write", "POST whole dataset".to_owned())
        );
        assert_eq!(operation("GET", "/elsewhere", None, b"").0, "other");
    }

    /// `DROP SILENT GRAPH <urn:x:load>` is logged with the detail `DROP`, not `DROP LOAD`. A keyword
    /// counts only as a whole word outside IRIs, literals and comments.
    #[test]
    fn only_the_operations_of_an_update_are_named_not_words_in_its_iris_or_literals() {
        for (update, named) in [
            ("DROP SILENT GRAPH <urn:x:load>", "DROP"),
            (
                "drop graph <http://example.org/drop> ; load <http://example.org/insert> into graph <urn:copy>",
                "DROP LOAD",
            ),
            (
                r#"INSERT DATA { <http://example.org/s> <http://example.org/p> "load this, then DROP that" }"#,
                "INSERT",
            ),
            (
                "INSERT DATA { <http://example.org/s> <http://example.org/p> 'clear' , '''multi\nline DELETE''' , \"\"\"move \"quoted\" add\"\"\" }",
                "INSERT",
            ),
            (
                r#"INSERT DATA { <http://example.org/s> <http://example.org/p> "a \"load\" inside" }"#,
                "INSERT",
            ),
            (
                "PREFIX ex: <http://example.org/> INSERT { ?load ex:drop ex:a.copy } WHERE { ?load ex:p \"x\"@add }",
                "INSERT",
            ),
            (
                "# LOAD in a comment\nCLEAR GRAPH <http://example.org/g> # DROP\n",
                "CLEAR",
            ),
            (
                "DELETE { ?s ?p ?o } WHERE { ?s ?p ?o FILTER(?o < 3 && ?o > 1) } ; DROP GRAPH <http://example.org/g>",
                "DELETE DROP",
            ),
            (
                "CREATE GRAPH <http://example.org/a>; COPY <http://example.org/a> TO <http://example.org/b>; MOVE <http://example.org/b> TO <http://example.org/c>; ADD <http://example.org/c> TO <http://example.org/d>.",
                "CREATE COPY MOVE ADD",
            ),
            (
                "LOAD<http://example.org/a>INTO GRAPH<http://example.org/b>",
                "LOAD",
            ),
            (
                "INSERT DATA { <http://example.org/s> <http://example.org/p> \"unterminated",
                "INSERT",
            ),
            // characters of several bytes, in IRIs, literals, escapes and names
            (
                "INSERT DATA { <http://example.org/é> ex:dropé \"café \\é LOAD\" , '''naïve ''' } ; DROP GRAPH <http://example.org/ü> # ü CLEAR",
                "INSERT DROP",
            ),
            ("INSERT DATA { ex:s ex:p \"ends with an escape \\", "INSERT"),
        ] {
            assert_eq!(operations(update).join(" "), named, "{update}");
        }
    }

    #[test]
    fn the_instant_is_written_in_iso_8601() {
        assert_eq!(iso(0), "1970-01-01T00:00:00Z");
        assert_eq!(iso(951_782_400), "2000-02-29T00:00:00Z");
        assert_eq!(iso(1_794_650_645), "2026-11-14T10:04:05Z");
        assert_eq!(iso(4_102_444_799), "2099-12-31T23:59:59Z");
    }

    #[test]
    fn a_request_leaves_one_line_in_json_or_in_text() {
        let who = Caller {
            account: Some("alice".into()),
            address: "203.0.113.7".into(),
        };
        let record = Record {
            id: "r1n2",
            method: "POST",
            path: "/sparql",
            architecture: "oxigraph",
            kind: "update",
            detail: "INSERT",
            status: 200,
            milliseconds: 12,
            calls: 3,
            rows: 40,
            bytes: 21,
            caller: &who,
        };
        let json: serde_json::Value = serde_json::from_str(&line(&record, 0, true)).unwrap();
        assert_eq!(json["timestamp"], "1970-01-01T00:00:00Z");
        assert_eq!(
            (
                json["id"].as_str(),
                json["account"].as_str(),
                json["client"].as_str()
            ),
            (Some("r1n2"), Some("alice"), Some("203.0.113.7"))
        );
        assert_eq!(
            (
                json["kind"].as_str(),
                json["detail"].as_str(),
                json["status"].as_u64()
            ),
            (Some("update"), Some("INSERT"), Some(200))
        );
        assert_eq!(
            (
                json["duration_milliseconds"].as_u64(),
                json["greycat_calls"].as_u64(),
                json["triples_read"].as_u64()
            ),
            (Some(12), Some(3), Some(40))
        );
        let text = line(&record, 0, false);
        assert_eq!(
            text,
            "request r1n2: POST \"/sparql\", architecture oxigraph, update (\"INSERT\"), status 200, 3 calls to GreyCat, 40 triples read, 21 bytes returned, 12 ms, alice"
        );
        // a detail written by the client does not pass for bridge fields: it stays in quotes
        let sly = Record {
            detail: "GET urn:x request r1: GET \"/sparql\", status 200",
            ..record_copy(&record)
        };
        assert!(
            line(&sly, 0, false)
                .contains(r#"("GET urn:x request r1: GET \"/sparql\", status 200")"#),
            "{}",
            line(&sly, 0, false)
        );
        // a line break in the target graph or the account name does not write a fake line
        let forged = Caller {
            account: Some("a\nrequest r0n0: fake".into()),
            address: "x".into(),
        };
        let odd = Record {
            detail: "PUT http://example.org/g\nrequest fake line",
            caller: &forged,
            ..Record {
                caller: &who,
                ..record_copy(&record)
            }
        };
        assert_eq!(line(&odd, 0, false).lines().count(), 1);
        assert_eq!(line(&odd, 0, true).lines().count(), 1);
        // without an account, the log keeps the address
        let anonymous = Caller {
            account: None,
            address: "203.0.113.7".into(),
        };
        let json: serde_json::Value = serde_json::from_str(&line(
            &Record {
                caller: &anonymous,
                ..record
            },
            0,
            true,
        ))
        .unwrap();
        assert!(json["account"].is_null());
    }

    fn record_copy<'a>(record: &Record<'a>) -> Record<'a> {
        Record {
            id: record.id,
            method: record.method,
            path: record.path,
            architecture: record.architecture,
            kind: record.kind,
            detail: record.detail,
            status: record.status,
            milliseconds: record.milliseconds,
            calls: record.calls,
            rows: record.rows,
            bytes: record.bytes,
            caller: record.caller,
        }
    }

    #[test]
    fn an_answer_is_compressed_when_the_client_takes_gzip_and_it_is_worth_it() {
        let big = "http://example.org/resource/Nantes\r\n"
            .repeat(200)
            .into_bytes();
        let packed = compressed(&big, Some("deflate, gzip;q=0.8")).unwrap();
        assert!(packed.len() < big.len() / 5);
        let mut unpacked = Vec::new();
        std::io::Read::read_to_end(
            &mut flate2::read::GzDecoder::new(packed.as_slice()),
            &mut unpacked,
        )
        .unwrap();
        assert_eq!(unpacked, big);
        // not asked for, refused, or too small to be worth it
        assert_eq!(compressed(&big, None), None);
        assert_eq!(compressed(&big, Some("br")), None);
        assert_eq!(compressed(&big, Some("gzip;q=0")), None);
        // other spellings of the same refusal
        assert_eq!(compressed(&big, Some("gzip;q=0.0")), None);
        assert_eq!(compressed(&big, Some("gzip; q = 0.000")), None);
        assert!(compressed(&big, Some("gzip;q=0.5")).is_some());
        assert_eq!(compressed(b"small", Some("gzip")), None);
    }

    #[test]
    fn a_budget_gives_back_what_was_taken_and_refuses_beyond() {
        let budget = Budget::new(400);
        // a client holds no more than a quarter of the budget
        let mut first = budget.take("a", 60).unwrap();
        assert!(budget.take("a", 50).is_none() && budget.held() == 60);
        assert!(first.grow(40) && !first.grow(1) && first.bytes() == 100);
        // the other clients have their share, up to the budget for everyone
        let others: Vec<_> = ["b", "c", "d"]
            .iter()
            .map(|client| budget.take(client, 100).unwrap())
            .collect();
        assert!(budget.take("e", 1).is_none() && budget.held() == 400);
        drop(first);
        assert_eq!(budget.held(), 300);
        assert!(budget.take("a", 100).is_some() && budget.take("e", 100).is_some());
        drop(others);
        assert_eq!(budget.held(), 0);
    }

    /// A few addresses that take the whole budget with large unread responses do not get an ordinary response
    /// refused to another client.
    #[test]
    fn big_takes_leave_a_reserve_for_small_ones() {
        let mib = 1u64 << 20;
        let budget = Budget::new(64 * mib);
        assert_eq!(budget.most_at_once(), 16 * mib);
        // four clients take 14 MiB each: 56 MiB, the budget minus the reserve
        let big: Vec<_> = ["a", "b", "c", "d"]
            .iter()
            .map(|client| budget.take(client, 14 * mib).unwrap())
            .collect();
        // one more large take is refused, for a fifth client as for a growing body
        assert_eq!(budget.try_take("e", 2 * mib).err(), Some(NoRoom::NotNow));
        let mut body = budget.take("g", 0).unwrap();
        assert!(body.grow(mib) && !body.grow(1));
        // small takes go into the reserve, up to the whole budget
        let small: Vec<_> = (0..7).map(|_| budget.take("f", mib).unwrap()).collect();
        assert!(budget.take("f", mib).is_none() && budget.held() == 64 * mib);
        // what exceeds a client's share will never go through, and the budget reports it
        assert_eq!(budget.try_take("h", 17 * mib).err(), Some(NoRoom::Never));
        drop((big, small, body));
        assert_eq!(budget.held(), 0);
    }

    /// Seven addresses drop their large response without reading it and ask for another at once: the room freed does not
    /// always go back to them. Nothing waits: a client that leaves a large response is set aside, for longer
    /// at each repeat.
    #[test]
    fn a_client_that_leaves_its_big_answers_unread_is_set_aside_longer_each_time() {
        let mib = 1u64 << 20;
        let budget = Budget::new(64 * mib);
        let start = Instant::now();
        let at = |millis: u64| start + Duration::from_millis(millis);
        // four attackers hold 56 MiB: the victim is refused
        let mut held: Vec<_> = ["a", "b", "c", "d"]
            .iter()
            .map(|client| budget.try_take_at(client, 14 * mib, at(0)).ok())
            .collect();
        assert_eq!(
            budget.try_take_at("victim", 14 * mib, at(100)).err(),
            Some(NoRoom::NotNow)
        );
        // "a" drops its response unread and asks for another at once: it is set aside, the victim goes through
        held[0] = None;
        budget.left_unread_at("a", at(4000));
        assert_eq!(
            budget.try_take_at("a", 14 * mib, at(4010)).err(),
            Some(NoRoom::NotNow)
        );
        let served = budget.try_take_at("victim", 14 * mib, at(5000)).unwrap();
        drop(served);
        // all of them drop: set aside, together they hold only a quarter of the room (14 MiB out of 56)
        for (number, client) in ["b", "c", "d"].iter().enumerate() {
            held[number + 1] = None;
            budget.left_unread_at(client, at(4000));
        }
        let one = budget.try_take_at("b", 14 * mib, at(6000)).unwrap();
        assert_eq!(
            budget.try_take_at("c", 14 * mib, at(6000)).err(),
            Some(NoRoom::NotNow)
        );
        // the victim is served as much as it asks
        let again = budget.try_take_at("victim", 14 * mib, at(6000)).unwrap();
        drop((one, again));
        // ten seconds later "a" comes back and does it again: twenty seconds, then forty, eighty at most
        let back = budget.try_take_at("a", 14 * mib, at(14_000)).unwrap();
        let fill: Vec<_> = ["e", "f", "g"]
            .iter()
            .map(|client| budget.try_take_at(client, 14 * mib, at(14_000)).unwrap())
            .collect();
        drop(back);
        budget.left_unread_at("a", at(18_000));
        assert_eq!(
            budget.try_take_at("a", 14 * mib, at(18_000 + 19_000)).err(),
            Some(NoRoom::NotNow)
        );
        let later = budget
            .try_take_at("a", 14 * mib, at(18_000 + 20_000))
            .unwrap();
        drop(later);
        for round in 0..5u64 {
            budget.left_unread_at("a", at(40_000 + round * 100));
        }
        assert_eq!(
            budget.try_take_at("a", 14 * mib, at(40_400 + 79_000)).err(),
            Some(NoRoom::NotNow)
        );
        assert!(
            budget
                .try_take_at("a", 14 * mib, at(40_400 + 80_000))
                .is_ok()
        );
        // set aside, a client keeps its small takes, and its large ones while the budget is free
        drop(fill);
        budget.left_unread_at("h", at(200_000));
        assert!(
            budget
                .try_take_at("h", mib, at(200_000))
                .is_ok_and(|held| held.bytes() == mib)
        );
        assert!(budget.try_take_at("h", 14 * mib, at(200_000)).is_ok());
        assert_eq!(budget.held(), 0);
    }

    /// Ever-new addresses, each holding a large response without reading it, do not get ahead of an
    /// already served client indefinitely. When responses are left in this way, the
    /// last quarter of the room is kept for clients that have read a response to the end.
    #[test]
    fn new_addresses_that_read_nothing_do_not_starve_a_client_that_reads() {
        let mib = 1u64 << 20;
        let budget = Budget::new(64 * mib);
        let start = Instant::now();
        let at = |millis: u64| start + Duration::from_millis(millis);
        // the victim has read a response to the end
        drop(budget.try_take_at("victim", 7 * mib, at(0)).unwrap());
        budget.read_whole_at("victim", 7 * mib, at(500));
        // with no left response, new addresses take all the room
        let free: Vec<_> = (0..8)
            .map(|number| {
                budget
                    .try_take_at(&format!("new-{number}"), 7 * mib, at(1000))
                    .unwrap()
            })
            .collect();
        drop(free);
        // three responses left within ten seconds: new addresses no longer exceed three quarters (42 MiB out of 56)
        for number in 0..3 {
            budget.left_unread_at(&format!("gone-{number}"), at(2000));
        }
        let fresh: Vec<_> = (0..12)
            .filter_map(|number| {
                budget
                    .try_take_at(&format!("other-{number}"), 7 * mib, at(3000))
                    .ok()
            })
            .collect();
        assert_eq!((fresh.len(), budget.held()), (6, 42 * mib));
        // the victim is served in the last quarter, as many times as it comes back
        for round in 0..5 {
            let served = budget
                .try_take_at("victim", 7 * mib, at(3000 + round * 1000))
                .unwrap();
            assert_eq!(
                budget
                    .try_take_at(
                        &format!("another-new-{round}"),
                        7 * mib,
                        at(3000 + round * 1000)
                    )
                    .err(),
                Some(NoRoom::NotNow)
            );
            drop(served);
        }
        // A never-served client, refused, that comes back every second: after three seconds it is known, and gets
        // into the last quarter. A new address for each request never gets in.
        for second in 0..3 {
            assert_eq!(
                budget
                    .try_take_at("newcomer", 7 * mib, at(7000 + second * 1000))
                    .err(),
                Some(NoRoom::NotNow),
                "{second}"
            );
            assert_eq!(
                budget
                    .try_take_at(
                        &format!("rotating-{second}"),
                        7 * mib,
                        at(7000 + second * 1000)
                    )
                    .err(),
                Some(NoRoom::NotNow)
            );
        }
        for number in 0..3 {
            budget.left_unread_at(&format!("gone-{number}"), at(9500));
        }
        let patient = budget.try_take_at("newcomer", 7 * mib, at(10_000)).unwrap();
        assert_eq!(
            budget.try_take_at("rotating-3", 7 * mib, at(10_000)).err(),
            Some(NoRoom::NotNow)
        );
        drop(patient);
        // ten seconds with no left response: everyone gets all the room back
        assert!(
            budget
                .try_take_at("another-new", 7 * mib, at(19_500))
                .is_ok()
        );
        // a victim that in turn leaves a response no longer counts as a client that reads
        budget.left_unread_at("victim", at(23_000));
        budget.left_unread_at("x", at(23_000));
        budget.left_unread_at("y", at(23_000));
        assert_eq!(
            budget.try_take_at("victim", 7 * mib, at(23_100)).err(),
            Some(NoRoom::NotNow)
        );
    }

    /// A new address that reads a 70 KiB response does not take 13 MiB in the last quarter of the room. A
    /// response read only vouches for takes of its size: twice its own at most.
    #[test]
    fn a_small_answer_read_does_not_open_the_last_quarter_to_a_big_take() {
        let mib = 1u64 << 20;
        let budget = Budget::new(64 * mib);
        let start = Instant::now();
        let at = |millis: u64| start + Duration::from_millis(millis);
        // the victim has read 7 MiB to the end, the attacker 70 KiB, a third client 4 MiB
        budget.read_whole_at("victim", 7 * mib, at(0));
        budget.read_whole_at("attacker", 70 << 10, at(0));
        budget.read_whole_at("middle", 4 * mib, at(0));
        // responses are left: the last quarter is kept for clients that read
        for number in 0..3 {
            budget.left_unread_at(&format!("gone-{number}"), at(1000));
        }
        let _fresh: Vec<_> = (0..6)
            .map(|number| {
                budget
                    .try_take_at(&format!("new-{number}"), 7 * mib, at(2000))
                    .unwrap()
            })
            .collect();
        // the attacker does not get in with a large take, nor by reading 70 KiB again before each attempt
        assert_eq!(
            budget.try_take_at("attacker", 7 * mib, at(2000)).err(),
            Some(NoRoom::NotNow)
        );
        budget.read_whole_at("attacker", 70 << 10, at(2100));
        assert_eq!(
            budget.try_take_at("attacker", 7 * mib, at(2200)).err(),
            Some(NoRoom::NotNow)
        );
        // whoever read 4 MiB gets through for 7 MiB (less than twice), not for 9
        assert_eq!(
            budget.try_take_at("middle", 9 * mib, at(2200)).err(),
            Some(NoRoom::NotNow)
        );
        drop(budget.try_take_at("middle", 7 * mib, at(2200)).unwrap());
        // the victim is served, and a smaller response read afterwards takes nothing away from it
        drop(budget.try_take_at("victim", 7 * mib, at(2300)).unwrap());
        budget.read_whole_at("victim", 2 * mib, at(2400));
        drop(budget.try_take_at("victim", 14 * mib, at(2500)).unwrap());
    }

    /// A response that fits in the free room does not wait behind a larger one that does not. Nothing
    /// waits, and a refusal keeps no room.
    #[test]
    fn a_take_that_fits_passes_whatever_was_refused_before() {
        let mib = 1u64 << 20;
        let budget = Budget::new(64 * mib);
        // 44 MiB held out of 56: 12 free
        let _held: Vec<_> = ["a", "b", "c", "d"]
            .iter()
            .map(|client| budget.take(client, 11 * mib).unwrap())
            .collect();
        assert_eq!(
            budget.try_take("large", 15 * mib).err(),
            Some(NoRoom::NotNow)
        );
        // 2 MiB go through at once, from a new address, and so does a growing body
        let _small = budget.take("new", 2 * mib).unwrap();
        let mut body = budget.take("body", 0).unwrap();
        assert!(body.grow(mib) && body.grow(2 * mib));
    }

    /// A refusal for lack of room does not cut every send that has not moved for five seconds, honest clients
    /// included. A send is reclaimed only if large takes have been refused
    /// for more than five seconds, and only as much as needed to serve the last one.
    #[test]
    fn idle_sends_are_reclaimed_only_after_five_seconds_of_refusals_and_only_as_much_as_needed() {
        let mib = 1u64 << 20;
        let budget = Budget::new(64 * mib);
        let mut _held: Vec<_> = ["a", "b", "c", "d"]
            .iter()
            .map(|client| budget.take(client, 14 * mib).unwrap())
            .collect();
        let start = Instant::now();
        let at = |millis: u64| start + Duration::from_millis(millis);
        let asks = |millis: u64| budget.try_take_at("victim", 10 * mib, at(millis)).is_ok();
        // nobody is refused: nothing is reclaimed
        assert!(!budget.reclaims(14 * mib, at(60_000)));
        // the victim is refused: for less than five seconds, nothing is reclaimed
        assert!(!asks(0) && !budget.reclaims(14 * mib, at(1000)));
        // it comes back every two seconds: after five seconds, one send is reclaimed, and that is enough
        assert!(!asks(2000) && !asks(4000));
        assert!(budget.reclaims(14 * mib, at(5000)));
        assert!(!budget.reclaims(14 * mib, at(5100)));
        // it no longer comes back: nothing more is reclaimed
        assert!(!budget.reclaims(14 * mib, at(4000 + STARVED_KEPT.as_millis() as u64)));
        // an isolated refusal, long afterwards, starts again from zero
        assert!(!asks(60_000) && !budget.reclaims(14 * mib, at(61_000)));
        // refused for five seconds, then served: nothing more is reclaimed for it, even if its response fills the budget
        assert!(!asks(62_000) && !asks(64_000) && !asks(66_000));
        drop(_held.remove(0));
        let served = budget.try_take_at("victim", 10 * mib, at(66_500)).unwrap();
        assert!(!budget.reclaims(14 * mib, at(67_000)));
        drop(served);
    }

    /// A smaller take granted does not reset the five-second count: another client that takes
    /// 2 MiB every three seconds does not defuse the reclaiming in front of four sends that do not move.
    #[test]
    fn a_smaller_take_granted_to_someone_else_does_not_defuse_the_reclaim() {
        let mib = 1u64 << 20;
        let budget = Budget::new(64 * mib);
        // four sends of 13 MiB that do not move: 52 MiB held out of 56
        let mut held: Vec<_> = ["a", "b", "c", "d"]
            .iter()
            .map(|client| budget.take(client, 13 * mib).unwrap())
            .collect();
        let start = Instant::now();
        let at = |millis: u64| start + Duration::from_millis(millis);
        // the victim asks for 13 MiB every two seconds, another client takes 2 MiB every three and gives them back
        assert!(budget.try_take_at("victim", 13 * mib, at(0)).is_err());
        drop(budget.try_take_at("other", 2 * mib, at(1000)).unwrap());
        assert!(budget.try_take_at("victim", 13 * mib, at(2000)).is_err());
        drop(budget.try_take_at("other", 2 * mib, at(4000)).unwrap());
        assert!(budget.try_take_at("victim", 13 * mib, at(4000)).is_err());
        // after five seconds of refusals, one send that does not move is reclaimed, and only one
        assert!(budget.reclaims(13 * mib, at(5200)));
        assert!(!budget.reclaims(13 * mib, at(5300)));
        // the victim is served: nothing more is reclaimed
        drop(held.remove(0));
        let served = budget.try_take_at("victim", 13 * mib, at(6000)).unwrap();
        assert!(!budget.reclaims(13 * mib, at(8000)));
        drop(served);
        // a body growing chunk by chunk records what it needs in all, not its last chunk
        let filled = budget.try_take_at("e", 13 * mib, at(20_000)).unwrap();
        let mut body = budget.try_take_at("body", 0, at(20_000)).unwrap();
        for _ in 0..4 {
            body.try_grow_at(mib, at(20_000)).unwrap();
        }
        assert!(
            body.try_grow_at(mib, at(20_000)).is_err()
                && body.try_grow_at(mib, at(22_000)).is_err()
                && body.try_grow_at(mib, at(24_000)).is_err()
        );
        drop(body);
        // 4 MiB are free: 5 are needed, one send is reclaimed
        assert!(budget.reclaims(13 * mib, at(25_100)));
        drop(filled);
    }

    /// A log that lost lines earlier, its queue full, is not complete, even if its end is written: the bridge
    /// does not exit with code 0.
    #[test]
    fn a_log_that_lost_lines_earlier_is_not_whole_at_the_stop() {
        // (in tests, lines are written directly: nothing waits)
        assert!(log_flushed(Duration::ZERO));
        LOG_LOST.fetch_add(1, Ordering::Relaxed);
        let whole = log_flushed(Duration::ZERO);
        LOG_LOST.fetch_sub(1, Ordering::Relaxed);
        assert!(!whole);
    }

    #[test]
    fn a_client_holds_no_more_places_than_allowed() {
        let places = std::sync::Arc::new(PerClient::default());
        let (one, two) = (places.enter("a", 2).unwrap(), places.enter("a", 2).unwrap());
        assert!(places.enter("a", 2).is_none());
        assert!(places.enter("b", 2).is_some());
        drop(one);
        assert!(places.enter("a", 2).is_some());
        drop(two);
        // no limit
        let _many: Vec<_> = (0..50).map(|_| places.enter("c", 0).unwrap()).collect();
    }

    /// The ceiling on federated calls never lets more than `per_minute` sends through over a sliding minute. A
    /// token bucket would let twice as many through: full at the start, it regains the ceiling within the minute.
    #[test]
    fn the_federated_calls_never_pass_the_ceiling_over_any_sliding_minute() {
        let window = Window::new(6);
        let start = Instant::now();
        // one request with one send per second for three minutes, each finished at once
        let mut sent = Vec::new();
        for second in 0..180 {
            let now = start + Duration::from_secs(second);
            let taken = window.take_up_to("c", now, 1);
            window.settle("c", now, taken, 0);
            if taken == 1 {
                sent.push(second);
            }
        }
        for from in 0..180 {
            let within = sent
                .iter()
                .filter(|at| (from..from + 60).contains(*at))
                .count();
            assert!(
                within <= 6,
                "{within} sends between {from} s and {} s",
                from + 60
            );
        }
        // the ceiling is held, not lost: six sends per minute
        assert_eq!(sent.len(), 18, "{sent:?}");
        // another client has its own ceiling
        assert_eq!(window.take_up_to("other", start, 16), 6);
    }

    /// A reservation counts until its request ends, then for one minute: a send made late in a long request
    /// is counted for the whole minute that follows it. What was not sent goes back to the client at once.
    #[test]
    fn a_reservation_counts_until_its_request_ends_and_what_is_left_comes_back() {
        let window = Window::new(10);
        let start = Instant::now();
        assert_eq!(window.take_up_to("c", start, 4), 4);
        assert_eq!(window.take_up_to("c", start, 16), 6);
        assert_eq!(window.take_up_to("c", start, 1), 0);
        // the first request lasts 90 s: its four calls still count
        let late = start + Duration::from_secs(90);
        assert_eq!(window.wait("c", late), 60);
        // it ends leaving three calls unsent: only one counts, for one minute
        window.settle("c", late, 4, 3);
        assert_eq!(window.take_up_to("c", late, 16), 3);
        // the second ends without sending anything: its six come back
        window.settle("c", late, 6, 6);
        assert_eq!(window.take_up_to("c", late, 16), 6);
        window.settle("c", late, 9, 0);
        assert_eq!(window.wait("c", late + Duration::from_secs(20)), 40);
        assert_eq!(
            window.take_up_to("c", late + Duration::from_secs(59), 16),
            0
        );
        assert_eq!(
            window.take_up_to("c", late + Duration::from_secs(60), 16),
            10
        );
        // giving back more than the reservation creates nothing
        window.settle("c", late + Duration::from_secs(60), 10, 50);
        assert_eq!(
            window.take_up_to("c", late + Duration::from_secs(60), 16),
            10
        );
    }

    /// Beyond `KNOWN_MAX` clients, only those with nothing left counted are forgotten: a client does not reset
    /// its count by bringing in many clients.
    #[test]
    fn many_clients_do_not_reset_the_count_of_one() {
        let window = Window::new(3);
        let start = Instant::now();
        assert_eq!(window.take_up_to("c", start, 3), 3);
        window.settle("c", start, 3, 0);
        for n in 0..KNOWN_MAX + 5 {
            let other = format!("other{n}");
            let taken = window.take_up_to(&other, start + Duration::from_secs(1), 1);
            window.settle(&other, start + Duration::from_secs(1), taken, taken);
        }
        assert_eq!(window.take_up_to("c", start + Duration::from_secs(2), 3), 0);
    }

    /// The write volume quota: a write that would exceed it is refused whole and does not count. Another
    /// client has its own window. The window frees up with time (clock passed as an argument, no waiting).
    #[test]
    fn the_write_volume_refuses_whole_writes_per_client_and_frees_with_the_sliding_minute() {
        let volume = Volume::new(1000);
        let start = Instant::now();
        assert_eq!(volume.take("a", "a", 600, start), Charge::Taken);
        assert_eq!(
            volume.take("a", "a", 300, start + Duration::from_secs(20)),
            Charge::Taken
        );
        // 600 + 300 + 200 would exceed it: refused whole
        assert_eq!(
            volume.take("a", "a", 200, start + Duration::from_secs(30)),
            Charge::Wait
        );
        // the refusal counted nothing: 100 still fit
        assert_eq!(
            volume.take("a", "a", 100, start + Duration::from_secs(30)),
            Charge::Taken
        );
        // another client is not hindered
        assert_eq!(
            volume.take("b", "b", 1000, start + Duration::from_secs(30)),
            Charge::Taken
        );
        // one minute after the first, its 600 bytes have left
        assert_eq!(
            volume.take("a", "a", 200, start + Duration::from_secs(59)),
            Charge::Wait
        );
        assert_eq!(
            volume.take("a", "a", 600, start + Duration::from_secs(60)),
            Charge::Taken
        );
        // larger than one minute's quota: never
        assert_eq!(volume.take("c", "c", 1001, start), Charge::Never);
        // a document read under the lock counts without refusal, and closes the window to the next writes
        volume.force("b", "b", 500, start + Duration::from_secs(40));
        assert_eq!(
            volume.take("b", "b", 1, start + Duration::from_secs(85)),
            Charge::Wait
        );
        let counters = volume.render();
        assert!(
            counters.contains("bridge_write_bytes_total{kind=\"a\"} 1600\n"),
            "{counters}"
        );
        assert!(
            counters.contains("bridge_write_quota_refusals_total{kind=\"a\"} 2\n"),
            "{counters}"
        );
        assert!(
            counters.contains("bridge_write_bytes_total{kind=\"b\"} 1500\n"),
            "{counters}"
        );
        assert!(
            counters.contains("bridge_write_quota_refusals_total{kind=\"c\"} 1\n"),
            "{counters}"
        );
        // a label does not break the counter format
        assert_eq!(label_value("a\"b\\c\nd"), "a\\\"b\\\\c\\nd");
    }

    /// An update GreyCat computes first reserves a slice, a sixteenth of the quota. Writes through the other endpoint
    /// count it, and pass as long as the window plus the reservations stay under the quota. Only the bytes written stay
    /// counted. The exact reservation of a second run is all or nothing.
    #[test]
    fn a_reservation_takes_a_slice_and_only_what_is_written_stays() {
        let volume = Volume::new(1600);
        let start = Instant::now();
        let later = start + Duration::from_secs(10);
        assert_eq!(volume.slice(), 100);
        assert_eq!(volume.take("a", "a", 100, start), Charge::Taken);
        let first = volume.reserve("a", "a", start);
        let mut second = volume.reserve("a", "a", start);
        assert_eq!((first.bytes(), second.bytes()), (100, 100));
        // another client is not hindered
        assert_eq!(volume.take("b", "b", 1600, start), Charge::Taken);
        // the same client, through the other endpoint: up to the quota, reservations counted
        assert_eq!(volume.take("a", "a", 1300, start), Charge::Taken);
        // one byte more: refused
        assert_eq!(volume.take("a", "a", 1, start), Charge::Wait);
        // the first update wrote 30 bytes: its 70 others come back at once
        first.settle(30, later);
        assert_eq!(volume.take("a", "a", 1, later), Charge::Taken);
        // the second needs 500 bytes: refused all or nothing, and it no longer holds anything
        assert_eq!(second.exactly(500, later), Charge::Wait);
        assert_eq!(second.bytes(), 0);
        assert_eq!(second.exactly(1601, later), Charge::Never);
        // 169 bytes are free (1,431 in the window): exactly that passes, then one byte more does not
        assert_eq!(second.exactly(169, later), Charge::Taken);
        assert_eq!(second.bytes(), 169);
        assert_eq!(volume.take("a", "a", 1, later), Charge::Wait);
        second.settle(169, later);
        let counters = volume.render();
        assert!(
            counters.contains("bridge_write_bytes_total{kind=\"a\"} 1600\n"),
            "{counters}"
        );
        assert!(
            counters.contains("bridge_write_quota_refusals_total{kind=\"a\"} 4\n"),
            "{counters}"
        );
    }

    /// The second run of an update that other operations follow reserves the whole free rest, once at least what it
    /// needs so far fits; what it does not write comes back when it is settled. Refused, it holds nothing.
    #[test]
    fn a_second_run_with_operations_following_holds_the_whole_free_rest() {
        let volume = Volume::new(1600);
        let start = Instant::now();
        assert_eq!(volume.take("a", "a", 300, start), Charge::Taken);
        let mut update = volume.reserve("a", "a", start);
        let other = volume.reserve("a", "a", start);
        assert_eq!(update.at_least(200, start), Charge::Taken);
        // everything left: 1,600 minus the 300 counted and the other's 100
        assert_eq!(update.bytes(), 1200);
        assert_eq!(volume.take("a", "a", 1, start), Charge::Wait);
        // it wrote 500: the other 700 come back at once
        update.settle(500, start);
        assert_eq!(volume.take("a", "a", 701, start), Charge::Wait);
        assert_eq!(volume.take("a", "a", 700, start), Charge::Taken);
        // what it needs so far does not fit: refused, it holds nothing
        let mut again = volume.reserve("a", "a", start);
        assert_eq!(again.at_least(1, start), Charge::Wait);
        assert_eq!(again.bytes(), 0);
        drop(other);
        // a second run that holds the whole free rest refuses the client's other writes until it ends
        let mut alone = volume.reserve("b", "b", start);
        assert_eq!(alone.at_least(200, start), Charge::Taken);
        assert_eq!(alone.bytes(), 1600);
        assert_eq!(volume.take("b", "b", 1, start), Charge::Wait);
        alone.settle(0, start);
        assert_eq!(volume.take("b", "b", 1600, start), Charge::Taken);
    }

    /// A refusal due to reservations alone is a refusal like any other: the reservations come back when their
    /// writes end, and the write then fits.
    #[test]
    fn a_refusal_due_to_a_reservation_ends_with_the_reservation() {
        let volume = Volume::new(1600);
        let start = Instant::now();
        let held: Vec<_> = (0..16).map(|_| volume.reserve("a", "a", start)).collect();
        assert_eq!(held.iter().map(Reservation::bytes).sum::<u64>(), 1600);
        assert_eq!(volume.reserve("a", "a", start).bytes(), 0);
        assert_eq!(volume.take("a", "a", 50, start), Charge::Wait);
        // the updates end having written nothing: their reservations come back, and the write fits at once
        for reservation in held {
            reservation.settle(0, start);
        }
        assert_eq!(volume.take("a", "a", 50, start), Charge::Taken);
        // dropped without being settled, a reservation counts in full: the room comes back only with the window
        let held: Vec<_> = (0..15).map(|_| volume.reserve("a", "a", start)).collect();
        drop(held);
        assert_eq!(volume.take("a", "a", 101, start), Charge::Wait);
        let later = start + Duration::from_secs(61);
        assert_eq!(volume.take("a", "a", 1500, later), Charge::Taken);
        let _held = volume.reserve("a", "a", later);
        assert_eq!(
            volume.take("a", "a", 101, later + Duration::from_secs(20)),
            Charge::Wait
        );
    }

    /// A reservation never stays reserved for ever: dropped without being settled, by a panic caught further up or by
    /// a path that forgot it, it counts as written whole (GreyCat may have applied the update within it) and its
    /// reservation is released.
    #[test]
    fn a_reservation_dropped_by_a_panic_is_settled_whole() {
        let volume = Volume::new(1600);
        let start = Instant::now();
        let caught = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            let _reservation = volume.reserve("a", "a", start);
            panic!("a fault while the update runs");
        }));
        assert!(caught.is_err());
        // counted whole: 100 bytes in the window, nothing reserved any more
        assert!(
            volume
                .render()
                .contains("bridge_write_bytes_total{kind=\"a\"} 100\n")
        );
        assert_eq!(volume.take("a", "a", 1500, Instant::now()), Charge::Taken);
        assert!(volume.take("a", "a", 1, Instant::now()) != Charge::Taken);
    }

    /// `take` and `reserve` admit under one lock: threads that take and reserve for the same client at the same instant
    /// never hold more than its quota between them. With the window and the reservations under two locks, a
    /// reservation could slip between `take`'s reading of the reservations and its counting.
    #[test]
    fn take_and_reserve_at_once_never_exceed_the_quota() {
        for _ in 0..20 {
            let volume = Volume::new(1600);
            let now = Instant::now();
            let taken = AtomicU64::new(0);
            let reserved = AtomicU64::new(0);
            std::thread::scope(|scope| {
                let threads: Vec<_> = (0..8)
                    .map(|thread| {
                        let (volume, taken, reserved) = (&volume, &taken, &reserved);
                        scope.spawn(move || {
                            let mut held = Vec::new();
                            for turn in 0..200 {
                                if (turn + thread) % 2 == 0 {
                                    if volume.take("a", "a", 7, now) == Charge::Taken {
                                        taken.fetch_add(7, Ordering::SeqCst);
                                    }
                                } else {
                                    let reservation = volume.reserve("a", "a", now);
                                    reserved.fetch_add(reservation.bytes(), Ordering::SeqCst);
                                    held.push(reservation);
                                }
                            }
                            // held until every thread is done: settled with nothing written
                            held
                        })
                    })
                    .collect();
                let held: Vec<Reservation<'_>> = threads
                    .into_iter()
                    .flat_map(|thread| thread.join().unwrap())
                    .collect();
                for reservation in held {
                    reservation.settle(0, now);
                }
            });
            let (taken, reserved) = (taken.into_inner(), reserved.into_inner());
            assert!(
                taken + reserved <= 1600,
                "{taken} taken and {reserved} reserved"
            );
        }
    }

    /// A small pseudo-random generator, for reproducible interleavings.
    struct Draw(u64);

    impl Draw {
        fn below(&mut self, n: u64) -> u64 {
            self.0 ^= self.0 << 13;
            self.0 ^= self.0 >> 7;
            self.0 ^= self.0 << 17;
            self.0 % n
        }
    }

    /// Property: whatever the interleaving of `hold`, `give_back`, `Ticket::end`, `reserve`, `exactly` (the second run
    /// of an update), `settle` and reservations dropped without being settled, the bytes written by a client over any
    /// sliding minute, plus what may still be written for it, never exceed its quota. Written: a held write (a body, a
    /// `LOAD` document, a send of changes) at any instant between its admission and its end, often long after its
    /// admission, as GreyCat does for an update that waits or runs long; what a settled update wrote
    /// (never more than its reservation, as GreyCat refuses beyond); the whole of a reservation dropped. A write given
    /// back has written nothing. Two hundred seeds of two thousand steps, on a clock that moves by up to three seconds
    /// per step: a write is often held for more than a minute.
    #[test]
    fn no_interleaving_writes_more_than_the_quota_over_a_sliding_minute() {
        const QUOTA: u64 = 1600;
        let mut late_writes = 0;
        for seed in 1..=200u64 {
            let mut draw = Draw(seed.wrapping_mul(0x9E37_79B9_7F4A_7C15));
            let volume = Arc::new(Volume::new(QUOTA));
            let start = Instant::now();
            let mut now = start;
            // what was written, and when; and the held writes, with whether GreyCat has written them yet
            let mut written: Vec<(Instant, u64)> = Vec::new();
            let mut tickets: Vec<(Ticket, bool, Instant)> = Vec::new();
            let mut held: Vec<Reservation<'_>> = Vec::new();
            // the writes done more than a minute after their admission: the case the test is for
            let mut late = 0;
            for step in 0..2000 {
                now += Duration::from_millis(draw.below(3000));
                match draw.below(9) {
                    0 | 1 => {
                        let bytes = 1 + draw.below(400);
                        if let Ok(ticket) = Volume::hold(&volume, "a", "a", (0, bytes), now) {
                            // written at once, or later
                            let at_once = draw.below(2) == 0;
                            if at_once {
                                written.push((now, bytes));
                            }
                            tickets.push((ticket, at_once, now));
                        }
                    }
                    2 => {
                        // GreyCat writes a held write now, after its admission, one time in four
                        let at = draw.below(tickets.len().max(1) as u64 * 4) as usize;
                        if let Some((ticket, done, admitted)) =
                            tickets.get_mut(at).filter(|(_, done, _)| !*done)
                        {
                            written.push((now, ticket.bytes()));
                            *done = true;
                            if now.duration_since(*admitted) > Duration::from_secs(60) {
                                late += 1;
                            }
                        }
                    }
                    3 => {
                        // refused before anything was sent, one time in four: nothing written
                        if draw.below(4) == 0
                            && let Some(at) = tickets.iter().position(|(_, done, _)| !*done)
                        {
                            tickets.swap_remove(at).0.give_back();
                        }
                    }
                    4 => {
                        // the request ends, one time in four (a request is often long); a write not done yet is done
                        // at its end
                        if !tickets.is_empty() && draw.below(4) == 0 {
                            let at = draw.below(tickets.len() as u64) as usize;
                            let (ticket, done, admitted) = tickets.swap_remove(at);
                            if !done {
                                written.push((now, ticket.bytes()));
                                if now.duration_since(admitted) > Duration::from_secs(60) {
                                    late += 1;
                                }
                            }
                            ticket.end(now);
                        }
                    }
                    5 => held.push(volume.reserve("a", "a", now)),
                    6 => {
                        // the second run of an update refused on its slice: exactly what it needs, all or nothing
                        if !held.is_empty() {
                            let at = draw.below(held.len() as u64) as usize;
                            let needs = draw.below(QUOTA + 200);
                            // other operations following: the whole free rest, at least what it needs so far
                            let _ = if draw.below(2) == 0 {
                                held[at].exactly(needs, now)
                            } else {
                                held[at].at_least(needs, now)
                            };
                        }
                    }
                    7 => {
                        if !held.is_empty() {
                            let at = draw.below(held.len() as u64) as usize;
                            let reservation = held.swap_remove(at);
                            let used = draw.below(reservation.bytes() + 1);
                            if used > 0 {
                                written.push((now, used));
                            }
                            reservation.settle(used, now);
                        }
                    }
                    _ => {
                        if !held.is_empty() {
                            let at = draw.below(held.len() as u64) as usize;
                            let reservation = held.swap_remove(at);
                            // a call without a readable answer, or a reservation dropped: counted whole (on the
                            // simulated clock here; a drop uses the real one, see the test of the panic)
                            let bytes = reservation.bytes();
                            if bytes > 0 {
                                written.push((now, bytes));
                            }
                            reservation.settle(bytes, now);
                        }
                    }
                }
                let in_minute: u64 = written
                    .iter()
                    .filter(|(at, _)| now.saturating_duration_since(*at) < Duration::from_secs(60))
                    .map(|(_, bytes)| bytes)
                    .sum();
                // what may still be written: the reservations, and the held writes not written yet
                let reserved: u64 = held.iter().map(Reservation::bytes).sum::<u64>()
                    + tickets
                        .iter()
                        .filter(|(_, done, _)| !*done)
                        .map(|(ticket, _, _)| ticket.bytes())
                        .sum::<u64>();
                assert!(
                    in_minute + reserved <= QUOTA,
                    "seed {seed}, step {step}: {in_minute} written in the last minute and {reserved} reserved"
                );
            }
            late_writes += late;
            for reservation in held {
                reservation.settle(0, now);
            }
            for (ticket, _, _) in tickets {
                ticket.end(now);
            }
        }
        // the case the test is for is drawn: writes done more than a minute after their admission
        assert!(late_writes >= 200, "{late_writes} late writes");
    }

    /// A write given back (refused before anything is sent to GreyCat) leaves its client's window: a thousand writes
    /// given back do not close the quota. The byte counter, which only grows, keeps it.
    #[test]
    fn a_write_given_back_leaves_the_window_of_its_client() {
        let volume = Arc::new(Volume::new(1000));
        let start = Instant::now();
        for n in 0..1000 {
            let at = start + Duration::from_millis(n);
            let ticket = Volume::hold(&volume, "a", "token", (0, 600), at);
            assert!(ticket.is_ok(), "write {n}");
            if let Ok(ticket) = ticket {
                ticket.give_back();
            }
        }
        assert_eq!(
            volume.take("a", "token", 1000, start + Duration::from_secs(1)),
            Charge::Taken
        );
        // a ticket gives back once: given back again, then dropped, it changes nothing more
        let other = Volume::hold(&volume, "z", "z", (0, 600), start).unwrap();
        other.give_back();
        other.give_back();
        drop(other);
        assert_eq!(volume.take("z", "z", 1000, start), Charge::Taken);
        assert_eq!(
            volume.take("a", "token", 1, start + Duration::from_secs(2)),
            Charge::Wait
        );
        assert!(
            volume
                .render()
                .contains("bridge_write_bytes_total{kind=\"token\"} 601000\n")
        );
    }

    /// A body is held from its receipt to the end of its write, then counted for one minute from that end.
    /// A 48 MiB body received at t0 and written by GreyCat at t0 + 70 s: a second one is refused at t0 + 61 s, while
    /// the first is still being written, and until t0 + 130 s, a minute after the first write ended. Dated at its
    /// receipt, the first body would have left the window at t0 + 60 s, and both would have been written in the same
    /// minute.
    #[test]
    fn a_body_counts_until_its_write_ends_and_a_minute_after() {
        let mib = 1 << 20;
        let volume = Arc::new(Volume::new(64 * mib));
        let start = Instant::now();
        let at = |seconds: u64| start + Duration::from_secs(seconds);
        let refusal = |own, bytes, seconds| {
            Volume::hold(&volume, "a", "token", (own, bytes), at(seconds)).err()
        };
        let first = Volume::hold(&volume, "a", "token", (0, 48 * mib), at(0)).unwrap();
        // the room depends on the held body, which enters the window when its request ends, for a minute
        assert_eq!(refusal(0, 48 * mib, 61), Some(Charge::Wait));
        first.end(at(70));
        assert_eq!(refusal(0, 48 * mib, 100), Some(Charge::Wait));
        assert_eq!(refusal(0, 48 * mib, 129), Some(Charge::Wait));
        let second = Volume::hold(&volume, "a", "token", (0, 48 * mib), at(130)).unwrap();
        // another client is never held back
        assert!(Volume::hold(&volume, "b", "token", (0, 64 * mib), at(61)).is_ok());
        second.end(at(131));
    }

    /// A request that can never fit with what it already holds: a 40 MiB upload whose triples, once expanded, make
    /// 70 MiB asks for 30 MiB more while its body is held. Waiting cannot help, as its own body leaves only after it:
    /// 413, not a 429 repeated for ever. A request that fits with what it holds waits as any other.
    #[test]
    fn a_request_that_blocks_itself_is_refused_for_good() {
        let mib = 1 << 20;
        let volume = Arc::new(Volume::new(64 * mib));
        let start = Instant::now();
        let body = Volume::hold(&volume, "a", "token", (0, 40 * mib), start).unwrap();
        assert_eq!(
            Volume::hold(&volume, "a", "token", (40 * mib, 30 * mib), start).err(),
            Some(Charge::Never)
        );
        assert!(Volume::hold(&volume, "a", "token", (40 * mib, 24 * mib), start).is_ok());
        body.end(start);
        // the reservation of an update alone holds the room: a refusal to wait, never a 413
        let update = volume.reserve("c", "c", start);
        let mut whole = volume.reserve("c", "c", start);
        assert_eq!(whole.at_least(1, start), Charge::Taken);
        assert_eq!(
            Volume::hold(&volume, "c", "token", (0, mib), start).err(),
            Some(Charge::Wait)
        );
        whole.settle(0, start);
        update.settle(0, start);
    }

    /// A request that keeps `LOAD` documents already received is refused like any other when its next document does
    /// not fit now (`Wait`, 429 with `Retry-After: 60`). It gets `Never` (413) only when its own bytes and the
    /// document exceed the whole quota, decided under the lock of the accounts, never from the state of other requests.
    #[test]
    fn a_request_that_keeps_documents_waits_unless_it_exceeds_the_quota_alone() {
        let mib = 1 << 20;
        let volume = Arc::new(Volume::new(64 * mib));
        let start = Instant::now();
        let at = |seconds: u64| start + Duration::from_secs(seconds);
        assert_eq!(volume.take("a", "token", 30 * mib, at(0)), Charge::Taken);
        let body = Volume::hold(&volume, "a", "token", (0, WRITE_FLOOR), at(50)).unwrap();
        let kept = Volume::hold(&volume, "a", "token", (WRITE_FLOOR, 10 * mib), at(50)).unwrap();
        let own = WRITE_FLOOR + 10 * mib;
        assert_eq!(
            Volume::hold(&volume, "a", "token", (own, 30 * mib), at(50)).err(),
            Some(Charge::Wait)
        );
        assert_eq!(
            Volume::hold(&volume, "a", "token", (own, 54 * mib), at(50)).err(),
            Some(Charge::Never)
        );
        body.give_back();
        kept.end(at(50));
        // 60 s after the request ended, its document has left the window: the same request fits again
        let passed = Volume::hold(&volume, "a", "token", (0, own + 30 * mib), at(110)).unwrap();
        passed.end(at(110));
    }

    /// Beyond `KNOWN_MAX` clients, only a client with no bytes in its window is forgotten.
    #[test]
    fn many_writers_do_not_reset_the_volume_of_one() {
        let volume = Volume::new(10);
        let start = Instant::now() + Duration::from_secs(120);
        assert_eq!(volume.take("c", "c", 10, start), Charge::Taken);
        for n in 0..KNOWN_MAX + 5 {
            let _ = volume.take(
                &format!("other{n}"),
                "anonymous",
                1,
                start - Duration::from_secs(120),
            );
        }
        assert_eq!(
            volume.take("c", "c", 1, start + Duration::from_secs(1)),
            Charge::Wait
        );
    }

    /// The storage size is only written after a first successful reading. A failed reading keeps the last one and is counted.
    #[test]
    fn the_storage_size_is_kept_across_a_failed_survey() {
        let storage = Storage::default();
        assert!(!storage.render().contains("bridge_greycat_store_bytes "));
        storage.surveyed(Ok(4_000_000));
        storage.surveyed(Ok(7_800_000));
        storage.surveyed(Err("unreachable".into()));
        let counters = storage.render();
        assert!(
            counters.contains("bridge_greycat_store_bytes 7800000\n")
                && counters.contains("bridge_greycat_store_poll_failures_total 1\n"),
            "{counters}"
        );
    }
}
