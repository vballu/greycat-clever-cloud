//! Biscuit tokens: another way to present oneself to the bridge, alongside password accounts.
//!
//! A token is signed by its issuer's private key. The bridge holds only the public key
//! (`BRIDGE_BISCUIT_PUBLIC_KEY`): it verifies without asking anyone, and cannot issue tokens.
//! The token is presented in the `Authorization: Bearer <token>` header.
//!
//! # What the issuer writes in the token
//!
//! In the first block, signed by the issuer's key. Only this block grants rights.
//!
//! | Fact | Meaning |
//! |---|---|
//! | `user("alice")` | Who the token is for: the name kept by the log and by the per-client throttle. |
//! | `right("read")`, `right("write")` | What it allows (read or write). Writing also allows reading. |
//! | `read_graph("http://…")` | A graph it lets the holder read. Without this fact: all graphs. `default` stands for the default graph. |
//! | `write_graph("http://…")` | A graph it lets the holder write, and therefore read. Without this fact: every graph it lets the holder read. |
//! | `predicate("http://…")` | A predicate it lets the holder see. Without this fact: all predicates. |
//!
//! # What any block can add
//!
//! A token's holder can add a block to it, without the issuer's key. An added block can only narrow the token: its
//! `right`, `read_graph`, `write_graph` and `predicate` facts are ignored.
//!
//! | Fact or check | Meaning |
//! |---|---|
//! | `closed_graph("http://…")` | A closed graph: neither read nor written. |
//! | `hidden_predicate("http://…")` | A hidden predicate: its triples are neither returned nor written. |
//! | `limit("duration_seconds", 30)` | A limit lower than the bridge's. Names: `duration_seconds`, `calls`, `triples`, `response_mib`, `memory_mib`. The lowest wins. |
//! | `check if …` | A condition on the request: see the facts below. |
//! | `reject if …` | A refusal when the condition holds. |
//!
//! The rate (`limit("requests_per_minute", n)`) can only be set by the issuer, in the first block. It is the only
//! limit that keeps state between two requests: lowered by a holder, it would grant one more bucket per value. A
//! token whose added block carries it is refused at admission, with the reason.
//!
//! A token has no more than sixteen blocks: beyond that, it is refused before its signatures are verified.
//!
//! # What the bridge states about each request
//!
//! | Fact | Values |
//! |---|---|
//! | `time(…)` | The time of the request. |
//! | `operation(…)` | `read` (read) or `write` (write). |
//! | `point(…)` | `sparql` or `store`: the endpoint. |
//! | `architecture(…)` | `oxigraph` (the embedded Oxigraph architecture) or `greycat` (the GreyCat-native architecture). |
//! | `method(…)` | `GET`, `POST`, `PUT`, `DELETE`, `HEAD`. |
//! | `form(…)` | `select`, `ask`, `construct` or `describe`, for a query. |
//! | `update(…)` | `insert`, `delete`, `load`, `clear`, `create`, `drop`: one per operation of an update. On `/store`: `PUT` states `clear` and `insert`, `DELETE` states `drop`, `POST` states `insert`. |
//! | `target_graph(…)` | Each graph the request writes: the one in the `/store` address, those an N-Quads or TriG upload names, those an update names. `default`: the default graph. `?`: a graph taken from a variable. `*`: all graphs. |
//! | `function(…)` | `words` (word search), `service` (federated query). |
//! | `client(…)` | The caller's address. |
//! | `instance(…)` | The name of the database receiving the request: `BRIDGE_INSTANCE_NAME`, chosen by the operator. Always stated when tokens are switched on. |
//!
//! Examples: `check if operation("read")` makes a read-only token;
//! `check if time($t), $t < 2027-01-01T00:00:00Z` gives it an end date;
//! `check if form("select")` lets only `SELECT` queries through;
//! `reject if update("drop")` forbids dropping a graph;
//! `check if client("203.0.113.7")` binds it to an address;
//! `check if instance("triplestore-b")` limits it to the `triplestore-b` database.
//!
//! # Limiting a token to one database
//!
//! The `instance(…)` fact comes from the bridge alone. A block's check sees only the bridge's facts, those of the
//! issuer's block and those of its own block: a block added later by a holder can write `instance("…")`, but that
//! fact satisfies no other block's check. A token limited to `triplestore-b` by its holder
//! (`token attenuate --instance triplestore-b`) is therefore refused by every other database, even if a later
//! holder adds a block that claims otherwise. In federation, the client gives each source a token limited to it: the
//! database that relays the request cannot use it at home.
//!
//! # What data restrictions change
//!
//! A token that limits graphs or predicates sees only what it is entitled to see, whatever the query: the bridge
//! filters what GreyCat returns, and checks each change before writing it (`source::Restricted`). This holds for the
//! embedded Oxigraph architecture, where the bridge evaluates the query. On the GreyCat-native architecture, tokens
//! are refused unless `BRIDGE_TOKENS_GREYCAT_NATIVE=1`; once admitted, GreyCat evaluates alone, so the bridge passes
//! the token's rights to it (`source::under_rights`) and GreyCat applies them to what a query or an update reads, and
//! to what an update writes. Without those rights passed on, such a token is refused.
//!
//! # Revoking a token
//!
//! A token does not expire by itself before its end date. `BRIDGE_BISCUIT_REVOKED_IDS` lists the identifiers of revoked
//! tokens: a token with a block on that list is refused, and so are the tokens derived from it.
//! An identifier has exactly 128 hexadecimal digits; any other form stops the start-up (`revocations`).
//! The list held by GreyCat is read again from time to time (`refresh`). Until it has been read once, no token is
//! admitted (`list_read`): a revoked token would not be recognised. Once read, the list is kept through failed rereads
//! for `STALE_INTERVALS` refresh intervals at most; beyond that, no token is admitted either (`list_current`).

use biscuit_auth::builder::{Algorithm, AuthorizerBuilder};
use biscuit_auth::{Biscuit, KeyPair, PrivateKey, PublicKey};
use std::collections::BTreeMap;

/// The refusal of a token whose block added by a holder sets a rate.
pub const RATE_ADDED: &str = "token refused: a rate per minute (limit requests_per_minute) can only be set by the issuer, in the token's first block. A block added by a holder carries one: remove it.";
/// The refusal of a token whose end date has passed, read at admission.
pub const EXPIRED: &str = "token expired: its end date has passed";
/// The most blocks a token can have: the issuer's, plus fifteen added ones. Each block costs a signature check, and
/// 47 blocks fit in 8 KiB.
pub const BLOCKS_MAX: usize = 16;
pub const TOO_MANY_BLOCKS: &str = "token refused: it has more than sixteen blocks";

/// The number of blocks in a token, read without verifying any signature. Nothing if the token cannot be read.
pub fn blocks(token: &str) -> Option<usize> {
    biscuit_auth::UnverifiedBiscuit::from_base64(token.trim())
        .ok()
        .map(|unverified| unverified.block_count())
}

/// The time in seconds since 1970 of a date written the way `ops::iso` writes it (`2026-11-17T08:00:00Z`).
fn seconds_of(written: &str) -> Option<u64> {
    let digits = |from: usize, to: usize| written.get(from..to)?.parse::<i64>().ok();
    let bytes = written.as_bytes();
    if written.len() != 20
        || bytes[4] != b'-'
        || bytes[7] != b'-'
        || bytes[10] != b'T'
        || bytes[13] != b':'
        || bytes[16] != b':'
        || bytes[19] != b'Z'
    {
        return None;
    }
    let (year, month, day, hour, minute, second) = (
        digits(0, 4)?,
        digits(5, 7)?,
        digits(8, 10)?,
        digits(11, 13)?,
        digits(14, 16)?,
        digits(17, 19)?,
    );
    // from the calendar to a number of days (Howard Hinnant's civil algorithm, the inverse of `ops::iso`)
    let year = if month <= 2 { year - 1 } else { year };
    let era = year.div_euclid(400);
    let year_of_era = year.rem_euclid(400);
    let day_of_year = (153 * (if month > 2 { month - 3 } else { month + 9 }) + 2) / 5 + day - 1;
    let day_of_era = year_of_era * 365 + year_of_era / 4 - year_of_era / 100 + day_of_year;
    let days = era * 146_097 + day_of_era - 719_468;
    u64::try_from(days * 86_400 + hour * 3600 + minute * 60 + second).ok()
}

/// The nearest end date a block sets, if it sets one in the form the bridge's command writes:
/// `check if time($t), $t < 2026-11-17T08:00:00Z`. Read from the block's text: no rule runs.
fn until_of(block: &str) -> Option<u64> {
    block
        .split("check if time($")
        .skip(1)
        .filter_map(|rest| {
            let (variable, rest) = rest.split_once("), $")?;
            let rest = rest.strip_prefix(variable)?.trim_start();
            let (strict, rest) = match rest.strip_prefix("<=") {
                Some(rest) => (false, rest),
                None => (true, rest.strip_prefix('<')?),
            };
            let date: String = rest
                .trim_start()
                .chars()
                .take_while(|c| c.is_ascii_alphanumeric() || matches!(c, '-' | ':'))
                .collect();
            // "before or at this instant": expired one second later
            seconds_of(&date).map(|until| if strict { until } else { until + 1 })
        })
        .min()
}

/// The value of a limit read from a token. Fail fast: a negative value gets the token refused, with the reason.
/// Silently taken as 1, it would be harmless, but the holder would not know why everything is refused. Zero counts
/// as 1: it would otherwise mean "no limit", which only the operator can set.
fn limit_value(name: &str, value: i64) -> Result<u64, String> {
    u64::try_from(value).map(|value| value.max(1)).map_err(|_| {
        format!("token refused: the limit {name} is {value}, a limit is a positive number")
    })
}

/// The name of the default graph in a token.
pub const DEFAULT_GRAPH: &str = "default";

/// The form of an instance name (`BRIDGE_INSTANCE_NAME`, `token attenuate --instance`).
pub const INSTANCE_FORM: &str =
    "1 to 64 characters among the lower-case letters a to z, the digits, \"-\" and \".\"";

/// A checked instance name: the form is strict so that a given name is written only one way, by the operator as in
/// the token, and never carries a quote into a rule.
pub fn instance_name(value: &str) -> Result<&str, String> {
    let allowed = |byte: u8| {
        byte.is_ascii_lowercase() || byte.is_ascii_digit() || byte == b'-' || byte == b'.'
    };
    if (1..=64).contains(&value.len()) && value.bytes().all(allowed) {
        Ok(value)
    } else {
        // (the value is not repeated: a token given there by mistake would reach the error output)
        Err(format!(
            "the value is not an instance name: {INSTANCE_FORM}, for example triplestore-a"
        ))
    }
}

/// What a block says about the instances where the token is valid, read from its text.
#[derive(Debug, Clone, PartialEq, Eq)]
enum Aim {
    /// The block mentions no instance.
    Nowhere,
    /// The block limits the token to one of these instances: a single check of the exact form the command writes.
    Only(Vec<String>),
    /// The block mentions instances some other way: its rule needs reading, and the token may be valid elsewhere.
    Unknown,
}

/// The instances a block targets. Only the exact form that `token attenuate --instance` writes is recognised:
/// `check if instance("a") or instance("b");`, as the only line of the block that names `instance(`. Names picked
/// out of the text of any check would present `check if instance("b") or true` as limited to b, when it is valid
/// everywhere. Any other line that names `instance(` (another check, a fact, a rule that could satisfy its own
/// block's check) makes the rule "unrecognised".
fn instances_of(block: &str) -> Aim {
    let exact = |line: &str| -> Option<Vec<String>> {
        let body = line.strip_prefix("check if ")?.strip_suffix(';')?;
        body.split(" or ")
            .map(|part| {
                part.strip_prefix("instance(\"")?
                    .strip_suffix("\")")
                    .and_then(|name| instance_name(name).ok())
                    .map(str::to_owned)
            })
            .collect()
    };
    let lines: Vec<&str> = block
        .lines()
        .map(str::trim)
        .filter(|line| line.contains("instance("))
        .collect();
    match lines.as_slice() {
        [] => Aim::Nowhere,
        [line] => exact(line).map_or(Aim::Unknown, Aim::Only),
        _ => Aim::Unknown,
    }
}

/// What a verified token allows for a request.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct Grant {
    pub user: Option<String>,
    /// True if the request, which writes, is allowed.
    pub write: bool,
    /// The only readable graphs. `None`: all of them.
    pub read_graphs: Option<Vec<String>>,
    /// The only writable graphs. `None`: every readable one.
    pub write_graphs: Option<Vec<String>>,
    /// The closed graphs.
    pub closed_graphs: Vec<String>,
    /// The only visible predicates, with their angle brackets. `None`: all of them.
    pub only_predicates: Option<Vec<String>>,
    /// The hidden predicates, with their angle brackets.
    pub hidden_predicates: Vec<String>,
    /// The limits the token lowers: the lowest for each name.
    pub limits: BTreeMap<String, u64>,
}

impl Grant {
    fn name(graph: Option<&str>) -> &str {
        graph.unwrap_or(DEFAULT_GRAPH)
    }

    /// True if the token lets the holder read this graph. `None`: the default graph.
    pub fn reads(&self, graph: Option<&str>) -> bool {
        let name = Self::name(graph);
        let listed = |list: &Option<Vec<String>>| {
            list.as_ref()
                .is_some_and(|graphs| graphs.iter().any(|g| g == name))
        };
        !self.closed_graphs.iter().any(|g| g == name)
            && (self.read_graphs.is_none()
                || listed(&self.read_graphs)
                || listed(&self.write_graphs))
    }

    /// True if the token lets the holder write to this graph.
    pub fn writes(&self, graph: Option<&str>) -> bool {
        let name = Self::name(graph);
        self.reads(graph)
            && self
                .write_graphs
                .as_ref()
                .is_none_or(|graphs| graphs.iter().any(|g| g == name))
    }

    /// True if the token lets the holder see this predicate, written with its angle brackets.
    pub fn shows(&self, predicate: &str) -> bool {
        !self.hidden_predicates.iter().any(|p| p == predicate)
            && self
                .only_predicates
                .as_ref()
                .is_none_or(|only| only.iter().any(|p| p == predicate))
    }

    /// True if some predicates are hidden from this token.
    pub fn hides_predicates(&self) -> bool {
        self.only_predicates.is_some() || !self.hidden_predicates.is_empty()
    }

    /// True if the token does not see all the data: the bridge must then filter what it reads and writes.
    pub fn narrows_data(&self) -> bool {
        self.read_graphs.is_some()
            || self.write_graphs.is_some()
            || !self.closed_graphs.is_empty()
            || self.hides_predicates()
    }

    /// A limit lowered by the token: the lower of its own and the bridge's. 0: no limit.
    pub fn limit(&self, name: &str, of_bridge: u64) -> u64 {
        match self.limits.get(name) {
            Some(mine) if of_bridge == 0 || *mine < of_bridge => *mine,
            _ => of_bridge,
        }
    }
}

/// What the bridge knows about a request, and states to the token.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct Context {
    /// `read` or `write`.
    pub operation: String,
    /// `sparql` or `store`.
    pub point: String,
    /// `oxigraph` or `greycat`.
    pub architecture: String,
    pub method: String,
    /// `select`, `ask`, `construct` or `describe`.
    pub form: Option<String>,
    /// The operations of an update: `insert`, `delete`, `load`, `clear`, `create`, `drop`.
    pub updates: Vec<String>,
    /// The target graph on `/store`; `default` for the default graph.
    pub target: Option<String>,
    /// The other graphs the request writes: those an update names, those an N-Quads or TriG upload names in its
    /// body. `default` for the default graph, `?` for a graph taken from a variable, `*` for all graphs.
    pub more_targets: Vec<String>,
    /// `words`, `service`.
    pub features: Vec<String>,
    /// True: the bridge could not parse the request. It can therefore state nothing about it to the token, and
    /// refuses it.
    pub unreadable: bool,
    pub client: String,
    /// The time, in seconds since 1970.
    pub now: u64,
}

/// Why a token does not pass: it is not valid (401), or it does not allow this request (403).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Refusal {
    Invalid(String),
    Forbidden(String),
}

/// Verifies the tokens presented to the bridge.
#[derive(Clone)]
pub struct Tokens {
    root: PublicKey,
    /// The tokens revoked by the bridge's setting, read at start-up.
    revoked: Vec<String>,
    /// The tokens revoked in the source, read again from time to time.
    live: std::sync::Arc<std::sync::Mutex<Live>>,
    /// The original tokens a derived token of which has exceeded the computation limits: how many times, and since when.
    heavy: std::sync::Arc<
        std::sync::Mutex<std::collections::HashMap<String, (u32, std::time::Instant)>>,
    >,
    /// The name of this database (`BRIDGE_INSTANCE_NAME`), stated to each token through the `instance(…)` fact. Without a
    /// name, the fact is not stated: a token limited to one database is then refused everywhere. The bridge does not
    /// start without a name when tokens are switched on (`config::instance`).
    instance: Option<String>,
}

/// The list of revoked tokens held by the source, as the bridge read it.
#[derive(Debug, Default)]
struct Live {
    /// The time of the last read attempt, successful or not.
    last: Option<std::time::Instant>,
    /// The identifiers read at the last successful read.
    ids: Vec<String>,
    /// True as soon as a read has succeeded. Before that, no token is admitted (`list_read`).
    read: bool,
    /// The time the read of the held list began: a read that began earlier does not replace it.
    kept: Option<std::time::Instant>,
}

impl Live {
    /// True if a list has been read and is not too old: see `Tokens::list_current`.
    fn current(&self, now: std::time::Instant, every: std::time::Duration) -> bool {
        self.read
            && self.kept.is_some_and(|kept| {
                now.saturating_duration_since(kept) < every.saturating_mul(STALE_INTERVALS)
            })
    }
}

/// Until the list of revoked tokens has been read once, it is retried on each token request, at most once per this
/// interval: once the database is back, tokens pass again quickly.
pub const UNREAD_RETRY: std::time::Duration = std::time::Duration::from_secs(1);
/// What a token receives while the list of revoked tokens has never been read: 503, retry in a second.
pub const UNREAD: &str = "tokens refused for now: the list of revoked tokens, held by GreyCat, has not yet been read since the bridge started. Come back in a moment.";
/// The held list of revoked tokens is too old once it has not been read again for this many refresh intervals: every
/// token is then refused, as before the first read. Without this bound, a source kept busy beyond the read's timeout
/// would let a token revoked meanwhile pass for ever.
pub const STALE_INTERVALS: u32 = 3;
/// What a token receives while the held list of revoked tokens is too old: 503, retry in a second.
pub const STALE: &str = "tokens refused for now: the list of revoked tokens, held by GreyCat, could not be read again for too long. Come back in a moment.";

/// What a token whose computation exceeds the bridge's limits receives.
pub const TOO_HEAVY: &str = "token refused: its computation exceeds the bridge's limits";
/// After this many over-heavy computations within `HEAVY_TIME`, the original token and all its derived tokens are
/// suspended until that duration ends.
const HEAVY_MAX: u32 = 3;
const HEAVY_TIME: std::time::Duration = std::time::Duration::from_secs(300);

/// The limits on a token's computation. The library's own leave only one millisecond: on a loaded machine, a valid
/// token would be refused ("Reached Datalog execution limits"). The number of
/// facts and iterations stays the library's: that is what bounds the work a token can demand.
fn run_limits() -> biscuit_auth::AuthorizerLimits {
    biscuit_auth::AuthorizerLimits {
        max_time: std::time::Duration::from_millis(500),
        ..Default::default()
    }
}

/// The limits on reading a token's name: a far shorter computation than checking a request.
/// An honest token takes less than a millisecond; a weighed-down token does not hold its place any longer.
fn name_limits() -> biscuit_auth::AuthorizerLimits {
    biscuit_auth::AuthorizerLimits {
        max_time: std::time::Duration::from_millis(100),
        ..Default::default()
    }
}

/// An IRI as a token keeps it: without angle brackets. `<http://example.org/p>` and `http://example.org/p` stand for the same IRI.
/// Without this, a restriction written with its angle brackets would hide and close nothing, without any error.
fn bare(address: &str) -> &str {
    let trimmed = address.trim();
    trimmed
        .strip_prefix('<')
        .and_then(|rest| rest.strip_suffix('>'))
        .unwrap_or(trimmed)
}

/// A restriction's IRI, checked: a badly written restriction would restrict nothing, silently.
/// Refused: whitespace or a forbidden character in an IRI, a prefixed name (`e:salary`), a bare name.
/// Accepted: an absolute IRI (`http://…`, `https://…`, `urn:…` and the other known schemes without slashes),
/// and `default` for the default graph when `graph` is true.
/// What cannot be checked here: a well-formed IRI that is not the one used in the data (an extra trailing slash).
/// `token inspect` shows what the token carries.
fn checked(value: &str, graph: bool) -> Result<&str, String> {
    let address = bare(value);
    if graph && address == DEFAULT_GRAPH {
        return Ok(address);
    }
    // (the value is not repeated: a token given there by mistake would reach the error output; the caller names
    // the option and its rank)
    let wrong = |why: &str| {
        Err(format!(
            "not a full IRI ({why}): write for example http://example.org/name"
        ))
    };
    if address.is_empty()
        || address
            .chars()
            .any(|c| c.is_whitespace() || c.is_control() || "<>\"{}|^`\\".contains(c))
    {
        return wrong("whitespace or forbidden character");
    }
    let Some((scheme, rest)) = address.split_once(':') else {
        return wrong("no scheme");
    };
    let valid_scheme = scheme
        .chars()
        .next()
        .is_some_and(|c| c.is_ascii_alphabetic())
        && scheme
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || "+.-".contains(c));
    let known = [
        "urn", "tag", "mailto", "did", "doi", "info", "geo", "tel", "data", "file",
    ]
    .contains(&scheme.to_ascii_lowercase().as_str());
    if !valid_scheme || rest.is_empty() || !(rest.starts_with("//") || known) {
        return wrong("a prefixed name is not expanded");
    }
    Ok(address)
}

/// The number of hexadecimal digits in a revocation identifier: that of a block, as `token inspect` writes it.
pub const REVOCATION_DIGITS: usize = 128;

/// The identifiers of `BRIDGE_BISCUIT_REVOKED_IDS`, in lower case: separated by commas, semicolons or whitespace of any
/// kind (tab, line feed). Each must have exactly 128 hexadecimal digits.
/// A truncated identifier, one in quotes, or one stuck to another by a tab would revoke nothing: it stops the
/// start-up, with the reason. The message names the rank of the identifier in the list, never its text: a token
/// pasted there by mistake would reach the log.
pub fn revocations(list: &str) -> Result<Vec<String>, String> {
    list.split(|c: char| c == ',' || c == ';' || c.is_whitespace())
        .filter(|id| !id.is_empty())
        .enumerate()
        .map(|(index, id)| {
            if id.len() == REVOCATION_DIGITS && id.bytes().all(|byte| byte.is_ascii_hexdigit()) {
                Ok(id.to_ascii_lowercase())
            } else {
                Err(format!(
                    "BRIDGE_BISCUIT_REVOKED_IDS: identifier {} of the list ({} characters) is not a revocation identifier: each needs exactly {REVOCATION_DIGITS} hexadecimal digits, as \"token inspect\" writes them, separated by commas or whitespace",
                    index + 1,
                    id.chars().count()
                ))
            }
        })
        .collect()
}

fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|byte| format!("{byte:02x}")).collect()
}

fn unbracketed(values: Vec<(String,)>) -> Vec<(String,)> {
    values
        .into_iter()
        .map(|(value,)| (bare(&value).to_owned(),))
        .collect()
}

fn bracketed(iris: Vec<(String,)>) -> Vec<String> {
    iris.into_iter().map(|(iri,)| format!("<{iri}>")).collect()
}

impl Tokens {
    /// `public_key` is the issuer's public key, in hexadecimal. `revoked` lists the identifiers of revoked tokens: see
    /// `revocations`.
    pub fn new(public_key: &str, revoked: &str) -> Result<Self, String> {
        let root = PublicKey::from_bytes_hex(public_key.trim(), Algorithm::Ed25519)
            .map_err(|e| format!("unreadable public key: {e}"))?;
        let revoked = revocations(revoked)?;
        Ok(Self {
            root,
            revoked,
            live: Default::default(),
            heavy: Default::default(),
            instance: None,
        })
    }

    /// Gives this verifier the database's name, stated to each token through the `instance(…)` fact.
    pub fn on_instance(mut self, name: &str) -> Result<Self, String> {
        self.instance = Some(instance_name(name)?.to_owned());
        Ok(self)
    }

    /// The identifier of the original token: that of the issuer's block. Every token a holder derives from it shares
    /// it, whatever the holder adds.
    pub fn origin(&self, token: &str) -> Option<String> {
        Biscuit::from_base64(token.trim(), self.root)
            .ok()?
            .revocation_identifiers()
            .first()
            .map(|id| hex(id))
    }

    /// Records that a computation of this token exceeded the limits. The library cannot stop a rule in the middle of
    /// an iteration: the process's watchdog thread cuts it off, and the bridge keeps count here.
    pub fn note_heavy(&self, token: &str, now: std::time::Instant) {
        let Some(origin) = self.origin(token) else {
            return;
        };
        let mut heavy = crate::ops::locked(&self.heavy, "heavy tokens");
        if heavy.len() >= 10_000 {
            heavy.retain(|_, (_, since)| now.saturating_duration_since(*since) < HEAVY_TIME);
        }
        // the duration runs from the last overrun: the suspension always lasts `HEAVY_TIME` after the third one
        let entry = heavy.entry(origin).or_insert((0, now));
        if now.saturating_duration_since(entry.1) >= HEAVY_TIME {
            entry.0 = 0;
        }
        entry.0 += 1;
        entry.1 = now;
    }

    /// True if this token, or another one derived from the same original token, has exceeded the computation limits
    /// too often: none of its rules run again until the suspension ends.
    pub fn suspended(&self, token: &str, now: std::time::Instant) -> bool {
        let Some(origin) = self.origin(token) else {
            return false;
        };
        let heavy = crate::ops::locked(&self.heavy, "heavy tokens");
        heavy.get(&origin).is_some_and(|(count, since)| {
            *count >= HEAVY_MAX && now.saturating_duration_since(*since) < HEAVY_TIME
        })
    }

    /// Reads again the list of revoked tokens held by the source, if the last read is older than `every`.
    /// `read` fetches it. If it fails, the previous list is kept: a revoked token stays revoked.
    /// A token can thus be revoked without restarting the bridge, within `every` at most.
    /// Until a read has succeeded, and once the held list is too old (`list_current`), the interval is `UNREAD_RETRY`
    /// and the read happens under the lock.
    pub fn refresh(
        &self,
        read: impl FnOnce() -> Option<Vec<String>>,
        now: std::time::Instant,
        every: std::time::Duration,
    ) {
        {
            let mut live = crate::ops::locked(&self.live, "list of revoked tokens");
            let current = live.current(now, every);
            let every = if current {
                every
            } else {
                every.min(UNREAD_RETRY)
            };
            if live
                .last
                .is_some_and(|last| now.saturating_duration_since(last) < every)
            {
                return;
            }
            // the time is recorded even if the read fails: a source that is down is not called again on every request
            live.last = Some(now);
            // Until something has been read, or once the held list is too old, the read happens under the lock: token
            // requests arriving meanwhile wait for it, instead of being refused for lack of a current list. It is
            // bounded by the duration `read` gives it.
            if !current {
                // (as below, a list whose read began after this one stays)
                if let Some(list) = read()
                    && !live.kept.is_some_and(|kept| kept > now)
                {
                    live.ids = list
                        .into_iter()
                        .map(|id| id.trim().to_ascii_lowercase())
                        .collect();
                    live.kept = Some(now);
                    live.read = true;
                }
                return;
            }
        }
        // the read happens outside the lock: a slow source does not hold up the other token requests.
        // A slow read (up to the timeout of a call to GreyCat, longer than the refresh interval) can finish after a
        // more recent one: putting the older list back would make a token revoked in between valid again. A list is
        // kept only if its read began after that of the held list.
        if let Some(list) = read() {
            let ids = list
                .into_iter()
                .map(|id| id.trim().to_ascii_lowercase())
                .collect();
            let mut live = crate::ops::locked(&self.live, "list of revoked tokens");
            if live.kept.is_some_and(|kept| kept > now) {
                return;
            }
            live.ids = ids;
            live.kept = Some(now);
            live.read = true;
        }
    }

    /// True once the list of revoked tokens held by the source has been read once. Before the first successful read,
    /// the list is empty: a revoked token would pass until the next refresh (30 s) when GreyCat and the bridge
    /// restart together. The bridge therefore refuses every token while this is false.
    pub fn list_read(&self) -> bool {
        crate::ops::locked(&self.live, "list of revoked tokens").read
    }

    /// True if the held list of revoked tokens has been read, and its read began less than `STALE_INTERVALS` times
    /// `every` before `now`. The bridge refuses every token while this is false.
    pub fn list_current(&self, now: std::time::Instant, every: std::time::Duration) -> bool {
        crate::ops::locked(&self.live, "list of revoked tokens").current(now, every)
    }

    fn read(&self, token: &str) -> Result<Biscuit, String> {
        let biscuit = Biscuit::from_base64(token.trim(), self.root)
            .map_err(|e| format!("unreadable token or wrong signature: {e}"))?;
        let live = crate::ops::locked(&self.live, "list of revoked tokens")
            .ids
            .clone();
        if biscuit
            .revocation_identifiers()
            .iter()
            .map(|id| hex(id))
            .any(|id| self.revoked.contains(&id) || live.contains(&id))
        {
            return Err("token revoked".into());
        }
        Ok(biscuit)
    }

    /// Checks a token for a request. Returns what the token allows, or the reason for the refusal.
    pub fn check(&self, token: &str, context: &Context) -> Result<Grant, Refusal> {
        let biscuit = self.read(token).map_err(Refusal::Invalid)?;
        let failed =
            |e: biscuit_auth::error::Token| Refusal::Invalid(format!("token refused: {e}"));
        let text = |value: &str| -> biscuit_auth::builder::Term { value.into() };
        let mut builder = AuthorizerBuilder::new()
            .fact(format!("time({})", crate::ops::iso(context.now)).as_str())
            .map_err(failed)?
            .code_with_params(
                r#"operation({operation}); point({point}); architecture({architecture}); method({method}); client({client});
                   allow if right({operation});
                   allow if operation("read"), right("write");
                   deny if true;"#,
                [
                    ("operation".to_owned(), text(&context.operation)),
                    ("point".to_owned(), text(&context.point)),
                    ("architecture".to_owned(), text(&context.architecture)),
                    ("method".to_owned(), text(&context.method)),
                    ("client".to_owned(), text(&context.client)),
                ]
                .into(),
                Default::default(),
            )
            .map_err(failed)?;
        let mut say = |name: &str, value: &str| -> Result<(), Refusal> {
            let taken = std::mem::replace(&mut builder, AuthorizerBuilder::new());
            builder = taken
                .code_with_params(
                    format!("{name}({{v}});"),
                    [("v".to_owned(), text(value))].into(),
                    Default::default(),
                )
                .map_err(failed)?;
            Ok(())
        };
        if let Some(form) = &context.form {
            say("form", form)?;
        }
        if let Some(target) = &context.target {
            say("target_graph", target)?;
        }
        for target in &context.more_targets {
            say("target_graph", target)?;
        }
        for update in &context.updates {
            say("update", update)?;
        }
        for feature in &context.features {
            say("function", feature)?;
        }
        // the database's name: a fact from the bridge, which every block's checks see, and which no added block can
        // supply to another block's check
        if let Some(name) = &self.instance {
            say("instance", name)?;
        }
        let mut authorizer = builder
            .set_limits(run_limits())
            .build(&biscuit)
            .map_err(failed)?;
        authorizer.authorize().map_err(|e| match e {
            biscuit_auth::error::Token::FailedLogic(_) => Refusal::Forbidden(format!(
                "this token does not allow this request ({} on {})",
                context.operation, context.point
            )),
            other => failed(other),
        })?;
        // the rights: from the issuer's block only
        let mut granted = |rule: &str| -> Result<Vec<(String,)>, Refusal> {
            authorizer.query(rule).map_err(failed)
        };
        let users = granted("data($v) <- user($v)")?;
        // an IRI written by hand with its angle brackets stands for the same IRI as without them: `bare`
        let read = unbracketed(granted("data($v) <- read_graph($v)")?);
        let write = unbracketed(granted("data($v) <- write_graph($v)")?);
        let only = unbracketed(granted("data($v) <- predicate($v)")?);
        // The restrictions: from every block. `closed_graph("<http://example.org/a>")` or `hidden_predicate(…)` may also be written by hand with
        // angle brackets: the brackets are removed. A value that is not a full IRI would restrict nothing: the token
        // is refused, with the reason.
        let restriction =
            |facts: Vec<(String,)>, graph: bool, name: &str| -> Result<Vec<(String,)>, Refusal> {
                facts
                    .into_iter()
                    .map(|(value,)| {
                        checked(&value, graph)
                            .map(|address| (address.to_owned(),))
                            .map_err(|why| {
                                Refusal::Invalid(format!(
                                    "token refused: a {name}(…) restriction is badly written: {why}"
                                ))
                            })
                    })
                    .collect()
            };
        let closed = restriction(
            authorizer
                .query_all("data($v) <- closed_graph($v)")
                .map_err(failed)?,
            true,
            "closed_graph",
        )?;
        let hidden = restriction(
            authorizer
                .query_all("data($v) <- hidden_predicate($v)")
                .map_err(failed)?,
            false,
            "hidden_predicate",
        )?;
        let lowered: Vec<(String, i64)> = authorizer
            .query_all("data($n, $v) <- limit($n, $v)")
            .map_err(failed)?;
        let mut limits = BTreeMap::new();
        for (name, value) in lowered {
            // the rate is read from the issuer's block only, below
            if name == "requests_per_minute" {
                continue;
            }
            let value = limit_value(&name, value).map_err(Refusal::Invalid)?;
            let held = limits.entry(name).or_insert(value);
            *held = (*held).min(value);
        }
        let issued: Vec<(i64,)> = authorizer
            .query("data($v) <- limit(\"requests_per_minute\", $v)")
            .map_err(failed)?;
        let rates = issued
            .into_iter()
            .map(|(value,)| limit_value("requests_per_minute", value))
            .collect::<Result<Vec<_>, _>>()
            .map_err(Refusal::Invalid)?;
        if let Some(rate) = rates.into_iter().min() {
            limits.insert("requests_per_minute".to_owned(), rate);
        }
        let list = |facts: Vec<(String,)>| -> Option<Vec<String>> {
            (!facts.is_empty()).then(|| facts.into_iter().map(|(v,)| v).collect())
        };
        let grant = Grant {
            user: users.into_iter().next().map(|(user,)| user),
            write: context.operation == "write",
            read_graphs: list(read),
            write_graphs: list(write),
            closed_graphs: closed.into_iter().map(|(v,)| v).collect(),
            only_predicates: (!only.is_empty()).then(|| bracketed(only)),
            hidden_predicates: bracketed(hidden),
            limits,
        };
        if let Some(target) = context.target.as_deref() {
            let graph = (target != DEFAULT_GRAPH).then_some(target);
            let allowed = if grant.write {
                grant.writes(graph)
            } else {
                grant.reads(graph)
            };
            if !allowed {
                return Err(Refusal::Forbidden(format!(
                    "this token does not open the graph {target}"
                )));
            }
        }
        Ok(grant)
    }

    /// True if the token can be read, its signature is the issuer's and it is not revoked. None of the token's rules
    /// are computed: this check costs only the signature verification, whatever the token.
    pub fn signed(&self, token: &str) -> bool {
        self.read(token).is_ok()
    }

    /// True if this token will never write, judging by the text of its issuer's block: no rule runs. The only right
    /// this block grants or computes is `right("read")`, the form the bridge's command writes. When in doubt,
    /// false: the token is judged by the request handling. Text slipped into the token can only add `right(`, and so
    /// make this false. A write presented with such a token is refused without taking the write lock.
    pub fn never_writes(&self, token: &str) -> bool {
        let issued = self
            .read(token)
            .ok()
            .and_then(|biscuit| biscuit.print_block_source(0).ok())
            .unwrap_or_default();
        let reads = issued.matches(r#"right("read")"#).count();
        reads > 0 && issued.matches("right(").count() == reads
    }

    /// The name a token carries, and the rate its issuer set on it (`limit("requests_per_minute", n)`), if it carries
    /// one. `Err`: the reason for the refusal, to return to the holder. `now`: the time, in seconds since 1970.
    ///
    /// This computation reads the token's facts, and so runs its rules: a token crafted for this can make it very
    /// costly in memory. It runs in a separate process, under a ceiling (see `isolate.rs`).
    ///
    /// Two refusals are decided here, at admission, before the request is read:
    /// - a rate set in a block added by a holder;
    /// - a past end date, when it is written the way the bridge's command writes it. Seen only when the request is
    ///   checked, it could be preceded by a refusal of the request's form.
    pub fn identity(&self, token: &str, now: u64) -> Result<(String, Option<u64>), String> {
        let unnamed =
            || "token refused: its name cannot be read within the bridge's limits".to_owned();
        let biscuit = self.read(token)?;
        // Fail fast: a block whose text cannot be read back is refused, otherwise its end date would not be seen
        let sources: Vec<String> = (0..biscuit.block_count())
            .map(|block| {
                biscuit
                    .print_block_source(block)
                    .map_err(|e| format!("token refused: block {block} cannot be read back: {e}"))
            })
            .collect::<Result<_, _>>()?;
        if sources
            .iter()
            .filter_map(|source| until_of(source))
            .any(|until| now >= until)
        {
            return Err(EXPIRED.to_owned());
        }
        let mut authorizer = AuthorizerBuilder::new()
            .set_limits(name_limits())
            .build(&biscuit)
            .map_err(|_| unnamed())?;
        let users: Vec<(String,)> = authorizer
            .query("data($u) <- user($u)")
            .map_err(|_| unnamed())?;
        let user = users
            .into_iter()
            .next()
            .map(|(user,)| user)
            .ok_or_else(unnamed)?;
        let lowest = |rates: &[(i64,)]| -> Result<Option<u64>, String> {
            Ok(rates
                .iter()
                .map(|(value,)| limit_value("requests_per_minute", *value))
                .collect::<Result<Vec<_>, _>>()?
                .into_iter()
                .min())
        };
        let issued: Vec<(i64,)> = authorizer
            .query("data($v) <- limit(\"requests_per_minute\", $v)")
            .map_err(|_| unnamed())?;
        let every: Vec<(i64,)> = authorizer
            .query_all("data($v) <- limit(\"requests_per_minute\", $v)")
            .map_err(|_| unnamed())?;
        // A rate in an added block: written as such in the block's text, or derived by a rule, in which case it
        // appears among the facts of all blocks without being in the issuer's.
        let written = sources
            .iter()
            .skip(1)
            .any(|source| source.contains("requests_per_minute"));
        if written || every.iter().any(|rate| !issued.contains(rate)) {
            return Err(RATE_ADDED.to_owned());
        }
        Ok((user, lowest(&issued)?))
    }
}

/// A new key pair, in hexadecimal: (private, public).
pub fn new_keys() -> (String, String) {
    let pair = KeyPair::new();
    (pair.private().to_bytes_hex(), pair.public().to_bytes_hex())
}

/// The public key of a private key, in hexadecimal.
pub fn public_of(private_key: &str) -> Result<String, String> {
    let private = PrivateKey::from_bytes_hex(private_key.trim(), Algorithm::Ed25519)
        .map_err(|e| format!("unreadable private key: {e}"))?;
    Ok(private.public().to_bytes_hex())
}

/// What the issuer puts in a token.
#[derive(Debug, Clone, Default)]
pub struct Issue {
    pub user: String,
    /// `read` or `write`.
    pub right: String,
    /// End date, in seconds since 1970. `None`: no end.
    pub until: Option<u64>,
    /// The only readable graphs; empty: all of them.
    pub read_graphs: Vec<String>,
    /// The only writable graphs; empty: every readable one.
    pub write_graphs: Vec<String>,
    /// The only visible predicates; empty: all of them.
    pub predicates: Vec<String>,
    /// Hidden predicates.
    pub hidden: Vec<String>,
    /// Limits lower than the bridge's: (name, value).
    pub limits: Vec<(String, u64)>,
    /// Other rules, written in Biscuit's language: `check if …`, `reject if …`.
    pub rules: Vec<String>,
}

/// The names of the limits a token can lower.
pub const LIMITS: [&str; 6] = [
    "duration_seconds",
    "calls",
    "triples",
    "response_mib",
    "memory_mib",
    "requests_per_minute",
];

/// A token written without padding: the library writes it in URL-alphabet base64, ending with one or two `=`.
///
/// A token copied from an address (`%3D`) or cut at its `=` would not be recognised by the refusal of the presented
/// identity (`federation::own_identity`), and would go out to another instance. Without `=`, both copies leave the
/// token intact. Reading accepts both forms: a token issued with its padding stays valid.
fn unpadded(token: String) -> String {
    token.trim_end_matches('=').to_owned()
}

/// The command-line option of a restriction (`token issue`, `token attenuate`).
fn option_of(fact: &str) -> &'static str {
    match fact {
        "read_graph" => "--read-graph",
        "write_graph" => "--write-graph",
        "predicate" => "--predicate",
        "hidden_predicate" => "--hide-predicate",
        _ => "--close-graph",
    }
}

/// `checked`, for the value number `rank` (from 0) of the option of the fact `fact`: the message names the option
/// and the rank, never the value.
fn checked_option<'a>(fact: &str, rank: usize, value: &'a str) -> Result<&'a str, String> {
    checked(
        value,
        matches!(fact, "read_graph" | "write_graph" | "closed_graph"),
    )
    .map_err(|why| format!("{} number {}: {why}", option_of(fact), rank + 1))
}

/// A limit name outside `LIMITS`: refused, naming the rank of the `--limit` option, never the name given.
fn unknown_limit(limits: &[(String, u64)]) -> Result<(), String> {
    match limits
        .iter()
        .position(|(name, _)| !LIMITS.contains(&name.as_str()))
    {
        Some(rank) => Err(format!(
            "--limit number {}: unknown limit. Known limits: {}",
            rank + 1,
            LIMITS.join(", ")
        )),
        None => Ok(()),
    }
}

/// A `--rule` that does not read as Datalog: its rank, never its text, nor the parser's message, which quotes it.
fn unreadable_rule(rank: usize) -> String {
    format!(
        "--rule number {}: unreadable rule, not a Datalog rule or check: check its syntax",
        rank + 1
    )
}

/// Issues a token, signed by the issuer's private key, without padding (`unpadded`).
pub fn issue(private_key: &str, wanted: &Issue) -> Result<String, String> {
    // No message of this command repeats a value it was given: a token given there by mistake would reach the error
    // output. A message names the option, and its rank among the values of that option.
    if wanted.right != "read" && wanted.right != "write" {
        return Err("--right is neither read nor write".into());
    }
    if wanted.user.is_empty() {
        return Err("a token is made for someone: empty name".into());
    }
    unknown_limit(&wanted.limits)?;
    let private = PrivateKey::from_bytes_hex(private_key.trim(), Algorithm::Ed25519)
        .map_err(|e| format!("unreadable private key: {e}"))?;
    let failed = |e: biscuit_auth::error::Token| format!("cannot write the token: {e}");
    let mut builder = Biscuit::builder()
        .code_with_params(
            "user({user}); right({right});",
            [
                ("user".to_owned(), wanted.user.as_str().into()),
                ("right".to_owned(), wanted.right.as_str().into()),
            ]
            .into(),
            Default::default(),
        )
        .map_err(failed)?;
    let lists = [
        ("read_graph", &wanted.read_graphs),
        ("write_graph", &wanted.write_graphs),
        ("predicate", &wanted.predicates),
        ("hidden_predicate", &wanted.hidden),
    ];
    for (name, values) in lists {
        for (rank, value) in values.iter().enumerate() {
            builder = builder
                .code_with_params(
                    format!("{name}({{v}});"),
                    [("v".to_owned(), checked_option(name, rank, value)?.into())].into(),
                    Default::default(),
                )
                .map_err(failed)?;
        }
    }
    for (name, value) in &wanted.limits {
        builder = builder
            .code_with_params(
                format!("limit({{n}}, {value});"),
                [("n".to_owned(), name.as_str().into())].into(),
                Default::default(),
            )
            .map_err(failed)?;
    }
    if let Some(until) = wanted.until {
        builder = builder
            .code(format!(
                "check if time($t), $t < {};",
                crate::ops::iso(until)
            ))
            .map_err(failed)?;
    }
    for (rank, rule) in wanted.rules.iter().enumerate() {
        builder = builder
            .code(format!("{};", rule.trim().trim_end_matches(';')))
            .map_err(|_| unreadable_rule(rank))?;
    }
    builder
        .build(&KeyPair::from(&private))
        .map_err(failed)?
        .to_base64()
        .map(unpadded)
        .map_err(failed)
}

/// What a token's holder adds to it to attenuate it.
#[derive(Debug, Clone, Default)]
pub struct Narrowing {
    pub read_only: bool,
    pub until: Option<u64>,
    /// Graphs to close.
    pub closed: Vec<String>,
    /// Predicates to hide.
    pub hidden: Vec<String>,
    pub limits: Vec<(String, u64)>,
    /// The only databases where the attenuated token is valid: a `check if instance("a") or instance("b")` check.
    /// Empty: every database where the original token is valid.
    pub instances: Vec<String>,
    /// Other rules: `check if …`, `reject if …`.
    pub rules: Vec<String>,
}

/// Attenuates a token, without the issuer's key. The returned token never allows more than the original. It is
/// returned without padding (`unpadded`).
pub fn attenuate(public_key: &str, token: &str, narrowing: &Narrowing) -> Result<String, String> {
    let root = PublicKey::from_bytes_hex(public_key.trim(), Algorithm::Ed25519)
        .map_err(|e| format!("unreadable public key: {e}"))?;
    let failed = |e: biscuit_auth::error::Token| format!("cannot attenuate the token: {e}");
    // only the issuer sets the rate: the bridge would refuse the returned token
    if narrowing
        .limits
        .iter()
        .any(|(name, _)| name == "requests_per_minute")
    {
        return Err(RATE_ADDED.replacen("token refused: ", "", 1).replace(
            "A block added by a holder carries one: remove it.",
            "Attenuating a token cannot set one.",
        ));
    }
    unknown_limit(&narrowing.limits)?;
    let biscuit = Biscuit::from_base64(token.trim(), root).map_err(failed)?;
    let mut block = biscuit_auth::builder::BlockBuilder::new();
    if narrowing.read_only {
        block = block
            .code(r#"check if operation("read");"#)
            .map_err(failed)?;
    }
    if let Some(until) = narrowing.until {
        block = block
            .code(format!(
                "check if time($t), $t < {};",
                crate::ops::iso(until)
            ))
            .map_err(failed)?;
    }
    for (name, values) in [
        ("closed_graph", &narrowing.closed),
        ("hidden_predicate", &narrowing.hidden),
    ] {
        for (rank, value) in values.iter().enumerate() {
            block = block
                .code_with_params(
                    format!("{name}({{v}});"),
                    [("v".to_owned(), checked_option(name, rank, value)?.into())].into(),
                    Default::default(),
                )
                .map_err(failed)?;
        }
    }
    for (name, value) in &narrowing.limits {
        block = block
            .code_with_params(
                format!("limit({{n}}, {value});"),
                [("n".to_owned(), name.as_str().into())].into(),
                Default::default(),
            )
            .map_err(failed)?;
    }
    // several databases: a single check, satisfied by any one of them (two checks would never be satisfied together,
    // since the bridge states only one name). A checked name carries no quote: it is written as is.
    if !narrowing.instances.is_empty() {
        let names = narrowing
            .instances
            .iter()
            .enumerate()
            .map(|(rank, name)| {
                instance_name(name)
                    .map(|name| format!("instance(\"{name}\")"))
                    .map_err(|why| format!("--instance number {}: {why}", rank + 1))
            })
            .collect::<Result<Vec<_>, _>>()?;
        block = block
            .code(format!("check if {};", names.join(" or ")))
            .map_err(failed)?;
    }
    for (rank, rule) in narrowing.rules.iter().enumerate() {
        block = block
            .code(format!("{};", rule.trim().trim_end_matches(';')))
            .map_err(|_| unreadable_rule(rank))?;
    }
    biscuit
        .append(block)
        .map_err(failed)?
        .to_base64()
        .map(unpadded)
        .map_err(failed)
}

/// What `token inspect` says of a block that mentions instances in a form the command does not write.
pub const UNKNOWN_AIM: &str =
    "unrecognised rule on the instance, read it: this token may be valid on other instances";

/// What a token contains, and the identifiers to give to revoke it.
pub fn describe(public_key: &str, token: &str) -> Result<String, String> {
    let root = PublicKey::from_bytes_hex(public_key.trim(), Algorithm::Ed25519)
        .map_err(|e| format!("unreadable public key: {e}"))?;
    let biscuit = Biscuit::from_base64(token.trim(), root)
        .map_err(|e| format!("unreadable token or wrong signature: {e}"))?;
    let ids: Vec<String> = biscuit
        .revocation_identifiers()
        .iter()
        .map(|id| hex(id))
        .collect();
    // the targeted databases, block by block: the token is valid only on a database every one of these blocks allows
    let aimed: Vec<String> = (0..biscuit.block_count())
        .map(|block| {
            biscuit
                .print_block_source(block)
                .map_err(|e| format!("block {block} cannot be read back: {e}"))
                .map(|source| (block, instances_of(&source)))
        })
        .collect::<Result<Vec<_>, _>>()?
        .into_iter()
        .filter_map(|(block, aim)| match aim {
            Aim::Nowhere => None,
            Aim::Only(names) => Some(format!("block {block}: {}", names.join(", "))),
            Aim::Unknown => Some(format!("block {block}: {UNKNOWN_AIM}")),
        })
        .collect();
    let instances = if aimed.is_empty() {
        String::new()
    } else {
        format!(
            "targeted instances (the token is valid only on an instance named by every block; an unrecognised rule may restrict nothing):\n{}\n",
            aimed.join("\n")
        )
    };
    Ok(format!(
        "{biscuit}\n{instances}revocation identifiers, one per block:\n{}\n",
        ids.join("\n")
    ))
}

#[cfg(test)]
mod tests {
    use super::*;

    const NOW: u64 = 1_800_000_000;

    fn setup() -> (String, String, Tokens) {
        let (private, public) = new_keys();
        let tokens = Tokens::new(&public, "").unwrap();
        (private, public, tokens)
    }

    fn reading() -> Context {
        Context {
            operation: "read".into(),
            point: "sparql".into(),
            architecture: "oxigraph".into(),
            method: "GET".into(),
            form: Some("select".into()),
            client: "203.0.113.7".into(),
            now: NOW,
            ..Context::default()
        }
    }

    fn writing() -> Context {
        Context {
            operation: "write".into(),
            method: "POST".into(),
            form: None,
            updates: vec!["insert".into()],
            ..reading()
        }
    }

    fn on_store(method: &str, graph: &str) -> Context {
        let operation = if method == "GET" { "read" } else { "write" };
        Context {
            operation: operation.into(),
            point: "store".into(),
            method: method.into(),
            form: None,
            target: Some(graph.into()),
            ..reading()
        }
    }

    fn simple(user: &str, right: &str) -> Issue {
        Issue {
            user: user.into(),
            right: right.into(),
            ..Issue::default()
        }
    }

    fn forbidden(result: Result<Grant, Refusal>) -> bool {
        matches!(result, Err(Refusal::Forbidden(_)))
    }

    /// A rate added by a holder would have its own bucket, one per value: a sub-holder capped at 5 would get
    /// 5 + 4 + 3 + 2 + 1 requests by lowering it again and again. Only the issuer sets the rate: a token whose added
    /// block carries one is refused, however it is written.
    #[test]
    fn a_rate_is_set_by_the_issuer_only_and_a_token_that_adds_one_is_refused() {
        let (private, public, tokens) = setup();
        let plain = issue(&private, &simple("alice", "read")).unwrap();
        let rated = issue(
            &private,
            &Issue {
                limits: vec![("requests_per_minute".into(), 20)],
                ..simple("alice", "read")
            },
        )
        .unwrap();
        // the issuer's rate is read, and an ordinary restriction does not change it
        assert_eq!(tokens.identity(&plain, 0), Ok(("alice".into(), None)));
        assert_eq!(tokens.identity(&rated, 0), Ok(("alice".into(), Some(20))));
        let narrowed = attenuate(
            &public,
            &rated,
            &Narrowing {
                read_only: true,
                limits: vec![("duration_seconds".into(), 5)],
                ..Narrowing::default()
            },
        )
        .unwrap();
        assert_eq!(
            tokens.identity(&narrowed, 0),
            Ok(("alice".into(), Some(20)))
        );
        // the command refuses to set a rate while attenuating
        let refused = attenuate(
            &public,
            &rated,
            &Narrowing {
                limits: vec![("requests_per_minute".into(), 5)],
                ..Narrowing::default()
            },
        )
        .unwrap_err();
        assert!(
            refused.contains("can only be set by the issuer"),
            "{refused}"
        );
        // written by hand in an added block: as a fact, lower, higher, at zero, or derived by a rule that does not name it
        for rule in [
            r#"limit("requests_per_minute", 5)"#,
            r#"limit("requests_per_minute", 500)"#,
            r#"limit("requests_per_minute", 0)"#,
            r#"limit("requests_per_minute", 20)"#,
            "limit($n, 3) <- limit($n, $v)",
        ] {
            for token in [&plain, &rated] {
                let added = attenuate(
                    &public,
                    token,
                    &Narrowing {
                        rules: vec![rule.into()],
                        ..Narrowing::default()
                    },
                )
                .unwrap();
                // (on a token without a rate, the last rule derives none: nothing to refuse)
                if rule.starts_with("limit($n") && std::ptr::eq(token, &plain) {
                    assert_eq!(tokens.identity(&added, 0), Ok(("alice".into(), None)));
                    continue;
                }
                assert_eq!(
                    tokens.identity(&added, 0),
                    Err(RATE_ADDED.to_owned()),
                    "{rule}"
                );
                // and checking a request never reads an added rate
                assert_eq!(
                    tokens
                        .check(&added, &reading())
                        .ok()
                        .and_then(|grant| grant.limits.get("requests_per_minute").copied()),
                    if std::ptr::eq(token, &rated) {
                        Some(20)
                    } else {
                        None
                    },
                    "{rule}"
                );
            }
        }
    }

    /// A token that never writes is recognised from the text of its issuer's block.
    #[test]
    fn a_token_that_never_writes_is_known_from_the_block_of_its_issuer() {
        let (private, public) = new_keys();
        let tokens = Tokens::new(&public, "").unwrap();
        let reader = issue(&private, &simple("alice", "read")).unwrap();
        let writer = issue(&private, &simple("bob", "write")).unwrap();
        assert!(tokens.never_writes(&reader) && !tokens.never_writes(&writer));
        // attenuated by its holder, a read token stays one; an attenuated write token is still judged by the request handling
        let narrowed = |token: &str| {
            attenuate(
                &public,
                token,
                &Narrowing {
                    read_only: true,
                    rules: vec![r#"note("right(\"read\")")"#.into()],
                    ..Narrowing::default()
                },
            )
            .unwrap()
        };
        assert!(
            tokens.never_writes(&narrowed(&reader)) && !tokens.never_writes(&narrowed(&writer))
        );
        // a right computed by an issuer's rule, or text that looks like a right: when in doubt, false
        for rule in [r#"right($o) <- operation($o)"#, r#"note("right(")"#] {
            let odd = issue(
                &private,
                &Issue {
                    rules: vec![rule.into()],
                    ..simple("carol", "read")
                },
            )
            .unwrap();
            assert!(!tokens.never_writes(&odd), "{rule}");
        }
        // text that imitates the right to read does not hide the right to write
        let imitated = issue(
            &private,
            &Issue {
                rules: vec![r#"note("right(\"read\")")"#.into()],
                ..simple("dan", "write")
            },
        )
        .unwrap();
        assert!(!tokens.never_writes(&imitated));
        // unreadable, or signed by someone else: false
        assert!(
            !tokens.never_writes("not a token")
                && !Tokens::new(&new_keys().1, "")
                    .unwrap()
                    .never_writes(&reader)
        );
    }

    /// An expired token's end date is read at admission, from the text of its blocks, without running any rule.
    #[test]
    fn an_expired_token_is_seen_at_admission() {
        let (private, public, tokens) = setup();
        assert_eq!(seconds_of("1970-01-01T00:00:00Z"), Some(0));
        assert_eq!(seconds_of("2026-11-14T10:04:05Z"), Some(1_794_650_645));
        for seconds in [951_782_400u64, 1_794_650_645, 4_102_444_799] {
            assert_eq!(seconds_of(&crate::ops::iso(seconds)), Some(seconds));
        }
        assert_eq!(
            (seconds_of("tomorrow"), seconds_of("2026-11-14 10:04:05Z")),
            (None, None)
        );
        // an end set by the issuer (--days), then a nearer one set by a holder
        let now = 1_794_650_645;
        let token = issue(
            &private,
            &Issue {
                until: Some(now + 86_400),
                ..simple("alice", "read")
            },
        )
        .unwrap();
        assert!(
            tokens.identity(&token, now).is_ok() && tokens.identity(&token, now + 86_399).is_ok()
        );
        assert_eq!(
            tokens.identity(&token, now + 86_400),
            Err(EXPIRED.to_owned())
        );
        let sooner = attenuate(
            &public,
            &token,
            &Narrowing {
                until: Some(now + 60),
                ..Narrowing::default()
            },
        )
        .unwrap();
        assert!(tokens.identity(&sooner, now + 59).is_ok());
        assert_eq!(tokens.identity(&sooner, now + 60), Err(EXPIRED.to_owned()));
        // written by hand, with another variable and "before or at this instant"
        let by_hand = attenuate(
            &public,
            &token,
            &Narrowing {
                rules: vec![format!(
                    "check if time($when), $when <= {}",
                    crate::ops::iso(now + 10)
                )],
                ..Narrowing::default()
            },
        )
        .unwrap();
        assert!(tokens.identity(&by_hand, now + 10).is_ok());
        assert_eq!(tokens.identity(&by_hand, now + 11), Err(EXPIRED.to_owned()));
        // a condition that is not an end date is not taken for one
        let other = attenuate(
            &public,
            &token,
            &Narrowing {
                rules: vec![format!(
                    "check if time($t), $t > {}",
                    crate::ops::iso(now - 10)
                )],
                ..Narrowing::default()
            },
        )
        .unwrap();
        assert!(tokens.identity(&other, now).is_ok());
    }

    /// A token's number of blocks is read without verifying any signature.
    #[test]
    fn the_blocks_of_a_token_are_counted_without_checking_any_signature() {
        let (private, public, _) = setup();
        let mut token = issue(&private, &simple("alice", "read")).unwrap();
        assert_eq!(blocks(&token), Some(1));
        for _ in 0..BLOCKS_MAX {
            token = attenuate(
                &public,
                &token,
                &Narrowing {
                    read_only: true,
                    ..Narrowing::default()
                },
            )
            .unwrap();
        }
        assert_eq!(blocks(&token), Some(BLOCKS_MAX + 1));
        // a token from another issuer is counted too: nothing is verified; what is not a token is not counted
        let (other_private, _) = new_keys();
        assert_eq!(
            blocks(&issue(&other_private, &simple("eve", "read")).unwrap()),
            Some(1)
        );
        assert_eq!(blocks("not a token"), None);
    }

    /// Issued or attenuated tokens come without `=` padding. A token written with its padding is still read
    /// everywhere, and verified the same way.
    #[test]
    fn tokens_are_issued_without_padding_and_padded_ones_still_work() {
        let (private, public, tokens) = setup();
        let mut seen = Vec::new();
        for user in ["alice", "bob", "carol", "dan", "eve", "frank"] {
            let token = issue(&private, &simple(user, "read")).unwrap();
            let narrowed = attenuate(
                &public,
                &token,
                &Narrowing {
                    read_only: true,
                    ..Narrowing::default()
                },
            )
            .unwrap();
            seen.extend([token, narrowed]);
        }
        for token in seen {
            assert!(!token.contains('='), "{token}");
            let padded = format!("{token}{}", "=".repeat((4 - token.len() % 4) % 4));
            for written in [&token, &padded] {
                assert_eq!(
                    tokens.check(written, &reading()).map(|grant| grant.write),
                    Ok(false)
                );
                assert!(
                    tokens.origin(written).is_some()
                        && blocks(written).is_some()
                        && describe(&public, written).is_ok()
                );
                assert!(
                    !attenuate(&public, written, &Narrowing::default())
                        .unwrap()
                        .contains('=')
                );
            }
            assert_eq!(tokens.origin(&token), tokens.origin(&padded));
        }
    }

    #[test]
    fn a_reading_token_reads_and_does_not_write() {
        let (private, _, tokens) = setup();
        let token = issue(&private, &simple("alice", "read")).unwrap();
        let grant = tokens.check(&token, &reading()).unwrap();
        assert_eq!(grant.user.as_deref(), Some("alice"));
        assert!(!grant.write && !grant.narrows_data());
        assert_eq!(
            tokens.check(&token, &writing()),
            Err(Refusal::Forbidden(
                "this token does not allow this request (write on sparql)".into()
            ))
        );
        assert_eq!(
            tokens.identity(&token, 0).map(|(user, _)| user).as_deref(),
            Ok("alice")
        );
    }

    #[test]
    fn a_writing_token_reads_too() {
        let (private, _, tokens) = setup();
        let token = issue(&private, &simple("bob", "write")).unwrap();
        assert!(tokens.check(&token, &writing()).unwrap().write);
        assert!(!tokens.check(&token, &reading()).unwrap().write);
    }

    #[test]
    fn a_token_ends_at_its_date() {
        let (private, _, tokens) = setup();
        let token = issue(
            &private,
            &Issue {
                until: Some(NOW + 60),
                ..simple("alice", "read")
            },
        )
        .unwrap();
        let at = |seconds: u64| {
            tokens.check(
                &token,
                &Context {
                    now: NOW + seconds,
                    ..reading()
                },
            )
        };
        assert!(at(0).is_ok() && at(59).is_ok());
        assert!(forbidden(at(60)) && forbidden(at(3600)));
    }

    #[test]
    fn a_token_signed_by_someone_else_or_unreadable_is_not_valid() {
        let (_, _, tokens) = setup();
        let (other_private, _) = new_keys();
        let forged = issue(&other_private, &simple("alice", "write")).unwrap();
        assert!(
            matches!(tokens.check(&forged, &reading()), Err(Refusal::Invalid(reason)) if reason.starts_with("unreadable token or wrong signature"))
        );
        assert!(matches!(
            tokens.check("not a token", &reading()),
            Err(Refusal::Invalid(_))
        ));
        assert!(matches!(
            tokens.check("", &reading()),
            Err(Refusal::Invalid(_))
        ));
        assert!(tokens.identity(&forged, 0).is_err());
    }

    #[test]
    fn the_holder_can_narrow_a_token_and_never_widen_it() {
        let (private, public, tokens) = setup();
        let writer = issue(
            &private,
            &Issue {
                until: Some(NOW + 3600),
                ..simple("bob", "write")
            },
        )
        .unwrap();
        // read-only, and for ten minutes
        let narrowed = attenuate(
            &public,
            &writer,
            &Narrowing {
                read_only: true,
                until: Some(NOW + 600),
                ..Narrowing::default()
            },
        )
        .unwrap();
        assert!(tokens.check(&narrowed, &reading()).is_ok());
        assert!(forbidden(tokens.check(&narrowed, &writing())));
        assert!(forbidden(tokens.check(
            &narrowed,
            &Context {
                now: NOW + 700,
                ..reading()
            }
        )));
        // the original token keeps its rights
        assert!(
            tokens
                .check(
                    &writer,
                    &Context {
                        now: NOW + 700,
                        ..writing()
                    }
                )
                .is_ok()
        );
        // an added block that grants itself rights grants nothing: only the issuer's block counts
        let reader = issue(
            &private,
            &Issue {
                read_graphs: vec!["http://example.org/g".into()],
                ..simple("alice", "read")
            },
        )
        .unwrap();
        let widened = attenuate(
            &public,
            &reader,
            &Narrowing {
                rules: vec![
                    r#"right("write")"#.into(),
                    r#"read_graph("http://example.org/secret")"#.into(),
                    r#"write_graph("http://example.org/g")"#.into(),
                ],
                ..Narrowing::default()
            },
        )
        .unwrap();
        assert!(forbidden(tokens.check(&widened, &writing())));
        let grant = tokens.check(&widened, &reading()).unwrap();
        assert_eq!(
            grant.read_graphs,
            Some(vec!["http://example.org/g".to_owned()])
        );
        assert_eq!(grant.write_graphs, None);
        assert!(!grant.reads(Some("http://example.org/secret")));
    }

    #[test]
    fn graphs_are_opened_one_by_one_for_reading_and_for_writing() {
        let (private, _, tokens) = setup();
        let token = issue(
            &private,
            &Issue {
                read_graphs: vec!["http://example.org/public".into(), DEFAULT_GRAPH.into()],
                write_graphs: vec!["http://example.org/draft".into()],
                ..simple("carol", "write")
            },
        )
        .unwrap();
        let grant = tokens.check(&token, &reading()).unwrap();
        assert!(grant.narrows_data());
        // readable: those on the read list, and those it can write
        assert!(
            grant.reads(Some("http://example.org/public"))
                && grant.reads(None)
                && grant.reads(Some("http://example.org/draft"))
        );
        assert!(!grant.reads(Some("http://example.org/other")));
        // writable: only the one on the write list
        assert!(grant.writes(Some("http://example.org/draft")));
        assert!(
            !grant.writes(Some("http://example.org/public"))
                && !grant.writes(None)
                && !grant.writes(Some("http://example.org/other"))
        );
        // on /store, the target graph is checked straight away
        assert!(
            tokens
                .check(&token, &on_store("GET", "http://example.org/public"))
                .is_ok()
        );
        assert!(
            tokens
                .check(&token, &on_store("PUT", "http://example.org/draft"))
                .is_ok()
        );
        assert_eq!(
            tokens.check(&token, &on_store("PUT", "http://example.org/public")),
            Err(Refusal::Forbidden(
                "this token does not open the graph http://example.org/public".into()
            ))
        );
        assert!(forbidden(
            tokens.check(&token, &on_store("GET", "http://example.org/other"))
        ));
        assert!(
            tokens
                .check(&token, &on_store("GET", DEFAULT_GRAPH))
                .is_ok()
        );
        assert!(forbidden(
            tokens.check(&token, &on_store("DELETE", DEFAULT_GRAPH))
        ));
    }

    #[test]
    fn a_token_without_any_list_opens_every_graph() {
        let (private, _, tokens) = setup();
        let grant = tokens
            .check(
                &issue(&private, &simple("bob", "write")).unwrap(),
                &writing(),
            )
            .unwrap();
        assert!(
            grant.reads(Some("http://example.org/x"))
                && grant.writes(Some("http://example.org/x"))
                && grant.reads(None)
                && grant.writes(None)
        );
        // a read list alone: the holder writes only to what it reads
        let limited = tokens
            .check(
                &issue(
                    &private,
                    &Issue {
                        read_graphs: vec!["http://example.org/g".into()],
                        ..simple("bob", "write")
                    },
                )
                .unwrap(),
                &writing(),
            )
            .unwrap();
        assert!(
            limited.writes(Some("http://example.org/g"))
                && !limited.writes(Some("http://example.org/x"))
        );
    }

    #[test]
    fn predicates_are_shown_or_hidden_one_by_one() {
        let (private, public, tokens) = setup();
        let token = issue(
            &private,
            &Issue {
                hidden: vec!["http://example.org/salary".into()],
                ..simple("alice", "read")
            },
        )
        .unwrap();
        let grant = tokens.check(&token, &reading()).unwrap();
        assert!(grant.narrows_data() && grant.hides_predicates());
        assert!(
            grant.shows("<http://example.org/name>") && !grant.shows("<http://example.org/salary>")
        );
        // a list of visible predicates: everything else is hidden
        let only = tokens
            .check(
                &issue(
                    &private,
                    &Issue {
                        predicates: vec!["http://example.org/name".into()],
                        ..simple("alice", "read")
                    },
                )
                .unwrap(),
                &reading(),
            )
            .unwrap();
        assert!(
            only.shows("<http://example.org/name>")
                && !only.shows("<http://example.org/salary>")
                && !only.shows("<http://example.org/age>")
        );
        // the holder hides one more predicate, and closes a graph
        let narrowed = attenuate(
            &public,
            &token,
            &Narrowing {
                hidden: vec!["http://example.org/age".into()],
                closed: vec!["http://example.org/hr".into()],
                ..Narrowing::default()
            },
        )
        .unwrap();
        let grant = tokens.check(&narrowed, &reading()).unwrap();
        assert!(
            !grant.shows("<http://example.org/age>")
                && !grant.shows("<http://example.org/salary>")
                && grant.shows("<http://example.org/name>")
        );
        assert!(
            !grant.reads(Some("http://example.org/hr"))
                && grant.reads(Some("http://example.org/other"))
        );
    }

    /// An IRI written with its angle brackets hides and closes just as it does without them.
    #[test]
    fn an_address_written_with_its_brackets_restricts_all_the_same() {
        let (private, public, tokens) = setup();
        let issued = Issue {
            hidden: vec!["<http://example.org/salary>".into()],
            read_graphs: vec!["<http://example.org/public>".into()],
            ..simple("alice", "read")
        };
        let token = issue(&private, &issued).unwrap();
        let grant = tokens.check(&token, &reading()).unwrap();
        assert!(
            !grant.shows("<http://example.org/salary>") && grant.shows("<http://example.org/name>")
        );
        assert!(
            grant.reads(Some("http://example.org/public"))
                && !grant.reads(Some("http://example.org/hr"))
        );
        let narrowed = attenuate(
            &public,
            &token,
            &Narrowing {
                hidden: vec![" <http://example.org/age> ".into()],
                closed: vec!["<http://example.org/public>".into()],
                ..Narrowing::default()
            },
        )
        .unwrap();
        let grant = tokens.check(&narrowed, &reading()).unwrap();
        assert!(
            !grant.shows("<http://example.org/age>")
                && !grant.reads(Some("http://example.org/public"))
        );
    }

    /// A badly written restriction is refused: accepted, it would restrict nothing.
    #[test]
    fn a_restriction_that_is_not_a_whole_address_is_refused() {
        let (private, public, _) = setup();
        let token = issue(&private, &simple("alice", "read")).unwrap();
        for wrong in [
            "e:salary",
            "salary",
            "< http://example.org/salary >",
            "http://example.org/un salary",
            "http://example.org/a\"b",
            "",
            "dbo:birthPlace",
        ] {
            let refused = issue(
                &private,
                &Issue {
                    hidden: vec![wrong.into()],
                    ..simple("alice", "read")
                },
            );
            assert!(
                refused.is_err_and(|message| message.contains("full IRI")),
                "{wrong}"
            );
            assert!(
                attenuate(
                    &public,
                    &token,
                    &Narrowing {
                        closed: vec![wrong.into()],
                        ..Narrowing::default()
                    }
                )
                .is_err(),
                "{wrong}"
            );
        }
        // a full IRI passes, with or without angle brackets, and `default` names the default graph
        for right in [
            "http://example.org/salary",
            "<https://example.org/a#b>",
            "urn:graph:hr",
        ] {
            assert!(
                issue(
                    &private,
                    &Issue {
                        hidden: vec![right.into()],
                        ..simple("alice", "read")
                    }
                )
                .is_ok(),
                "{right}"
            );
        }
        assert!(
            issue(
                &private,
                &Issue {
                    read_graphs: vec!["default".into()],
                    ..simple("alice", "read")
                }
            )
            .is_ok()
        );
        // `default` is not a predicate
        assert!(
            issue(
                &private,
                &Issue {
                    hidden: vec!["default".into()],
                    ..simple("alice", "read")
                }
            )
            .is_err()
        );
    }

    /// `reject if target_graph(…)` sees every graph the request writes, not only the one in its address.
    #[test]
    fn a_rule_on_the_target_graph_sees_every_graph_the_request_writes() {
        let (private, _, tokens) = setup();
        let token = issue(
            &private,
            &Issue {
                rules: vec![r#"reject if target_graph("http://example.org/hr")"#.into()],
                ..simple("alice", "write")
            },
        )
        .unwrap();
        assert!(tokens.check(&token, &writing()).is_ok());
        let named = Context {
            more_targets: vec![
                "http://example.org/other".into(),
                "http://example.org/hr".into(),
            ],
            ..writing()
        };
        assert!(forbidden(tokens.check(&token, &named)));
        assert!(
            tokens
                .check(
                    &token,
                    &Context {
                        more_targets: vec!["http://example.org/other".into()],
                        ..writing()
                    }
                )
                .is_ok()
        );
    }

    #[test]
    fn a_token_lowers_the_limits_of_the_bridge_never_raises_them() {
        let (private, public, tokens) = setup();
        let token = issue(
            &private,
            &Issue {
                limits: vec![("duration_seconds".into(), 30), ("triples".into(), 1000)],
                ..simple("alice", "read")
            },
        )
        .unwrap();
        let grant = tokens.check(&token, &reading()).unwrap();
        assert_eq!(grant.limit("duration_seconds", 300), 30);
        assert_eq!(grant.limit("triples", 500), 500);
        assert_eq!(grant.limit("calls", 200), 200);
        // a bridge limit switched off (0): the token's applies
        assert_eq!(grant.limit("duration_seconds", 0), 30);
        // the holder lowers it further; a value higher than the issuer's does not count
        let narrowed = attenuate(
            &public,
            &token,
            &Narrowing {
                limits: vec![("duration_seconds".into(), 5), ("triples".into(), 9999)],
                ..Narrowing::default()
            },
        )
        .unwrap();
        let grant = tokens.check(&narrowed, &reading()).unwrap();
        assert_eq!(
            (
                grant.limit("duration_seconds", 300),
                grant.limit("triples", 50_000)
            ),
            (5, 1000)
        );
        assert!(
            issue(
                &private,
                &Issue {
                    limits: vec![("speed".into(), 1)],
                    ..simple("alice", "read")
                }
            )
            .unwrap_err()
            .starts_with("--limit number 1: unknown limit")
        );
    }

    #[test]
    fn a_token_can_test_everything_the_bridge_says_of_the_request() {
        let (private, public, tokens) = setup();
        let writer = issue(&private, &simple("bob", "write")).unwrap();
        let with = |rule: &str| {
            attenuate(
                &public,
                &writer,
                &Narrowing {
                    rules: vec![rule.into()],
                    ..Narrowing::default()
                },
            )
            .unwrap()
        };
        // the form of the query
        let selects = with(r#"check if form("select")"#);
        assert!(tokens.check(&selects, &reading()).is_ok());
        assert!(forbidden(tokens.check(
            &selects,
            &Context {
                form: Some("construct".into()),
                ..reading()
            }
        )));
        assert!(forbidden(tokens.check(&selects, &writing())));
        // the kind of update: inserting yes, dropping a graph no
        let no_drop = with(r#"reject if update("drop")"#);
        assert!(tokens.check(&no_drop, &writing()).is_ok());
        assert!(forbidden(tokens.check(
            &no_drop,
            &Context {
                updates: vec!["insert".into(), "drop".into()],
                ..writing()
            }
        )));
        // the architecture, the endpoint, the method, the client's address
        assert!(forbidden(tokens.check(
            &with(r#"check if architecture("greycat")"#),
            &reading()
        )));
        assert!(
            tokens
                .check(
                    &with(r#"check if architecture("oxigraph"), point("sparql"), method("GET")"#),
                    &reading()
                )
                .is_ok()
        );
        assert!(
            tokens
                .check(&with(r#"check if client("203.0.113.7")"#), &reading())
                .is_ok()
        );
        assert!(forbidden(
            tokens.check(&with(r#"check if client("198.51.100.1")"#), &reading())
        ));
        // a bridge function
        let no_words = with(r#"reject if function("words")"#);
        assert!(tokens.check(&no_words, &reading()).is_ok());
        assert!(forbidden(tokens.check(
            &no_words,
            &Context {
                features: vec!["words".into()],
                ..reading()
            }
        )));
        // a /store graph
        let bound = with(r#"check if point("store"), target_graph("http://example.org/g")"#);
        assert!(
            tokens
                .check(&bound, &on_store("PUT", "http://example.org/g"))
                .is_ok()
        );
        assert!(forbidden(
            tokens.check(&bound, &on_store("PUT", "http://example.org/h"))
        ));
        // an upload that creates a new graph ("?") does not get past a token bound to one graph
        assert!(forbidden(tokens.check(
            &bound,
            &Context {
                target: None,
                more_targets: vec!["?".into()],
                method: "POST".into(),
                ..on_store("POST", "http://example.org/g")
            }
        )));
        assert!(forbidden(tokens.check(&bound, &reading())));
        // a rule the language cannot parse is refused when the token is written, by its rank
        assert!(
            attenuate(
                &public,
                &writer,
                &Narrowing {
                    rules: vec!["this is not a rule".into()],
                    ..Narrowing::default()
                }
            )
            .unwrap_err()
            .starts_with("--rule number 1: unreadable rule")
        );
    }

    #[test]
    fn a_revoked_token_is_refused_with_those_drawn_from_it() {
        let (private, public, _) = setup();
        let token = issue(&private, &simple("alice", "read")).unwrap();
        let other = issue(&private, &simple("bob", "read")).unwrap();
        let description = describe(&public, &token).unwrap();
        let id = description.lines().last().unwrap().to_owned();
        assert_eq!(id.len(), 128);
        let tokens = Tokens::new(&public, &format!("  {}\n", id.to_ascii_uppercase())).unwrap();
        assert_eq!(
            tokens.check(&token, &reading()),
            Err(Refusal::Invalid("token revoked".into()))
        );
        assert!(tokens.check(&other, &reading()).is_ok());
        let narrowed = attenuate(
            &public,
            &token,
            &Narrowing {
                read_only: true,
                ..Narrowing::default()
            },
        )
        .unwrap();
        assert_eq!(
            tokens.check(&narrowed, &reading()),
            Err(Refusal::Invalid("token revoked".into()))
        );
    }

    /// Fail fast: a panic during the first read of the list (made under its lock) poisons the lock. Read as an empty
    /// list (`unwrap_or_default`), it would let the revoked token pass. The lock is recovered with the list it holds,
    /// and refreshing carries on.
    #[test]
    fn a_revoked_token_stays_refused_after_a_panic_with_the_list_held() {
        use std::time::{Duration, Instant};
        let (private, public, tokens) = setup();
        let token = issue(&private, &simple("alice", "read")).unwrap();
        let id = describe(&public, &token)
            .unwrap()
            .lines()
            .last()
            .unwrap()
            .to_owned();
        let (start, every) = (Instant::now(), Duration::from_secs(30));
        tokens.refresh(|| Some(vec![id.clone()]), start, every);
        assert_eq!(
            tokens.check(&token, &reading()),
            Err(Refusal::Invalid("token revoked".into()))
        );
        std::thread::scope(|scope| {
            let _ = scope
                .spawn(|| {
                    let _held = tokens.live.lock();
                    panic!("test panic, list held");
                })
                .join();
        });
        assert!(tokens.live.is_poisoned());
        assert!(tokens.list_read());
        assert_eq!(
            tokens.check(&token, &reading()),
            Err(Refusal::Invalid("token revoked".into()))
        );
        assert!(!tokens.signed(&token));
        // the next refresh goes through as well
        tokens.refresh(|| Some(Vec::new()), start + Duration::from_secs(31), every);
        assert!(tokens.check(&token, &reading()).is_ok());
    }

    /// A slow refresh of the list that finishes after a more recent one does not put the older list back. Here, during
    /// the read that began first, a second one begins later, reads the token revoked meanwhile and finishes first; the
    /// first then finishes with the older list. The token stays revoked.
    #[test]
    fn a_slow_reading_of_the_list_never_puts_back_an_older_one() {
        use std::time::{Duration, Instant};
        let (private, public, tokens) = setup();
        let token = issue(&private, &simple("alice", "read")).unwrap();
        let id = describe(&public, &token)
            .unwrap()
            .lines()
            .last()
            .unwrap()
            .to_owned();
        let (start, every) = (Instant::now(), Duration::from_secs(30));
        tokens.refresh(|| Some(Vec::new()), start, every);
        assert!(tokens.check(&token, &reading()).is_ok());
        tokens.refresh(
            || {
                tokens.refresh(
                    || Some(vec![id.clone()]),
                    start + Duration::from_secs(61),
                    every,
                );
                assert!(tokens.check(&token, &reading()).is_err());
                Some(Vec::new())
            },
            start + Duration::from_secs(31),
            every,
        );
        assert_eq!(
            tokens.check(&token, &reading()),
            Err(Refusal::Invalid("token revoked".into()))
        );
        // the next, more recent refresh is kept as always
        tokens.refresh(|| Some(Vec::new()), start + Duration::from_secs(92), every);
        assert!(tokens.check(&token, &reading()).is_ok());
    }

    /// Fail fast: a negative limit set in a token does not count as 1 silently. The token is refused, with the reason,
    /// both when a request is checked and when its name is read.
    #[test]
    fn a_token_with_a_negative_limit_is_refused_with_the_reason() {
        let (private, _, tokens) = setup();
        let low = issue(
            &private,
            &Issue {
                rules: vec!["limit(\"calls\", -3)".into()],
                ..simple("alice", "read")
            },
        )
        .unwrap();
        assert_eq!(
            tokens.check(&low, &reading()),
            Err(Refusal::Invalid(
                "token refused: the limit calls is -3, a limit is a positive number".into()
            ))
        );
        let rate = issue(
            &private,
            &Issue {
                rules: vec!["limit(\"requests_per_minute\", -1)".into()],
                ..simple("alice", "read")
            },
        )
        .unwrap();
        assert!(
            matches!(tokens.check(&rate, &reading()), Err(Refusal::Invalid(why)) if why.contains("requests_per_minute is -1"))
        );
        assert!(
            tokens
                .identity(&rate, NOW)
                .unwrap_err()
                .contains("requests_per_minute is -1")
        );
        // zero always counts as 1: never "no limit"
        let zero = issue(
            &private,
            &Issue {
                limits: vec![("calls".into(), 0)],
                ..simple("alice", "read")
            },
        )
        .unwrap();
        assert_eq!(tokens.check(&zero, &reading()).unwrap().limits["calls"], 1);
    }

    #[test]
    fn a_token_is_taken_back_without_restarting_and_stays_so_when_the_list_cannot_be_read() {
        use std::time::{Duration, Instant};
        let (private, public, tokens) = setup();
        let token = issue(&private, &simple("alice", "read")).unwrap();
        let id = describe(&public, &token)
            .unwrap()
            .lines()
            .last()
            .unwrap()
            .to_owned();
        let (start, every) = (Instant::now(), Duration::from_secs(30));
        // the list is empty: the token passes
        tokens.refresh(|| Some(Vec::new()), start, every);
        assert!(tokens.check(&token, &reading()).is_ok());
        // revoked in the source: not read again before the interval, then refused
        let revoked = || Some(vec![format!(" {} ", id.to_ascii_uppercase())]);
        tokens.refresh(revoked, start + Duration::from_secs(10), every);
        assert!(tokens.check(&token, &reading()).is_ok());
        tokens.refresh(revoked, start + Duration::from_secs(31), every);
        assert_eq!(
            tokens.check(&token, &reading()),
            Err(Refusal::Invalid("token revoked".into()))
        );
        // the source no longer answers: the token stays revoked, and the source is not called again before the next interval
        tokens.refresh(|| None, start + Duration::from_secs(70), every);
        assert!(tokens.check(&token, &reading()).is_err());
        let mut asked = false;
        tokens.refresh(
            || {
                asked = true;
                None
            },
            start + Duration::from_secs(80),
            every,
        );
        assert!(!asked);
        // reinstated: it passes again
        tokens.refresh(|| Some(Vec::new()), start + Duration::from_secs(120), every);
        assert!(tokens.check(&token, &reading()).is_ok());
        // a copy of the verifier shares the same list: every bridge thread sees the revocation
        let copy = tokens.clone();
        copy.refresh(revoked, start + Duration::from_secs(200), every);
        assert!(tokens.check(&token, &reading()).is_err());
    }

    /// The verifier of a named database, for a given public key.
    fn named(public: &str, name: &str) -> Tokens {
        Tokens::new(public, "").unwrap().on_instance(name).unwrap()
    }

    /// A token limited to one database by its issuer is accepted there, and refused by another one and by a bridge
    /// without a name.
    #[test]
    fn a_token_aimed_at_one_instance_is_accepted_there_only() {
        let (private, public) = new_keys();
        let token = issue(
            &private,
            &Issue {
                rules: vec![r#"check if instance("triplestore-b")"#.into()],
                ..simple("alice", "read")
            },
        )
        .unwrap();
        assert!(
            named(&public, "triplestore-b")
                .check(&token, &reading())
                .is_ok()
        );
        assert!(forbidden(
            named(&public, "triplestore-a").check(&token, &reading())
        ));
        // a bridge without a name does not state the fact: the token does not pass there
        assert!(forbidden(
            Tokens::new(&public, "").unwrap().check(&token, &reading())
        ));
        // a token without an instance check passes everywhere, named or not
        let plain = issue(&private, &simple("alice", "read")).unwrap();
        for tokens in [
            named(&public, "triplestore-a"),
            named(&public, "triplestore-b"),
            Tokens::new(&public, "").unwrap(),
        ] {
            assert!(tokens.check(&plain, &reading()).is_ok());
        }
    }

    /// The holder attenuates a token valid everywhere, alone and without the private key: it is then admitted only on
    /// the targeted database, and a later holder can only narrow it further.
    #[test]
    fn the_holder_aims_a_token_at_one_instance_without_the_private_key() {
        let (private, public) = new_keys();
        let token = issue(&private, &simple("alice", "write")).unwrap();
        let (a, b, c) = (
            named(&public, "triplestore-a"),
            named(&public, "triplestore-b"),
            named(&public, "triplestore-c"),
        );
        let for_b = attenuate(
            &public,
            &token,
            &Narrowing {
                instances: vec!["triplestore-b".into()],
                ..Narrowing::default()
            },
        )
        .unwrap();
        assert!(b.check(&for_b, &reading()).is_ok() && b.check(&for_b, &writing()).is_ok());
        for elsewhere in [&a, &c] {
            assert!(
                forbidden(elsewhere.check(&for_b, &reading()))
                    && forbidden(elsewhere.check(&for_b, &writing()))
            );
        }
        assert!(forbidden(
            Tokens::new(&public, "").unwrap().check(&for_b, &reading())
        ));
        // several databases: either one
        let for_a_or_b = attenuate(
            &public,
            &token,
            &Narrowing {
                instances: vec!["triplestore-a".into(), "triplestore-b".into()],
                ..Narrowing::default()
            },
        )
        .unwrap();
        assert!(
            a.check(&for_a_or_b, &reading()).is_ok() && b.check(&for_a_or_b, &reading()).is_ok()
        );
        assert!(forbidden(c.check(&for_a_or_b, &reading())));
        // narrowed again to A: no database accepts it any more, B included
        let then_a = attenuate(
            &public,
            &for_b,
            &Narrowing {
                instances: vec!["triplestore-a".into()],
                ..Narrowing::default()
            },
        )
        .unwrap();
        for tokens in [&a, &b, &c] {
            assert!(forbidden(tokens.check(&then_a, &reading())));
        }
        // reading the token shows the targeted instances, block by block; a token without an instance check shows none
        let described = describe(&public, &then_a).unwrap();
        assert!(
            described.contains("targeted instances")
                && described.contains("block 1: triplestore-b")
                && described.contains("block 2: triplestore-a"),
            "{described}"
        );
        assert!(
            describe(&public, &for_a_or_b)
                .unwrap()
                .contains("block 1: triplestore-a, triplestore-b")
        );
        assert!(
            !describe(&public, &token)
                .unwrap()
                .contains("targeted instances")
        );
        assert_eq!(described.lines().last().unwrap().len(), 128);
    }

    /// A block added by a holder cannot forge the `instance(…)` fact to satisfy another block's check: not as a fact,
    /// not through a rule, not by declaring trust in the previous blocks.
    #[test]
    fn a_block_added_by_a_holder_cannot_forge_the_instance() {
        let (private, public) = new_keys();
        let a = named(&public, "triplestore-a");
        let by_issuer = issue(
            &private,
            &Issue {
                rules: vec![r#"check if instance("triplestore-b")"#.into()],
                ..simple("alice", "read")
            },
        )
        .unwrap();
        let by_holder = attenuate(
            &public,
            &issue(&private, &simple("alice", "read")).unwrap(),
            &Narrowing {
                instances: vec!["triplestore-b".into()],
                ..Narrowing::default()
            },
        )
        .unwrap();
        let forgeries = [
            r#"instance("triplestore-b")"#,
            r#"instance("triplestore-b") <- operation($o)"#,
            r#"instance("triplestore-b") <- client($c)"#,
            r#"instance("triplestore-b") <- operation($o) trusting previous"#,
        ];
        for restricted in [&by_issuer, &by_holder] {
            assert!(
                named(&public, "triplestore-b")
                    .check(restricted, &reading())
                    .is_ok()
            );
            for forged in forgeries {
                // each attempt is written: the test cannot pass for lack of trying anything
                let added = attenuate(
                    &public,
                    restricted,
                    &Narrowing {
                        rules: vec![forged.into()],
                        ..Narrowing::default()
                    },
                )
                .map_err(|e| format!("{forged} {e}"))
                .unwrap();
                assert!(forbidden(a.check(&added, &reading())), "{forged}");
                // and the forged fact is not read as a targeted instance: only the original check is
                assert_eq!(
                    describe(&public, &added)
                        .unwrap()
                        .matches(": triplestore-b\n")
                        .count(),
                    1,
                    "{forged}"
                );
            }
        }
        // the fact forged in the same block as the check: the holder fools only itself, since the original token
        // already passed everywhere. It stays refused where a previous block limited it.
        let self_fooled = attenuate(
            &public,
            &by_holder,
            &Narrowing {
                instances: vec!["triplestore-a".into()],
                rules: vec![r#"instance("triplestore-a")"#.into()],
                ..Narrowing::default()
            },
        )
        .unwrap();
        assert!(forbidden(a.check(&self_fooled, &reading())));
        // counter-check: the forged fact does satisfy its own block's check. Block scoping, not a mistake in how the
        // attempts are written, is what stops it from serving elsewhere.
        let plain = issue(&private, &simple("alice", "read")).unwrap();
        let own_block = attenuate(
            &public,
            &plain,
            &Narrowing {
                instances: vec!["triplestore-z".into()],
                rules: vec![r#"instance("triplestore-z")"#.into()],
                ..Narrowing::default()
            },
        )
        .unwrap();
        assert!(a.check(&own_block, &reading()).is_ok());
    }

    /// An instance name has a strict form: the bridge, the command and the token write it the same way.
    #[test]
    fn an_instance_name_has_a_strict_form() {
        for right in [
            "triplestore-a",
            "a",
            "base.example.org",
            "b2",
            &"x".repeat(64),
        ] {
            assert_eq!(instance_name(right), Ok(right));
        }
        for wrong in [
            "",
            "Triplestore-A",
            "triplestore_a",
            "base a",
            "a\"); right(\"write",
            "bäse",
            &"x".repeat(65),
            " a",
        ] {
            assert!(
                instance_name(wrong)
                    .is_err_and(|message| message.contains("is not an instance name")),
                "{wrong}"
            );
            assert!(
                Tokens::new(&new_keys().1, "")
                    .unwrap()
                    .on_instance(wrong)
                    .is_err(),
                "{wrong}"
            );
            let (private, public) = new_keys();
            let token = issue(&private, &simple("alice", "read")).unwrap();
            assert!(
                attenuate(
                    &public,
                    &token,
                    &Narrowing {
                        instances: vec![wrong.into()],
                        ..Narrowing::default()
                    }
                )
                .is_err(),
                "{wrong}"
            );
        }
    }

    /// Before the first successful read of the list held by the source, the list is empty: a revoked token would pass
    /// until the next refresh (30 s). The read is retried every second, and `list_read` stays false until one has
    /// succeeded: the bridge then refuses every token (503).
    #[test]
    fn no_token_passes_before_the_list_of_the_source_was_read_once() {
        use std::time::{Duration, Instant};
        let (private, public, tokens) = setup();
        let token = issue(&private, &simple("mallory", "read")).unwrap();
        let id = describe(&public, &token)
            .unwrap()
            .lines()
            .last()
            .unwrap()
            .to_owned();
        let (start, every) = (Instant::now(), Duration::from_secs(30));
        assert!(!tokens.list_read());
        // the source does not answer at start-up: still nothing read
        tokens.refresh(|| None, start, every);
        assert!(!tokens.list_read());
        // retried after one second, not before, and not after 30 s
        let mut asked = false;
        tokens.refresh(
            || {
                asked = true;
                None
            },
            start + Duration::from_millis(500),
            every,
        );
        assert!(!asked && !tokens.list_read());
        tokens.refresh(
            || Some(vec![id.clone()]),
            start + Duration::from_secs(1),
            every,
        );
        assert!(tokens.list_read());
        assert_eq!(
            tokens.check(&token, &reading()),
            Err(Refusal::Invalid("token revoked".into()))
        );
        // once read, refreshing goes back to its interval, and an outage keeps the list: nothing becomes "unread" again
        let mut asked = false;
        tokens.refresh(
            || {
                asked = true;
                None
            },
            start + Duration::from_secs(5),
            every,
        );
        assert!(!asked);
        tokens.refresh(|| None, start + Duration::from_secs(40), every);
        assert!(tokens.list_read() && tokens.check(&token, &reading()).is_err());
        // a copy of the verifier shares the state: every bridge thread sees it
        assert!(tokens.clone().list_read());
    }

    /// After a first successful read, failed rereads do not keep the held list for ever: a holder who kept GreyCat
    /// busy beyond the read's timeout would keep a token revoked meanwhile usable. The held list lasts
    /// `STALE_INTERVALS` refresh intervals after the start of its last successful read: beyond that, `list_current` is
    /// false (the bridge refuses every token, 503) and the read is retried every second, until one succeeds.
    #[test]
    fn a_list_that_cannot_be_read_again_for_too_long_admits_no_token() {
        use std::time::{Duration, Instant};
        let (_, _, tokens) = setup();
        let (start, every) = (Instant::now(), Duration::from_secs(30));
        let age = every * STALE_INTERVALS;
        tokens.refresh(|| Some(Vec::new()), start, every);
        assert!(tokens.list_current(start, every));
        // every reread fails: the list is kept, and stays current up to its maximum age
        tokens.refresh(|| None, start + every, every);
        tokens.refresh(|| None, start + every * 2, every);
        assert!(tokens.list_current(start + age - Duration::from_millis(1), every));
        tokens.refresh(|| None, start + age, every);
        assert!(tokens.list_read());
        assert!(!tokens.list_current(start + age, every));
        // beyond that age, the read is retried after one second, not after a whole interval
        let mut asked = false;
        tokens.refresh(
            || {
                asked = true;
                None
            },
            start + age + Duration::from_millis(500),
            every,
        );
        assert!(!asked);
        let late = start + age + Duration::from_secs(1);
        tokens.refresh(|| Some(Vec::new()), late, every);
        assert!(tokens.list_current(late, every));
        assert!(!tokens.list_current(late + age, every));
    }

    /// A `BRIDGE_BISCUIT_REVOKED_IDS` identifier that is truncated, quoted or stuck to another by a tab would revoke
    /// nothing: it stops the start-up.
    #[test]
    fn a_malformed_identifier_of_the_setting_is_refused() {
        let (private, public, _) = setup();
        let token = issue(&private, &simple("mallory", "read")).unwrap();
        let other = issue(&private, &simple("bob", "read")).unwrap();
        let id = describe(&public, &token)
            .unwrap()
            .lines()
            .last()
            .unwrap()
            .to_owned();
        let id2 = describe(&public, &other)
            .unwrap()
            .lines()
            .last()
            .unwrap()
            .to_owned();
        // separated by a tab, a comma, a semicolon, line breaks: both are revoked
        for list in [
            format!("{id}\t{id2}"),
            format!("{id},{id2}"),
            format!(" {};\r\n{id2}\n", id.to_ascii_uppercase()),
        ] {
            let tokens = Tokens::new(&public, &list).unwrap();
            assert!(
                tokens.check(&token, &reading()).is_err()
                    && tokens.check(&other, &reading()).is_err(),
                "{list:?}"
            );
        }
        // truncated, quoted, too long, not hexadecimal: refused, with the setting's name and the reason
        for wrong in [
            id[..64].to_owned(),
            id[..16].to_owned(),
            format!("\"{id}\""),
            format!("{id}0"),
            format!("{}zz", &id[..126]),
        ] {
            let refused = Tokens::new(&public, &wrong)
                .err()
                .unwrap_or_else(|| panic!("accepted: {wrong}"));
            assert!(
                refused.starts_with("BRIDGE_BISCUIT_REVOKED_IDS: identifier 1 of the list ")
                    && refused.contains("128 hexadecimal digits"),
                "{refused}"
            );
        }
        // the message names the rank of the identifier, never a piece of its text: a token pasted there by mistake
        // would reach the log
        let refused = revocations(&format!("{id}, {token}")).unwrap_err();
        assert!(
            refused.starts_with("BRIDGE_BISCUIT_REVOKED_IDS: identifier 2 of the list (")
                && !refused.contains(&token[..12])
                && !refused.contains(&id[..12]),
            "{refused}"
        );
        assert_eq!(revocations("").unwrap(), Vec::<String>::new());
        // an unreadable public key keeps its own message
        assert!(
            Tokens::new("zz", &id)
                .err()
                .unwrap()
                .starts_with("unreadable public key")
        );
    }

    /// `token inspect` does not announce "targeted instance: b" for `check if instance("b") or true`, which is valid
    /// everywhere. Only the exact form the command writes is announced; anything else is called "unrecognised".
    #[test]
    fn only_the_exact_form_written_by_the_command_is_announced_as_aimed() {
        let (private, public) = new_keys();
        let token = issue(&private, &simple("alice", "read")).unwrap();
        let with = |rules: &[&str]| {
            attenuate(
                &public,
                &token,
                &Narrowing {
                    rules: rules.iter().map(|r| (*r).to_owned()).collect(),
                    ..Narrowing::default()
                },
            )
            .unwrap()
        };
        let b = named(&public, "triplestore-b");
        let a = named(&public, "triplestore-a");
        for rules in [
            &[r#"check if instance("triplestore-b") or true"#][..],
            &[r#"check if instance($i)"#],
            &[r#"reject if instance("triplestore-a")"#],
            &[r#"check if instance("triplestore-b") or operation("read")"#],
            &[
                r#"check if instance("triplestore-b")"#,
                r#"instance("triplestore-a")"#,
            ],
            &[
                r#"check if instance("triplestore-b")"#,
                r#"check if instance("triplestore-c")"#,
            ],
        ] {
            let odd = with(rules);
            let described = describe(&public, &odd).unwrap();
            assert!(
                described.contains(&format!("block 1: {UNKNOWN_AIM}"))
                    && !described.contains("block 1: triplestore-b"),
                "{rules:?} {described}"
            );
        }
        // this token is indeed valid elsewhere, and reading it does not claim otherwise
        assert!(
            a.check(
                &with(&[r#"check if instance("triplestore-b") or true"#]),
                &reading()
            )
            .is_ok()
        );
        // the command's form is announced, with one name or several
        let aimed = attenuate(
            &public,
            &token,
            &Narrowing {
                instances: vec!["triplestore-b".into(), "triplestore-c".into()],
                ..Narrowing::default()
            },
        )
        .unwrap();
        assert!(
            describe(&public, &aimed)
                .unwrap()
                .contains("block 1: triplestore-b, triplestore-c")
        );
        assert!(b.check(&aimed, &reading()).is_ok() && forbidden(a.check(&aimed, &reading())));
        // written by hand in the same form, it is recognised
        assert!(
            describe(&public, &with(&[r#"check if instance("triplestore-b")"#]))
                .unwrap()
                .contains("block 1: triplestore-b\n")
        );
    }

    /// `closed_graph("<http://example.org/a>")` and `hidden_predicate("<http://example.org/salary>")` written by hand with angle brackets (`--rule`) close
    /// and hide: the brackets are removed. A value that is not a full IRI gets the token refused, since it would
    /// otherwise restrict nothing.
    #[test]
    fn a_restriction_written_by_hand_with_brackets_restricts() {
        let (private, public, tokens) = setup();
        let token = issue(&private, &simple("alice", "read")).unwrap();
        let with = |rules: &[&str]| {
            attenuate(
                &public,
                &token,
                &Narrowing {
                    rules: rules.iter().map(|r| (*r).to_owned()).collect(),
                    ..Narrowing::default()
                },
            )
            .unwrap()
        };
        let grant = tokens
            .check(
                &with(&[
                    r#"closed_graph("<http://example.org/a>")"#,
                    r#"hidden_predicate("<http://example.org/salary>")"#,
                    r#"hidden_predicate(" <http://example.org/age> ")"#,
                ]),
                &reading(),
            )
            .unwrap();
        assert!(
            !grant.reads(Some("http://example.org/a")) && grant.reads(Some("http://example.org/b"))
        );
        assert!(
            !grant.shows("<http://example.org/salary>")
                && !grant.shows("<http://example.org/age>")
                && grant.shows("<http://example.org/name>")
        );
        assert!(grant.hidden_predicates.iter().all(|p| !p.starts_with("<<")));
        // on /store, the graph closed by hand is refused straight away
        assert!(forbidden(tokens.check(
            &with(&[r#"closed_graph("<http://example.org/a>")"#]),
            &on_store("GET", "http://example.org/a")
        )));
        // a value that would equal nothing: refused, with the reason
        for rule in [
            r#"hidden_predicate("e:salary")"#,
            r#"closed_graph("graph a")"#,
            r#"hidden_predicate("default")"#,
        ] {
            assert!(
                matches!(tokens.check(&with(&[rule]), &reading()), Err(Refusal::Invalid(reason)) if reason.contains("badly written")),
                "{rule}"
            );
        }
        // `closed_graph("default")` closes the default graph
        assert!(
            !tokens
                .check(&with(&[r#"closed_graph("default")"#]), &reading())
                .unwrap()
                .reads(None)
        );
        // an issuer's right written by hand with angle brackets stands for the same IRI
        let issued = issue(
            &private,
            &Issue {
                rules: vec![r#"read_graph("<http://example.org/public>")"#.into()],
                ..simple("bob", "read")
            },
        )
        .unwrap();
        let grant = tokens.check(&issued, &reading()).unwrap();
        assert!(
            grant.reads(Some("http://example.org/public"))
                && !grant.reads(Some("http://example.org/other"))
        );
    }

    #[test]
    fn what_cannot_be_issued_or_read_says_why() {
        let (private, public, tokens) = setup();
        assert_eq!(
            issue(&private, &simple("alice", "admin")).unwrap_err(),
            "--right is neither read nor write"
        );
        assert!(issue(&private, &simple("", "read")).is_err());
        assert!(
            issue("not a key", &simple("alice", "read"))
                .unwrap_err()
                .starts_with("unreadable private key")
        );
        assert!(Tokens::new("zz", "").is_err());
        assert_eq!(public_of(&private).unwrap(), public);
        // a name or a graph written with quotes stays a value: it adds no right
        let odd = issue(&private, &simple("a\"); right(\"write", "read")).unwrap();
        assert!(forbidden(tokens.check(&odd, &writing())));
        // and an IRI that carries a quote is not an IRI: the token is not issued
        assert!(
            issue(
                &private,
                &Issue {
                    read_graphs: vec!["http://example.org/\"); right(\"write".into()],
                    ..simple("alice", "read")
                }
            )
            .is_err()
        );
        assert_eq!(
            tokens.identity(&odd, 0).map(|(user, _)| user).as_deref(),
            Ok("a\"); right(\"write")
        );
    }
}
