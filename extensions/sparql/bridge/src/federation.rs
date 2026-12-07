//! Federated queries (SPARQL 1.1 `SERVICE`): the bridge queries another instance for one block of the query.
//!
//! This is an outbound request from the bridge to other machines. Zero trust: each instance carries its own security,
//! and no remote instance is trusted, not even one run by the same operator. Any ambiguity is settled by a refusal:
//! - the bridge goes out only to the addresses in `BRIDGE_FEDERATION_INSTANCES`, compared exactly once normalised
//!   (scheme, host, port, path), over `https` outside the private network (private IPv4 addresses, names ending in
//!   `BRIDGE_FEDERATION_PRIVATE_SUFFIXES`). Any other address is refused without any network exit;
//! - the received `Authorization` header never leaves. The client gives the identity for each instance (`identities`):
//!   it goes only to that address, without following redirects, and is written in no log and no message. The identity
//!   the request presents to this bridge never leaves (`own_identity`), and a client without an account or a token
//!   gives none (`ANONYMOUS`);
//! - a relative IRI written in a block is refused (`relative_in_block`): the bridge's address does not leave;
//! - only a read leaves: a `SELECT`, by `POST`, with the response requested in JSON;
//! - each call fits in the request's remaining time and under `BRIDGE_FETCHED_DOCUMENT_MAX_MIB`. A request makes no more than
//!   `CALLS_MAX` sends, and the same text goes only once to the same address;
//! - a client makes the bridge send no more than `BRIDGE_FEDERATION_CALLS_PER_MINUTE` calls over any sliding minute
//!   (see `ops::Window`), whatever the instances answer: a response never counts against the client;
//! - an extension function in a block is refused: the block leaves as written, and the function could reach out over
//!   the network;
//! - the bridge marks its calls (`Bridge-Federation: 1`). A request so marked that carries a `SERVICE` block is refused
//!   before any parsing (`relayed_with_a_block`): A calling B calling A stops at B, without any network exit. The
//!   mark, which a client can set, changes nothing else: neither the route of the parse, nor any right;
//! - nothing that happens while a federated query is computed counts against the client
//!   (`isolate::federated_calculation`): only what the bridge decides beforehand counts (identity, rights, form,
//!   per-client throttle). A failure during the computation is reported by its code alone, with a fixed text
//!   (`failed_in_calculation`).
//!
//! On the embedded Oxigraph architecture (`/sparql`), Oxigraph's engine calls `Instances::session` for each block. It
//! calls once per block for a join, an `OPTIONAL`, a `MINUS` or a union. It calls once per already bound solution for
//! a block written after `LATERAL` (the same text, sent once) or inside `EXISTS`. A block inside `EXISTS` is refused
//! by both architectures: the engine counts an instance error there as a solution found.
//!
//! On the GreyCat-native architecture (`/greycat/sparql`), GreyCat has no HTTP client. The bridge evaluates each block
//! on the remote instance, replaces it in the text by its solutions as `VALUES`, and sends the rewritten text to
//! GreyCat (`rewritten`). The standard evaluates a `SERVICE` block as an independent group, then joins it: replacing
//! it by the table of its solutions gives the same algebra, everywhere except inside `EXISTS`, which the bridge
//! refuses. `SERVICE ?variable` is refused by both architectures. So is a block inside `GRAPH`: the standard evaluates
//! it outside that graph, Oxigraph's engine sends it wrapped in `GRAPH`, and the two
//! architectures would not return the same answer.

use crate::protocol::{Remote, Response, Settings};
use spargebra::algebra::GraphPattern;
use spargebra::term::NamedNodePattern;
use std::io::Read;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};

/// The remote calls requested in this process, and those that returned no response (refusals included).
pub static CALLS_HERE: AtomicU64 = AtomicU64::new(0);
pub static FAILURES_HERE: AtomicU64 = AtomicU64::new(0);
/// The largest number of remote calls a request may make.
pub const CALLS_MAX: u64 = 16;
/// The header the bridge sets on its calls to another instance, and whose presence forbids making any.
pub const RELAYED: &str = "Bridge-Federation";

/// The refusal, before any parsing, of a request marked `RELAYED` (`relayed`) that carries a `SERVICE` block, counted
/// by splitting its text (`calls_wanted`), without the parser: it cannot query any instance, so parsing it is
/// pointless. A bridge never sends a block inside a block: only a client sets the mark this way.
///
/// A marked request without a block follows the route of any request, up to the compute process. Parsed in the bridge
/// itself, without a stopwatch or a deadline, four 163-byte requests would hold the bridge's four threads with no bound
/// on the time.
///
/// A marked document (`document`, `PUT` or `POST` on `/store`) is not counted: counting its blocks in its whole body,
/// up to 48 MiB, would hold the single connection thread for the reading of each whole body. A document is never a
/// query: it carries no block, and a bridge never sends one to another instance. It follows its route, where the mark
/// changes nothing.
pub fn relayed_with_a_block(
    relayed: bool,
    document: bool,
    url: &str,
    body: &[u8],
) -> Option<&'static str> {
    (relayed && !document && calls_wanted(url, body) > 0).then_some(RELAYED_LOOP)
}

/// The refusal of a SERVICE block in a request that already comes from a bridge: the same text wherever it is returned.
pub const RELAYED_LOOP: &str = "SERVICE refused: this request already comes from a bridge (Bridge-Federation), so it cannot in turn query another instance (loop)";

/// The message of a failure during the computation of a federated query, other than a remote call failure (`Failure`).
pub const FAILED_IN_CALCULATION: &str = "the federated query failed during its computation. A value returned by an instance may be the cause: nothing is counted against the client (the detail is in the bridge's log). Make the blocks more selective, or change the response format.";

/// The response to a failure during the computation of a federated query that does not come from a remote call: 504
/// if the request's deadline has passed, 502 otherwise, with a fixed text. The detail goes to the bridge's log,
/// bounded and without control characters.
///
/// Only the request's state decides here, never a word of the message ("deadline exceeded", "permission denied"):
/// GreyCat's XML refusal quotes the value returned by the source, and a source returning those words would get a 403
/// returned, with the whole message going to the client.
pub fn failed_in_calculation(detail: &dyn std::fmt::Display) -> Response {
    let detail: String = detail
        .to_string()
        .chars()
        .map(|c| if c.is_control() { ' ' } else { c })
        .take(300)
        .collect();
    crate::ops::warn(&format!(
        "failure during the computation of a federated query: {detail}"
    ));
    if crate::source::deadline_passed() {
        return crate::protocol::text(
            504,
            format!(
                "the query failed: {}: the request has reached its maximum duration",
                crate::source::TOO_LONG
            ),
        );
    }
    crate::protocol::text(502, FAILED_IN_CALCULATION)
}
/// The settings used only by federated queries: set without `BRIDGE_FEDERATION=1`, they stop the start-up.
pub const SETTINGS: [&str; 7] = [
    "BRIDGE_FEDERATION_INSTANCES",
    "BRIDGE_FEDERATION_CALLS_PER_MINUTE",
    "BRIDGE_FEDERATION_CALLS_PER_MINUTE_48",
    "BRIDGE_FEDERATION_PRIVATE_SUFFIXES",
    "BRIDGE_TEST_FEDERATION_HTTP",
    "BRIDGE_FEDERATION_SOLUTIONS_MAX",
    "BRIDGE_FEDERATION_QUERY_TEXT_MAX_KIB",
];

/// The refusal, before any call, of an identity given for another instance by a client with neither an account nor a
/// token on this bridge (open-access bridge, or `BRIDGE_PUBLIC_READ=1`).
///
/// Such a client is counted by its address: a client holding several IPv4 addresses could make the bridge send B
/// enough false identities for B to close this bridge to all its clients. A client without an account still queries
/// the instances that ask for no identity.
pub const ANONYMOUS: &str = "SPARQL-Service-Authorization refused: a client with neither an account nor a token on this bridge carries no identity to another instance. It queries without this header the instances that ask for no identity, or first presents an account or a token of this bridge.";

/// The base64 decoding another instance might do: standard and URL alphabets merged (`+` and `-`, `/` and `_`), every
/// other character skipped (whitespace, quotes, punctuation, `=` padding), from each of the four offsets. A base64
/// sequence of the value, cut or not, decodes correctly from one of them.
fn decodings(value: &str) -> [Vec<u8>; 4] {
    let sextets: Vec<u32> = value
        .bytes()
        .filter_map(|byte| match byte {
            b'A'..=b'Z' => Some(byte - b'A'),
            b'a'..=b'z' => Some(byte - b'a' + 26),
            b'0'..=b'9' => Some(byte - b'0' + 52),
            b'+' | b'-' => Some(62),
            b'/' | b'_' => Some(63),
            _ => None,
        })
        .map(u32::from)
        .collect();
    std::array::from_fn(|shift| {
        sextets
            .get(shift..)
            .unwrap_or_default()
            .chunks(4)
            .flat_map(|group| {
                let bits = group.iter().fold(0, |bits, sextet| bits << 6 | sextet)
                    << (6 * (4 - group.len()));
                bits.to_be_bytes()
                    .into_iter()
                    .skip(1)
                    .take(group.len() * 3 / 4)
            })
            .collect()
    })
}

/// The secret the request's `Authorization` header presents: the token of a `Bearer`, the password of a `Basic` (what
/// follows the first colon of the decoded pair).
fn presented_secret(authorization: &str) -> Option<Vec<u8>> {
    let (scheme, rest) = authorization.trim().split_once(char::is_whitespace)?;
    if scheme.eq_ignore_ascii_case("bearer") {
        return Some(rest.trim().as_bytes().to_vec());
    }
    let [pair, ..] = decodings(rest);
    let colon = pair.iter().position(|&byte| byte == b':')?;
    Some(pair[colon + 1..].to_vec())
}

/// True if `value`, given by the client for another instance (`SPARQL-Service-Authorization`), carries the secret the
/// same request presents to this bridge (`authorization`, its `Authorization` header): as plain text anywhere in the value,
/// or in the base64 decoding of its base64 sequences (`decodings`). B could extract it and replay it here.
///
/// Only the presented secret is looked for: the client knows it, so the response teaches it nothing. A comparison with
/// the passwords of every account of this bridge, or with the tokens its key verifies, would tell a client which of
/// its guesses is one, without any limit. Another secret of this bridge that the client knows leaves if the client
/// gives it, including a token derived from the presented one: the client could pass it on some other way. The secret
/// is looked for everywhere in the value: a list of recognised spellings would be bypassed by the next one (quotes,
/// semicolon, unencoded pair, URL alphabet).
pub fn own_identity(value: &str, authorization: Option<&str>) -> bool {
    let Some(secret) = authorization
        .and_then(presented_secret)
        .filter(|secret| !secret.is_empty())
    else {
        return false;
    };
    let holds = |text: &[u8]| {
        text.windows(secret.len())
            .any(|window| window == secret.as_slice())
    };
    holds(value.as_bytes()) || decodings(value).iter().any(|decoded| holds(decoded))
}

/// The refusal of a `SPARQL-Service-Authorization` line that carries the identity presented to this bridge
/// (`own_identity`): its rank, never its value.
pub fn own_identity_refused(rank: usize) -> String {
    format!(
        "{SERVICE_AUTHORIZATION} refused: line {rank} carries the identity this request presents to this bridge (its Authorization, as an exact copy or in base64). That identity never goes to another instance: give each instance the identity it issued itself."
    )
}

/// The base IRI set in front of a federated query's text to recognise a relative IRI written in a `SERVICE` block
/// (`relative_in_block`). The `.invalid` domain names no machine.
const RELATIVE: &str = "http://relative-iri.invalid/";

/// The refusal of a relative IRI in a `SERVICE` block.
pub const RELATIVE_REFUSED: &str = "federated query refused: a relative IRI is not allowed in a SERVICE block. It would be resolved against the address of this bridge (BRIDGE_PUBLIC_URL), which would go to the other instance, where it makes no sense. Write the full IRI, or set BASE at the head of the query.";

/// The refusal, before any call, of a query whose `SERVICE` block carries a relative IRI resolved against this bridge's
/// address (`BRIDGE_PUBLIC_URL`, `settings.base_iri`). The text is parsed again under `BASE <RELATIVE>`: an IRI of the block
/// that starts with `RELATIVE` was resolved there. A `BASE` written by the client in the query wins, as in an ordinary
/// parse: its IRIs are not refused, except a `BASE` that is itself relative. Without `BRIDGE_PUBLIC_URL`, a relative IRI
/// does not parse: nothing to do. The instance's address (`SERVICE <x>`) is not looked at: it does not leave, it is
/// compared with the list of instances.
///
/// The text sent does not carry `BASE <BRIDGE_PUBLIC_URL>`, but the pattern already carries the IRIs resolved against it:
/// without this refusal, `<x>`, `<>`, `<#x>` in a block would tell B this bridge's address, on both architectures.
pub fn relative_in_block(text: &str, settings: &Settings) -> Result<(), Response> {
    if settings.base_iri.is_none() || !has_word(text) {
        return Ok(());
    }
    // (the text's size has already been checked: the added line does not count)
    let marked = Settings {
        text_max: 0,
        ..settings.clone()
    };
    let query = crate::protocol::read_query(&format!("BASE <{RELATIVE}>\n{text}"), &marked)?;
    let (spargebra::Query::Select { pattern, .. }
    | spargebra::Query::Construct { pattern, .. }
    | spargebra::Query::Describe { pattern, .. }
    | spargebra::Query::Ask { pattern, .. }) = &query;
    let mut inner = Vec::new();
    blocks_of(pattern, &mut inner);
    if inner.iter().any(|inner| {
        spargebra::Query::Select {
            dataset: None,
            pattern: sent(inner),
            base_iri: None,
        }
        .to_string()
        .contains(RELATIVE)
    }) {
        return Err(crate::protocol::text(400, RELATIVE_REFUSED));
    }
    Ok(())
}

/// The patterns of a pattern's `SERVICE` blocks, outside any other block, like `services`.
fn blocks_of<'a>(pattern: &'a GraphPattern, out: &mut Vec<&'a GraphPattern>) {
    match pattern {
        GraphPattern::Service { inner, .. } => out.push(inner),
        GraphPattern::Join { left, right }
        | GraphPattern::LeftJoin { left, right, .. }
        | GraphPattern::Lateral { left, right }
        | GraphPattern::Union { left, right }
        | GraphPattern::Minus { left, right } => {
            blocks_of(left, out);
            blocks_of(right, out);
        }
        GraphPattern::Filter { inner, .. }
        | GraphPattern::Graph { inner, .. }
        | GraphPattern::Extend { inner, .. }
        | GraphPattern::OrderBy { inner, .. }
        | GraphPattern::Project { inner, .. }
        | GraphPattern::Distinct { inner }
        | GraphPattern::Reduced { inner }
        | GraphPattern::Slice { inner, .. }
        | GraphPattern::Group { inner, .. } => blocks_of(inner, out),
        GraphPattern::Bgp { .. } | GraphPattern::Path { .. } | GraphPattern::Values { .. } => {}
    }
}

/// The refusal, before any call, of an identity given for an instance that no `SERVICE` block (`called`) calls.
pub fn uncalled(identified: &[String], called: &[(String, bool)]) -> Result<(), Response> {
    match identified.iter().find(|address| {
        !called
            .iter()
            .any(|(name, _)| normalised(name).as_ref() == Ok(*address))
    }) {
        Some(address) => Err(crate::protocol::text(
            400,
            format!(
                "{SERVICE_AUTHORIZATION} refused: {address} is called by no SERVICE block of the query"
            ),
        )),
        None => Ok(()),
    }
}

/// The forms refused by both architectures.
pub const BY_VARIABLE: &str = "federated query refused: SERVICE ?variable is not allowed, an instance is named by its address.";
pub const TESTED: &str = "federated query refused: a SERVICE block inside EXISTS or NOT EXISTS is not allowed. Write the block in the group (join), in OPTIONAL or in MINUS.";
pub const OFF: &str = "federated query refused: federation is switched off on this bridge (BRIDGE_FEDERATION). A SERVICE SILENT block is silenced here.";
pub const NESTED: &str = "federated query refused: a SERVICE block inside another SERVICE block is not allowed, except SILENT (it is silenced there, like an instance that does not answer). The instance named by the outer block would follow the inner block itself, and might call this bridge back without the Bridge-Federation mark (loop). Write each block at the top level of the query.";
pub const IN_GRAPH: &str = "federated query refused: a SERVICE block inside GRAPH is not allowed. Write the block outside GRAPH: it is evaluated on the other instance, not in this graph.";

pub const FUNCTION: &str = "federated query refused: a SERVICE block calls only the standard's functions, its seven conversions (xsd:string, xsd:boolean, xsd:integer, xsd:decimal, xsd:float, xsd:double, xsd:dateTime) and the bridge's word search. An extension function would go to the instance as written, and the instance could use it to reach out over the network.";

/// The body of an instance's response. It is kept for the duration of the request, with its room on the bridge's
/// memory budget (`BRIDGE_PENDING_MEMORY_MAX_MIB`): the same text sent twice to the same address is not sent again.
pub type Fetched = Arc<Vec<u8>>;

/// One response kept by a request: its address and text, the response or its failure, and its room.
type Answer = (
    (String, String),
    Result<Fetched, Failure>,
    Option<crate::ops::Held>,
);

/// What a request has already sent: the number of sends, and each response by address and text, with its room.
#[derive(Default)]
struct Kept {
    sent: u64,
    answers: Vec<Answer>,
}

/// What a remote call could not return: the reason, the status to return to the client, and whether it stops the
/// request even inside a `SERVICE SILENT` block.
///
/// Statuses: 400 for a request the bridge refuses (address off the list, loop, call ceiling), 429 for the client's
/// ceiling on calls per minute (`BRIDGE_FEDERATION_CALLS_PER_MINUTE`), 502 for a failing instance (unreachable, response
/// other than 200, unreadable or too big), 504 for the maximum duration, 503 or 500 for the bridge's memory budget.
#[derive(Debug, Clone)]
pub struct Failure {
    pub why: String,
    pub status: u16,
    pub stops: bool,
}

impl Failure {
    fn refused(why: String) -> Self {
        Failure {
            why,
            status: 400,
            stops: false,
        }
    }

    fn remote(why: String) -> Self {
        Failure {
            why,
            status: 502,
            stops: false,
        }
    }

    /// The response returned to the client.
    pub fn response(&self) -> Response {
        crate::protocol::text(self.status, format!("the query failed: {}", self.why))
    }
}

/// An endpoint address in its comparable form: scheme and host in lower case, port always written, path as is.
/// `Err`: what makes it ambiguous.
pub fn normalised(address: &str) -> Result<String, &'static str> {
    let iri = oxiri::Iri::parse(address).map_err(|_| "unreadable address")?;
    let scheme = iri.scheme().to_ascii_lowercase();
    let default = match scheme.as_str() {
        "http" => 80,
        "https" => 443,
        _ => return Err("neither http nor https"),
    };
    if iri.query().is_some() || iri.fragment().is_some() {
        return Err("an instance address has neither parameters nor a fragment");
    }
    let authority = iri
        .authority()
        .filter(|authority| !authority.is_empty())
        .ok_or("address without a host")?;
    if authority.contains('@') {
        return Err("an instance address must not carry a user name or a password");
    }
    let (host, port) = match authority.rfind(':') {
        Some(at) if !authority[at..].contains(']') => (&authority[..at], &authority[at + 1..]),
        _ => (authority, ""),
    };
    let port: u16 = if port.is_empty() {
        default
    } else {
        port.parse().map_err(|_| "unreadable port")?
    };
    let path = if iri.path().is_empty() {
        "/"
    } else {
        iri.path()
    };
    // the HTTP client would rewrite these segments: the address called would no longer be the one compared
    if host.is_empty()
        || path
            .split('/')
            .any(|segment| segment == "." || segment == "..")
    {
        return Err("empty host, or a path with \".\" or \"..\" segments");
    }
    Ok(format!(
        "{scheme}://{}:{port}{path}",
        host.to_ascii_lowercase()
    ))
}

/// Reads `BRIDGE_FEDERATION_PRIVATE_SUFFIXES`: the name suffixes of the installation's private network, separated by
/// commas, each in lower case and starting with a dot (`.network.example`). A suffix has at least two labels: `.example`
/// alone would stand for a whole top-level domain. Without the setting, no name is private.
/// `Err`: the start-up refusal, which quotes the suffix at fault.
pub fn private_suffixes(value: Option<&str>) -> Result<Vec<String>, String> {
    let Some(value) = value else {
        return Ok(Vec::new());
    };
    let label = |label: &str| {
        (1..=63).contains(&label.len())
            && label
                .bytes()
                .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
            && !label.starts_with('-')
            && !label.ends_with('-')
    };
    value
        .split(',')
        .map(str::trim)
        .map(|suffix| match suffix.strip_prefix('.') {
            Some(name) if name.len() <= 253 && name.split('.').count() >= 2 && name.split('.').all(label) => Ok(suffix.to_owned()),
            _ => Err(format!("BRIDGE_FEDERATION_PRIVATE_SUFFIXES: \"{suffix}\" is not a name suffix. The form is: suffixes separated by commas, each in lower case, starting with a dot and with at least two labels, like .network.example")),
        })
        .collect()
}

/// True if the host of a normalised address is on the installation's private network: an IPv4 address in 10/8,
/// 172.16/12, 192.168/16, or 127/8 for local tests, or a name ending with one of the `suffixes`
/// (`BRIDGE_FEDERATION_PRIVATE_SUFFIXES`).
fn private_host(address: &str, suffixes: &[String]) -> bool {
    let host = address
        .split('/')
        .nth(2)
        .and_then(|authority| authority.rsplit_once(':'))
        .map_or("", |(host, _)| host);
    host.parse::<std::net::Ipv4Addr>().map_or_else(
        |_| {
            suffixes
                .iter()
                .any(|suffix| host.ends_with(suffix.as_str()))
        },
        |ip| ip.is_private() || ip.is_loopback(),
    )
}

/// The header through which the client gives the identity to present to an instance: one line per instance, the
/// address of its endpoint, a space, then the whole value of the `Authorization` header to send to it.
pub const SERVICE_AUTHORIZATION: &str = "SPARQL-Service-Authorization";

/// The instances this bridge may query.
#[derive(Debug)]
pub struct Instances {
    listed: Vec<String>,
    /// The addresses of this bridge itself: it does not query itself.
    own: Vec<String>,
    /// The maximum size of a remote response, in bytes.
    most: u64,
    /// `BRIDGE_FEDERATION_CALLS_PER_MINUTE`: the most calls a client may make the bridge send per minute.
    per_minute: u64,
}

impl Instances {
    /// Reads `BRIDGE_FEDERATION_INSTANCES`. `own`: `BRIDGE_PUBLIC_URL`. `http`: `BRIDGE_TEST_FEDERATION_HTTP` (local tests).
    /// `private`: the suffixes of `BRIDGE_FEDERATION_PRIVATE_SUFFIXES`, read by `private_suffixes`.
    pub fn read(
        list: &str,
        own: Option<&str>,
        most: u64,
        http: bool,
        private: &[String],
        per_minute: u64,
    ) -> Result<Self, String> {
        let open = "outside the private network (IPv4 in 10/8, 172.16/12, 192.168/16, 127/8, or a name in BRIDGE_FEDERATION_PRIVATE_SUFFIXES), an instance uses https";
        let listed = list
            .split(',')
            .map(str::trim)
            .filter(|one| !one.is_empty())
            .map(|one| {
                normalised(one)
                    .and_then(|address| {
                        if http
                            || address.starts_with("https://")
                            || private_host(&address, private)
                        {
                            Ok(address)
                        } else {
                            Err(open)
                        }
                    })
                    .map_err(|why| format!("BRIDGE_FEDERATION_INSTANCES: {one}: {why}"))
            })
            .collect::<Result<Vec<_>, _>>()?;
        if listed.is_empty() {
            return Err("BRIDGE_FEDERATION_INSTANCES names no instance".into());
        }
        // This bridge answers on /sparql and on /greycat/sparql. Fail fast: an unreadable own address, silently
        // forgotten, would let this bridge miss a call to itself through its own address.
        let own = own.map(|own| normalised(own).map_err(|why| format!("BRIDGE_PUBLIC_URL: {own}: {why}. With BRIDGE_FEDERATION=1, it is the full address of this bridge's endpoint, over http or https"))).transpose()?;
        let own = own.map_or_else(Vec::new, |own| match own.strip_suffix("/sparql") {
            Some(root) => vec![
                format!(
                    "{}/greycat/sparql",
                    root.strip_suffix("/greycat").unwrap_or(root)
                ),
                format!("{}/sparql", root.strip_suffix("/greycat").unwrap_or(root)),
            ],
            None => vec![own],
        });
        Ok(Self {
            listed,
            own,
            most,
            per_minute,
        })
    }

    pub fn count(&self) -> usize {
        self.listed.len()
    }

    /// Reads the `SPARQL-Service-Authorization` lines: the normalised address of each instance and the value to present
    /// to it. `Err`: the refusal (400), which never quotes a value. A badly written line (value before the address,
    /// address forgotten) is reported by its rank: its first piece may be the value. An address off the list, two lines
    /// for the same address, a line without a value or with a comma are refused. A comma would come from lines merged
    /// by an intermediary: one instance's value would go to another. `this`: none, federation is switched off.
    pub fn identities(
        this: Option<&Self>,
        lines: &[String],
    ) -> Result<Vec<(String, String)>, String> {
        let mut read: Vec<(String, String)> = Vec::new();
        for (rank, line) in lines.iter().enumerate() {
            let Some(this) = this else {
                return Err(format!(
                    "{SERVICE_AUTHORIZATION} refused: federation is switched off on this bridge (BRIDGE_FEDERATION)"
                ));
            };
            let refused = |why: &str| {
                format!(
                    "{SERVICE_AUTHORIZATION} refused: {why}. The form is: the endpoint address, a space, the value of the Authorization header to send to it; one line per instance."
                )
            };
            let Some((address, value)) = line.trim().split_once(' ') else {
                return Err(refused("a line without a value"));
            };
            let value = value.trim();
            // The header carries only visible ASCII: the HTTP client would refuse to write a non-ASCII value, and that
            // refusal would read as "unreachable instance" (502), silenced by SILENT.
            if value.is_empty()
                || value.contains(',')
                || !value.bytes().all(|c| (b' '..=b'~').contains(&c))
            {
                return Err(refused(
                    "an empty value, one with a comma, or one outside visible ASCII and the space",
                ));
            }
            let address = normalised(address).ok().filter(|address| this.listed.contains(address)).ok_or_else(|| refused(&format!("line {} does not start with the address of an allowed instance (BRIDGE_FEDERATION_INSTANCES)", rank + 1)))?;
            if read.iter().any(|(seen, _)| *seen == address) {
                return Err(refused(&format!("two lines for {address}")));
            }
            read.push((address, value.to_owned()));
        }
        Ok(read)
    }

    /// What queries the other instances for a request, with its `identities`. `relayed`: it came from a bridge.
    /// `left`: the calls the bridge has reserved for this request out of its client's ceiling
    /// (`BRIDGE_FEDERATION_CALLS_PER_MINUTE`). Each send takes one before leaving; what is left is given back to the
    /// client at the end of the request.
    pub fn session(
        self: &Arc<Self>,
        identities: Vec<(String, String)>,
        relayed: bool,
        left: Arc<AtomicU64>,
    ) -> Remote {
        let (instances, kept) = (Arc::clone(self), Mutex::new(Kept::default()));
        Arc::new(move |endpoint: &str, query: &str| {
            CALLS_HERE.fetch_add(1, Ordering::Relaxed);
            let answer = instances.ask(endpoint, query, &identities, relayed, &left, &kept);
            if answer.is_err() {
                FAILURES_HERE.fetch_add(1, Ordering::Relaxed);
            }
            answer
        })
    }

    /// A remote call of a request. Each send counts against the client's ceiling, whatever the instance answers: an
    /// answer never counts against the client on this bridge, whatever its status.
    ///
    /// The answer to a text already sent to the same address is read back from `kept`, without sending again: a block
    /// after `LATERAL` does not send the same text sixteen times. After a failure that stops the request, nothing more
    /// leaves.
    fn ask(
        &self,
        endpoint: &str,
        query: &str,
        identities: &[(String, String)],
        relayed: bool,
        left: &AtomicU64,
        kept: &Mutex<Kept>,
    ) -> Result<Fetched, Failure> {
        if relayed {
            return Err(Failure::refused(RELAYED_LOOP.into()));
        }
        let address = normalised(endpoint)
            .map_err(|why| Failure::refused(format!("SERVICE refused: {endpoint}: {why}")))?;
        if self.own.contains(&address) {
            return Err(Failure::refused(format!(
                "SERVICE refused: {endpoint} is this endpoint itself"
            )));
        }
        if !self.listed.contains(&address) {
            return Err(Failure::refused(format!(
                "SERVICE refused: {endpoint} is not an allowed instance (BRIDGE_FEDERATION_INSTANCES)"
            )));
        }
        let mut kept = crate::ops::locked(kept, "remote answers of a request");
        if let Some((_, answer, _)) = kept.answers.iter().find(|((at, text), answer, _)| {
            (*at == address && text == query) || answer.as_ref().is_err_and(|failure| failure.stops)
        }) {
            return answer.clone();
        }
        // (these refusals are never silenced by SILENT: the response would be incomplete without any warning)
        if kept.sent >= CALLS_MAX {
            return Err(Failure {
                why: format!(
                    "SERVICE refused: more than {CALLS_MAX} remote calls for one request, even in a SILENT block. A SERVICE block after LATERAL is called once per distinct bound solution."
                ),
                status: 400,
                stops: true,
            });
        }
        // (the lock on `kept` is held: no other call of the request takes from `left` at the same time)
        // The message says what this request has sent, and what holds the ceiling: simultaneous requests from the same
        // client each hold their own reservation.
        if left.load(Ordering::Relaxed) == 0 {
            return Err(Failure {
                why: format!(
                    "SERVICE refused: this client's ceiling of {} federated calls per minute is reached (BRIDGE_FEDERATION_CALLS_PER_MINUTE; for a client without an account over IPv6, that of its whole /48 too, BRIDGE_FEDERATION_CALLS_PER_MINUTE_48), calls reserved by its other running requests included. This request has sent {}. It stops before the next send, even in a SILENT block: come back after the delay in the Retry-After header.",
                    self.per_minute, kept.sent
                ),
                status: 429,
                stops: true,
            });
        }
        left.fetch_sub(1, Ordering::Relaxed);
        kept.sent += 1;
        let (answer, room) = match self.send(&address, query, identities) {
            Ok((body, room)) => (Ok(Arc::new(body)), room),
            Err(failure) => (Err(failure), None),
        };
        kept.answers
            .push(((address, query.to_owned()), answer.clone(), room));
        answer
    }

    /// Sends a text to an allowed instance, and returns its response read, with its room on the memory budget.
    fn send(
        &self,
        address: &str,
        query: &str,
        identities: &[(String, String)],
    ) -> Result<(Vec<u8>, Option<crate::ops::Held>), Failure> {
        let late = || Failure {
            why: format!(
                "{}: the request reached its maximum duration during the call to {address}",
                crate::source::TOO_LONG
            ),
            status: 504,
            stops: false,
        };
        let time =
            crate::source::time_left(std::time::Duration::from_secs(120)).map_err(|_| late())?;
        // no redirect followed: the identity given for this address goes to it alone. The HTTP client's name says
        // nothing of the organisation; the `RELAYED` mark stops a loop, even through the public address of a
        // bridge. A refusal is a response like any other, read by its status. No proxy read from the environment.
        let agent: ureq::Agent = ureq::Agent::config_builder()
            .timeout_global(Some(time))
            .max_redirects(0)
            .user_agent("sparql-client")
            .http_status_as_error(false)
            .proxy(None)
            .build()
            .into();
        let mut request = agent
            .post(address)
            .header("Content-Type", "application/sparql-query")
            .header("Accept", "application/sparql-results+json")
            .header(RELAYED, "1");
        let identity = identities
            .iter()
            .find(|(at, _)| at == address)
            .map(|(_, value)| value.as_str());
        if let Some(identity) = identity {
            request = request.header("Authorization", identity);
        }
        let answer = match request.send(query) {
            Ok(answer) if answer.status() == 200 => answer,
            // The refusal is reported from the status alone. The instance's text is not relayed: it would write
            // whatever it wants into this bridge's messages, and could copy the identity into them.
            Ok(answer) if answer.status().is_client_error() => {
                let status = answer.status().as_u16();
                let said = match (status, identity) {
                    (429, _) => "the instance throttles the client",
                    (401 | 403, Some(_)) => "the instance refuses the identity the client gave",
                    (401 | 403, None) => "the instance asks for an identity",
                    _ => {
                        "the instance refuses the query itself (form, instance rule, format or size), not the identity"
                    }
                };
                // an identity refusal or a throttle stops the request: a repeated SILENT block does not repeat them
                let stops = matches!(status, 401 | 403 | 429);
                let more = if stops {
                    ". The request stops, even in a SILENT block, without any other remote call"
                } else {
                    ""
                };
                return Err(Failure {
                    why: format!("{address} answered {status}: {said}{more}"),
                    status: 502,
                    stops,
                });
            }
            Ok(answer) if answer.status().is_server_error() => {
                return Err(Failure::remote(format!(
                    "{address} answered {}",
                    answer.status().as_u16()
                )));
            }
            Ok(answer) => {
                return Err(Failure::remote(format!(
                    "{address} answered {}: only a 200 response is read, a redirect is not followed",
                    answer.status().as_u16()
                )));
            }
            Err(_) if crate::source::time_left(time).is_err() => return Err(late()),
            Err(e) => {
                // the detail (host not found, connection refused) goes to the log: it describes the bridge's private network
                crate::ops::warn(&format!("remote call to {address} failed: {e}"));
                return Err(Failure::remote(format!(
                    "{address}: unreachable instance (the detail is in the bridge's log)"
                )));
            }
        };
        // The response takes its room on the bridge's memory budget while it is read, like a GreyCat response. Without
        // a budget (compute process, tests): nothing to take.
        let no_room = |e: crate::source::SourceError| Failure {
            status: crate::protocol::failure(&e).status,
            why: e.0.replace(
                "GreyCat's response",
                &format!("the response from {address}"),
            ),
            stops: true,
        };
        let mut room = crate::source::room_for(0).map_err(no_room)?;
        let (mut reader, mut content, mut chunk) = (
            answer.into_body().into_reader().take(self.most + 1),
            Vec::new(),
            vec![0u8; 64 << 10],
        );
        loop {
            let read = reader.read(&mut chunk).map_err(|_| {
                if crate::source::time_left(time).is_err() {
                    late()
                } else {
                    Failure::remote(format!("{address}: response interrupted"))
                }
            })?;
            if read == 0 {
                break;
            }
            crate::source::more_room(&mut room, read as u64).map_err(no_room)?;
            content.extend_from_slice(&chunk[..read]);
            if content.len() as u64 > self.most {
                return Err(Failure::remote(format!(
                    "{address}: response of more than {} bytes (BRIDGE_FETCHED_DOCUMENT_MAX_MIB)",
                    self.most
                )));
            }
        }
        Ok((content, room))
    }
}

/// True if the text carries the word `SERVICE`, anywhere: the only reading made of an ordinary request.
pub fn has_word(text: impl AsRef<[u8]>) -> bool {
    text.as_ref()
        .windows(7)
        .any(|window| window.eq_ignore_ascii_case(b"service"))
}

/// The number of times the text carries the word `SERVICE`, anywhere.
fn words(text: &[u8]) -> u64 {
    text.windows(7)
        .filter(|window| window.eq_ignore_ascii_case(b"service"))
        .count() as u64
}

/// True if a received request may carry a `SERVICE` block: the word in its address or its body, raw or decoded as a
/// form. Such a request reserves its remote calls, and is computed in a separate process.
pub fn may_call(url: &str, body: &[u8]) -> bool {
    let decoded = |bytes: &[u8]| {
        form_urlencoded::parse(bytes)
            .any(|(key, value)| has_word(key.as_bytes()) || has_word(value.as_bytes()))
    };
    has_word(url) || has_word(body) || decoded(url.as_bytes()) || decoded(body)
}

/// The `SERVICE` blocks of a query text, counted by the splitter (`blocks`), without the bridge's parser: its time can
/// be exponential, and this reading happens in the bridge. A text the splitter does not read as the parser does (IRI
/// with an apostrophe or a backslash, impossible split) counts its `SERVICE` words: never fewer
/// than its blocks.
pub fn blocks_in(text: &[u8]) -> u64 {
    match std::str::from_utf8(text)
        .ok()
        .filter(|text| !odd_address(text))
        .and_then(blocks)
    {
        Some((_, found)) => found.len() as u64,
        None => words(text),
    }
}

/// The most remote calls a received request can send: its `SERVICE` blocks, `CALLS_MAX` at most. The query text is its
/// body, or a value of its body or of its address decoded as a form: the largest count among the candidates.
///
/// A request reserves only its blocks, not 16 calls as soon as it carries the word: otherwise, simultaneous requests
/// from the same client would receive 429 without having sent anything. Each block leaves at most once per request:
/// Oxigraph's engine sends the same text for each bound solution (after `LATERAL`), which is sent only once (`Kept`),
/// and the GreyCat-native architecture sends each block once. A block written inside another leaves with it.
pub fn calls_wanted(url: &str, body: &[u8]) -> u64 {
    let parameters = url.split_once('?').map_or("", |(_, parameters)| parameters);
    let decoded = form_urlencoded::parse(body)
        .chain(form_urlencoded::parse(parameters.as_bytes()))
        .map(|(_, value)| blocks_in(value.as_bytes()));
    decoded
        .chain(std::iter::once(blocks_in(body)))
        .max()
        .unwrap_or(0)
        .min(CALLS_MAX)
}

/// Where a text's `SERVICE` blocks are, outside strings, IRIs and comments: the position of the query form (`SELECT`,
/// `ASK`…), which closes its prologue, and the extent of each block, from the word `SERVICE` to its closing brace. A
/// block written inside another block leaves with it. `None`: a text the bridge cannot split.
pub fn blocks(text: &str) -> Option<(usize, Vec<std::ops::Range<usize>>)> {
    let bytes = text.as_bytes();
    let named = |c: u8| c.is_ascii_alphanumeric() || c == b'_' || c >= 0x80;
    let (mut at, mut form, mut found) = (0, None, Vec::new());
    // the current block: its start, and the number of braces opened since
    let mut block: Option<(usize, usize)> = None;
    while at < bytes.len() {
        match bytes[at] {
            b'#' => {
                at += bytes[at..]
                    .iter()
                    .position(|c| *c == b'\n' || *c == b'\r')
                    .unwrap_or(bytes.len() - at)
            }
            quote @ (b'"' | b'\'') => {
                let long = bytes[at..].starts_with(&[quote; 3]);
                let mut end = at + if long { 3 } else { 1 };
                loop {
                    match *bytes.get(end)? {
                        b'\\' => end += 1,
                        c if c == quote && (!long || bytes[end..].starts_with(&[quote; 3])) => {
                            break;
                        }
                        b'\n' | b'\r' if !long => return None,
                        _ => {}
                    }
                    end += 1;
                }
                at = end + if long { 3 } else { 1 };
            }
            // an IRI between angle brackets, or the "less than" operator
            b'<' => at = iri_end(bytes, at).map_or(at + 1, |end| end + 1),
            b'{' => {
                if let Some((_, depth)) = &mut block {
                    *depth += 1;
                }
                at += 1;
            }
            b'}' => {
                if let Some((start, depth)) = block {
                    match depth {
                        0 => return None,
                        1 => {
                            found.push(start..at + 1);
                            block = None;
                        }
                        _ => block = Some((start, depth - 1)),
                    }
                }
                at += 1;
            }
            c if named(c) || c == b':' => {
                let mut end = at
                    + bytes[at..]
                        .iter()
                        .position(|c| !named(*c))
                        .unwrap_or(bytes.len() - at);
                let before = if at > 0 { bytes[at - 1] } else { b' ' };
                if c == b':' || bytes.get(end) == Some(&b':') {
                    // a prefixed name: its local part may carry dots, hyphens and escaped characters
                    while let Some(c) = bytes.get(end) {
                        match c {
                            b'\\' => end += 1,
                            c if !(named(*c) || matches!(c, b':' | b'-' | b'.' | b'%')) => break,
                            _ => {}
                        }
                        end += 1;
                    }
                    end = end.min(bytes.len());
                } else if before == b'@' {
                    // a language tag, hyphens included
                    end += bytes[end..]
                        .iter()
                        .position(|c| !(c.is_ascii_alphanumeric() || *c == b'-'))
                        .unwrap_or(bytes.len() - end);
                } else if matches!(before, b'?' | b'$') {
                    // a variable
                } else if block.is_none() && bytes[at..end].eq_ignore_ascii_case(b"service") {
                    block = Some((at, 0));
                } else if block.is_none()
                    && form.is_none()
                    && [&b"select"[..], b"ask", b"construct", b"describe"]
                        .iter()
                        .any(|word| bytes[at..end].eq_ignore_ascii_case(word))
                {
                    form = Some(at);
                }
                at = end;
            }
            _ => at += 1,
        }
    }
    match (block, form) {
        (None, Some(form)) => Some((form, found)),
        (None, None) if found.is_empty() => Some((0, found)),
        _ => None,
    }
}

/// The position of the `>` that closes the IRI opened by the `<` at `at`, as the standard writes an IRI (IRIREF):
/// allowed characters, or `\uXXXX` and `\UXXXXXXXX` escapes. `None`: this `<` is the operator.
///
/// No whitespace, no quote, no apostrophe. `?a<'x>'` is a comparison with a string for the bridge's parser: the
/// splitter does not read an IRI there. An IRI carrying an apostrophe is therefore not split: the query is refused,
/// never guessed. A backslash that does not open a `\u` escape is not an IRI either; an escape is one, as for the
/// parser.
pub(crate) fn iri_end(bytes: &[u8], at: usize) -> Option<usize> {
    let mut end = at + 1;
    loop {
        match *bytes.get(end)? {
            b'>' => return Some(end),
            b'\\' => {
                let digits = match bytes.get(end + 1)? {
                    b'u' => 4,
                    b'U' => 8,
                    _ => return None,
                };
                if !bytes
                    .get(end + 2..end + 2 + digits)?
                    .iter()
                    .all(u8::is_ascii_hexdigit)
                {
                    return None;
                }
                end += 2 + digits;
            }
            c if c <= b' '
                || matches!(c, b'<' | b'"' | b'\'' | b'{' | b'}' | b'|' | b'^' | b'`') =>
            {
                return None;
            }
            _ => end += 1,
        }
    }
}

/// A term returned by the remote instance, written for `VALUES`. Nothing it returns is copied without a check: the
/// rewritten text carries only constants. `Err(Some(reason))`: a readable term GreyCat would not read back (blank
/// node, `rdf:langString` literal without a language), a failure of the instance. `Err(None)`: an unreadable term.
///
/// The written text does not change how what surrounds it is read, however a parser reads it. An apostrophe
/// appears in it only escaped (`\'` in a string, `\u0027` in an IRI), no value
/// carries a carriage return or a line feed, and three quotes never follow one another. Each backslash opens a
/// two-character escape: read inside a long string opened earlier, the text does not close it; read inside a comment
/// or a short string, its first line feed ends them (see `values`).
fn written(term: &oxrdf::Term, out: &mut String) -> Result<(), Option<&'static str>> {
    let iri = |iri: &str, out: &mut String| {
        if iri.is_empty()
            || iri.bytes().any(|c| {
                matches!(
                    c,
                    b'<' | b'>' | b'"' | b'{' | b'}' | b'|' | b'^' | b'`' | b'\\'
                ) || c <= b' '
            })
        {
            return Err(None);
        }
        // No value from a source carries an engine IRI. Returned as the value of a predicate variable,
        // `<urn:greycat:words>` would make GreyCat start the word search during the computation, refused (403) to a
        // token that hides a predicate, and counted against its holder.
        if iri
            .get(..12)
            .is_some_and(|scheme| scheme.eq_ignore_ascii_case("urn:greycat:"))
        {
            return Err(Some(
                "returns an IRI of the urn:greycat: scheme (the engine's word search), which no instance returns as a value: /greycat/sparql does not write it. Use /sparql.",
            ));
        }
        out.push('<');
        out.push_str(&iri.replace('\'', "\\u0027"));
        out.push('>');
        Ok(())
    };
    match term {
        oxrdf::Term::NamedNode(node) => iri(node.as_str(), out),
        oxrdf::Term::BlankNode(_) => Err(Some(
            "returns blank nodes: /greycat/sparql cannot join them. Exclude them in the block (FILTER(!isBlank(?variable))), or use /sparql.",
        )),
        oxrdf::Term::Literal(literal) => {
            out.push('"');
            for c in literal.value().chars() {
                match c {
                    '"' => out.push_str("\\\""),
                    '\'' => out.push_str("\\'"),
                    '\\' => out.push_str("\\\\"),
                    '\n' => out.push_str("\\n"),
                    '\r' => out.push_str("\\r"),
                    c => out.push(c),
                }
            }
            out.push('"');
            match literal.language() {
                Some(language)
                    if !language.is_empty()
                        && language
                            .bytes()
                            .all(|c| c.is_ascii_alphanumeric() || c == b'-') =>
                {
                    out.push('@');
                    out.push_str(language);
                    Ok(())
                }
                Some(_) => Err(None),
                None if literal.datatype().as_str()
                    == "http://www.w3.org/2001/XMLSchema#string" =>
                {
                    Ok(())
                }
                // GreyCat refuses this literal (400): it is a response of the instance (502), which does not count
                // against a token's holder.
                None if matches!(
                    literal.datatype().as_str(),
                    "http://www.w3.org/1999/02/22-rdf-syntax-ns#langString"
                        | "http://www.w3.org/1999/02/22-rdf-syntax-ns#dirLangString"
                ) =>
                {
                    Err(Some(
                        "returns an rdf:langString or rdf:dirLangString literal without a language: /greycat/sparql cannot write it. Use /sparql.",
                    ))
                }
                None => {
                    out.push_str("^^");
                    iri(literal.datatype().as_str(), out)
                }
            }
        }
        #[allow(unreachable_patterns)]
        _ => Err(None),
    }
}

/// What prevents replacing a block: the remote instance (a `SERVICE SILENT` silences it, except `Failure::stops`).
enum Failed {
    Remote(Failure),
}

/// The message of a remote response the bridge cannot read. The parser's detail goes to the bridge's log, bounded and
/// without control characters: it quotes pieces of the response, which the instance writes as it pleases. Copied into
/// the response to the client, it would let the instance write the text of its choice into this bridge's messages.
pub fn unreadable(endpoint: &str, why: &dyn std::fmt::Display) -> Failure {
    let detail: String = why
        .to_string()
        .chars()
        .map(|c| if c.is_control() { ' ' } else { c })
        .take(300)
        .collect();
    crate::ops::warn(&format!("unreadable response from {endpoint}: {detail}"));
    Failure::remote(format!(
        "unreadable response from {endpoint} (the detail is in the bridge's log)"
    ))
}

/// What a readable response of the instance prevents from being written as `VALUES`: a response of the source, not
/// the client's fault. These are instance failures (502), which `SILENT` does not silence: the response would change
/// without any warning. Returned as 400 or 413, they would count against a token holder's address like refused tokens.
fn of_the_instance(why: String) -> Failed {
    Failed::Remote(Failure {
        why,
        status: 502,
        stops: true,
    })
}

/// A block's solutions, written as `VALUES` over its variables. `injected` counts the request's solutions.
fn values(
    body: &[u8],
    variables: &[&spargebra::term::Variable],
    injected: &mut usize,
    settings: &Settings,
    endpoint: &str,
) -> Result<String, Failed> {
    let unreadable = |why: &dyn std::fmt::Display| Failed::Remote(unreadable(endpoint, why));
    let sparesults::ReaderQueryResultsParserOutput::Solutions(solutions) =
        sparesults::QueryResultsParser::from_format(sparesults::QueryResultsFormat::Json)
            .for_reader(std::io::Cursor::new(body))
            .map_err(|e| unreadable(&e))?
    else {
        return Err(unreadable(&"no solutions"));
    };
    // The line feed first: for a parser that would read this text inside a comment or a short string, the comment ends
    // there, and the short string is an error. Nothing that follows can be read any other way.
    let mut out = String::from("\nVALUES (");
    for variable in variables {
        out.push_str(&format!("?{} ", variable.as_str()));
    }
    out.push_str(") {");
    for solution in solutions {
        let solution = solution.map_err(|e| unreadable(&e))?;
        *injected += 1;
        if (settings.injected_max > 0 && *injected > settings.injected_max)
            || (settings.rewritten_max > 0 && out.len() > settings.rewritten_max)
        {
            return Err(of_the_instance(format!(
                "{endpoint} returns too many solutions for /greycat/sparql: {} solutions at most (BRIDGE_FEDERATION_SOLUTIONS_MAX) and {} bytes of rewritten text at most (BRIDGE_FEDERATION_QUERY_TEXT_MAX_KIB). Make the block more selective, or use /sparql.",
                settings.injected_max, settings.rewritten_max
            )));
        }
        out.push_str("\n(");
        for variable in variables {
            match solution.get(variable.as_str()) {
                None => out.push_str("UNDEF"),
                Some(term) => written(term, &mut out).map_err(|why| match why {
                    Some(why) => of_the_instance(format!("{endpoint} {why}")),
                    None => unreadable(&"unexpected term"),
                })?,
            }
            out.push(' ');
        }
        out.push(')');
    }
    out.push_str(" } ");
    Ok(out)
}

/// Parses ahead, in a compute process, what `rewritten` will parse: the whole query, then each split block, parsed
/// alone under its prologue (see `protocol::read_ahead`). The same texts, parsed the same way: `rewritten` reuses them
/// without parsing them again.
pub fn read_ahead(text: &str, settings: &Settings) {
    if !has_word(text) {
        return;
    }
    let _ = crate::protocol::read_query(text, settings);
    let _ = relative_in_block(text, settings);
    if let Some((form, found)) = blocks(text) {
        for at in found {
            let _ = block(text, form, at, settings);
        }
    }
}

/// A `SERVICE` block parsed alone, under the query's prologue: its address, its `SILENT`, its pattern and the base IRI
/// come from the bridge's parser. `None`: splitting the text did not isolate a block.
fn block(
    text: &str,
    form: usize,
    at: std::ops::Range<usize>,
    settings: &Settings,
) -> Option<(
    oxrdf::NamedNode,
    bool,
    GraphPattern,
    Option<oxiri::Iri<String>>,
)> {
    let spargebra::Query::Select {
        pattern, base_iri, ..
    } = crate::protocol::read_query(
        &format!("{}SELECT * WHERE {{ {} }}", &text[..form], &text[at]),
        settings,
    )
    .ok()?
    else {
        return None;
    };
    let pattern = match pattern {
        GraphPattern::Project { inner, .. } => *inner,
        other => other,
    };
    match pattern {
        GraphPattern::Service {
            name: NamedNodePattern::NamedNode(name),
            inner,
            silent,
        } => Some((name, silent, *inner, base_iri)),
        _ => None,
    }
}

/// A pattern's `SERVICE` blocks, in text order, outside any other `SERVICE` block and outside expressions (a block
/// inside `EXISTS` is refused separately): the address of each (`?name` for a variable) and its `SILENT`.
pub fn services(pattern: &GraphPattern, out: &mut Vec<(String, bool)>) {
    match pattern {
        GraphPattern::Service { name, silent, .. } => out.push((
            match name {
                NamedNodePattern::NamedNode(name) => name.as_str().to_owned(),
                NamedNodePattern::Variable(name) => format!("?{}", name.as_str()),
            },
            *silent,
        )),
        GraphPattern::Join { left, right }
        | GraphPattern::LeftJoin { left, right, .. }
        | GraphPattern::Lateral { left, right }
        | GraphPattern::Union { left, right }
        | GraphPattern::Minus { left, right } => {
            services(left, out);
            services(right, out);
        }
        GraphPattern::Filter { inner, .. }
        | GraphPattern::Graph { inner, .. }
        | GraphPattern::Extend { inner, .. }
        | GraphPattern::OrderBy { inner, .. }
        | GraphPattern::Project { inner, .. }
        | GraphPattern::Distinct { inner }
        | GraphPattern::Reduced { inner }
        | GraphPattern::Slice { inner, .. }
        | GraphPattern::Group { inner, .. } => services(inner, out),
        GraphPattern::Bgp { .. } | GraphPattern::Path { .. } | GraphPattern::Values { .. } => {}
    }
}

/// A block's pattern as it leaves for its instance: each `SERVICE SILENT` block written inside it becomes an empty
/// group, a solution without bindings, which is what the standard returns when its instance does not answer. An inner
/// block sent as written would make an instance that follows `SERVICE` call this bridge back, without the mark. An
/// inner block that is not `SILENT` is refused earlier (`Shape::services_nested`): none is left here.
pub fn sent(pattern: &GraphPattern) -> GraphPattern {
    let mut pattern = pattern.clone();
    quieted(&mut pattern);
    pattern
}

fn quieted(pattern: &mut GraphPattern) {
    match pattern {
        GraphPattern::Service { .. } => {
            *pattern = GraphPattern::Bgp {
                patterns: Vec::new(),
            }
        }
        GraphPattern::Join { left, right }
        | GraphPattern::LeftJoin { left, right, .. }
        | GraphPattern::Lateral { left, right }
        | GraphPattern::Union { left, right }
        | GraphPattern::Minus { left, right } => {
            quieted(left);
            quieted(right);
        }
        GraphPattern::Filter { inner, .. }
        | GraphPattern::Graph { inner, .. }
        | GraphPattern::Extend { inner, .. }
        | GraphPattern::OrderBy { inner, .. }
        | GraphPattern::Project { inner, .. }
        | GraphPattern::Distinct { inner }
        | GraphPattern::Reduced { inner }
        | GraphPattern::Slice { inner, .. }
        | GraphPattern::Group { inner, .. } => quieted(inner),
        GraphPattern::Bgp { .. } | GraphPattern::Path { .. } | GraphPattern::Values { .. } => {}
    }
}

/// The `SERVICE` blocks of a parsed query, like `services`.
pub fn services_of(query: &spargebra::Query) -> Vec<(String, bool)> {
    let mut out = Vec::new();
    let (spargebra::Query::Select { pattern, .. }
    | spargebra::Query::Construct { pattern, .. }
    | spargebra::Query::Describe { pattern, .. }
    | spargebra::Query::Ask { pattern, .. }) = query;
    services(pattern, &mut out);
    out
}

/// The instances a query names only in `SERVICE SILENT` blocks: their failures are silenced.
///
/// Read from the query's algebra, not from splitting the text: a fake block written in a string does not make a block
/// that is not `SILENT` look like one.
pub fn silent_only(query: &spargebra::Query) -> Vec<String> {
    let read = services_of(query);
    let loud: Vec<&str> = read
        .iter()
        .filter(|(_, silent)| !silent)
        .map(|(name, _)| name.as_str())
        .collect();
    let mut quiet: Vec<String> = read
        .iter()
        .filter(|(name, silent)| *silent && !loud.contains(&name.as_str()))
        .map(|(name, _)| name.clone())
        .collect();
    quiet.dedup();
    quiet
}

/// True if the text carries, anywhere, what GreyCat would read as an IRI (`<`, then up to `>` no whitespace, no control
/// character, nor `<"{}|^` or backtick) and which contains an apostrophe or a backslash. These are the only two known
/// differences between how GreyCat and the splitter read an IRI.
fn odd_address(text: &str) -> bool {
    let bytes = text.as_bytes();
    bytes
        .iter()
        .enumerate()
        .filter(|(_, c)| **c == b'<')
        .any(|(at, _)| {
            let mut odd = false;
            for c in &bytes[at + 1..] {
                match c {
                    b'>' => return odd,
                    b'\'' | b'\\' => odd = true,
                    c if *c <= b' '
                        || matches!(c, b'<' | b'"' | b'{' | b'}' | b'|' | b'^' | b'`') =>
                    {
                        return false;
                    }
                    _ => {}
                }
            }
            false
        })
}

/// The GreyCat-native architecture's query in which each `SERVICE` block is replaced by its solutions, read from the
/// remote instance. `None`: nothing to rewrite, the text leaves as is. A `SERVICE SILENT` whose instance fails
/// becomes an empty group, as the standard says: a solution without bindings. Except for an identity refusal or the
/// call ceiling: the query fails (`Failure::stops`). `accept`: the formats the client accepts, checked before any
/// remote call. `identified`: the instances for which the client gave an identity, all called by a block.
pub fn rewritten(
    text: &str,
    settings: &Settings,
    remote: Option<&Remote>,
    accept: Option<&str>,
    identified: &[String],
) -> Result<Option<String>, Response> {
    let Some(remote) = remote.filter(|_| has_word(text)) else {
        return uncalled(identified, &[]).map(|()| None);
    };
    let refused = |why: &str| {
        crate::protocol::text(
            400,
            format!("federated query refused on /greycat/sparql: {why}"),
        )
    };
    let unsplit = "the bridge cannot isolate its SERVICE blocks. Use /sparql.";
    let Some((form, found)) = blocks(text) else {
        return Err(refused(unsplit));
    };
    // the algebra is read before the text leaves at all, even when splitting finds no block. A text the bridge's
    // parser cannot read, with no block split, leaves as is: GreyCat refuses it.
    let query = match crate::protocol::read_query(text, settings) {
        Ok(query) => query,
        Err(_) if found.is_empty() => return uncalled(identified, &[]).map(|()| None),
        Err(refusal) => return Err(refusal),
    };
    // a refused response format is refused before any remote call, and so is an identity without a block
    crate::protocol::format_refused(&query, accept)?;
    let shape = crate::shape::Shape::of_query(&query);
    // (before the identity check: a line for the inner block's instance would be reported there as having no block)
    if shape.services_nested > 0 {
        return Err(crate::protocol::text(400, NESTED));
    }
    let in_algebra = services_of(&query);
    uncalled(identified, &in_algebra)?;
    if found.is_empty() && in_algebra.is_empty() && shape.services_tested == 0 {
        return Ok(None);
    }
    // An IRI carrying an apostrophe or a backslash is read as an IRI by GreyCat and `spargebra`, not always by the
    // splitter. The splitter may then see a fake block written in a string and miss the real one at the same address:
    // comparing the blocks does not catch it. A federated query carrying one is refused. No instance address carries
    // one.
    if odd_address(text) {
        return Err(refused(
            "an IRI carrying an apostrophe or a backslash is not allowed in a federated query. Use /sparql.",
        ));
    }
    // the algebra of the whole query says where its blocks are: splitting the text must find the same ones, in the
    // same order, in the same number, with the same address and the same SILENT
    if shape.services_by_variable > 0 {
        return Err(crate::protocol::text(400, BY_VARIABLE));
    }
    // (its variables bound by the rest of the query are substituted there: the block is no longer an independent group)
    if shape.services_tested > 0 {
        return Err(crate::protocol::text(400, TESTED));
    }
    if shape.services_in_graph > 0 {
        return Err(crate::protocol::text(400, IN_GRAPH));
    }
    if shape.foreign_functions > 0 {
        return Err(crate::protocol::text(400, FUNCTION));
    }
    relative_in_block(text, settings)?;
    // (a block in the algebra and none in the split: refused here too)
    let Some(read) = found
        .iter()
        .map(|at| block(text, form, at.clone(), settings))
        .collect::<Option<Vec<_>>>()
    else {
        return Err(refused(unsplit));
    };
    if found.is_empty()
        || read
            .iter()
            .map(|(name, silent, ..)| (name.as_str().to_owned(), *silent))
            .collect::<Vec<_>>()
            != in_algebra
    {
        return Err(refused(unsplit));
    }
    // the computation starts: nothing that follows counts against the client
    crate::isolate::federated_calculation();
    let (mut out, mut last, mut injected) = (String::with_capacity(text.len()), 0, 0);
    for (at, (name, silent, inner, _)) in found.into_iter().zip(read) {
        let mut variables = Vec::new();
        inner.on_in_scope_variable(|variable| {
            if !variables.contains(&variable) {
                variables.push(variable);
            }
        });
        if variables.is_empty() {
            return Err(refused(
                "a SERVICE block without a variable cannot be replaced by its solutions. Use /sparql.",
            ));
        }
        // only a SELECT leaves for the remote instance, the same as on the embedded Oxigraph architecture. Without a base
        // IRI: the parser has already resolved relative IRIs, and `BASE <BRIDGE_PUBLIC_URL>` would tell each instance the
        // bridge's address.
        let asked = spargebra::Query::Select {
            dataset: None,
            pattern: sent(&inner),
            base_iri: None,
        }
        .to_string();
        let replaced = remote(name.as_str(), &asked)
            .map_err(Failed::Remote)
            .and_then(|fetched| {
                values(&fetched, &variables, &mut injected, settings, name.as_str())
            });
        out.push_str(&text[last..at.start]);
        match replaced {
            Ok(values) => out.push_str(&values),
            Err(Failed::Remote(failure)) if silent && !failure.stops => out.push_str(" { } "),
            Err(Failed::Remote(failure)) => return Err(failure.response()),
        }
        last = at.end;
    }
    out.push_str(&text[last..]);
    if settings.rewritten_max > 0 && out.len() > settings.rewritten_max {
        // (the size comes from the solutions the instances returned: a failure of the instances, as in `values`)
        return Err(Failure { why: format!("the query rewritten with the solutions of its SERVICE blocks is {} bytes, the ceiling is {} (BRIDGE_FEDERATION_QUERY_TEXT_MAX_KIB). Make the blocks more selective, or use /sparql.", out.len(), settings.rewritten_max), status: 502, stops: true }.response());
    }
    Ok(Some(out))
}

#[cfg(test)]
mod tests {
    use super::*;

    /// The identity the request presents to this bridge is recognised under every spelling another instance could
    /// accept. Nothing else is: neither another account's password, nor another token, nor the other instance's own
    /// identity.
    #[test]
    fn the_identity_presented_here_is_recognised_under_any_spelling() {
        use base64::Engine;
        let encoded = |pair: &str| base64::engine::general_purpose::STANDARD.encode(pair);
        let basic = |pair: &str| format!("Basic {}", encoded(pair));
        let (pair, password) = (
            "reader:password-of-the-reader-0123456789",
            "password-of-the-reader-0123456789",
        );
        let reader = basic(pair);
        let here = |value: &str| own_identity(value, Some(&reader));
        // the same value, up to the scheme's case and whitespace, without padding, without a scheme
        assert!(
            here(&reader)
                && here(&reader.replace("Basic ", "BASIC   "))
                && here(&format!(" {reader} "))
        );
        assert!(
            here(reader.trim_end_matches('='))
                && here(&encoded(pair))
                && here(&format!("Bearer {}", encoded(pair)))
        );
        // the password alone, under another scheme or none, under another name; a pair followed by a line ending or a space
        assert!(
            here(password)
                && here(&format!("Bearer {password}"))
                && here(&format!("Token {password}"))
        );
        assert!(here(&basic("intruder:password-of-the-reader-0123456789")) && here(pair));
        assert!(
            here(&basic(&format!("{pair}\n")))
                && here(&basic(&format!("{pair} ")))
                && here(&basic(&format!("{pair}\r\n")))
        );
        // one word among others, or cut by a space
        assert!(here(&format!("Basic something-else {}", encoded(pair))));
        let cut = encoded(pair);
        assert!(here(&format!("Basic {} {}", &cut[..20], &cut[20..])));
        // a token: with or without Bearer, under another scheme
        let token = "token-of-alice-token-of-alice";
        let presenting = |value: &str| own_identity(value, Some(&format!("Bearer {token}")));
        assert!(
            presenting(token)
                && presenting(&format!("bearer {token}\t"))
                && presenting(&format!("Token {token}"))
                && presenting(&format!("Basic {token}"))
        );
        // the rest passes: another account's password, another token, B's own identity, a scheme alone
        for other in [
            basic("writer:password-of-the-writer-0123456"),
            "password-of-the-writer-0123456".to_owned(),
            "Bearer other-token".to_owned(),
            basic("reader:password-of-b-0123456789"),
            "Basic eA==".to_owned(),
            "Basic".to_owned(),
            "Bearer".to_owned(),
            "reader".to_owned(),
        ] {
            assert!(!here(&other) && !presenting(&other), "{other}");
        }
        // without a presented header, there is nothing to compare
        assert!(!own_identity(&reader, None));
    }

    /// The presented secret is found in the value whatever its spelling: in quotes, followed by a semicolon, `Bearer:`
    /// stuck on, an unencoded pair under another name or none, base64 of the password alone, URL-alphabet base64 with
    /// or without padding. Another secret is not found there.
    #[test]
    fn the_presented_secret_is_found_in_any_spelling() {
        use base64::Engine;
        let (standard, url, bare) = (
            &base64::engine::general_purpose::STANDARD,
            &base64::engine::general_purpose::URL_SAFE,
            &base64::engine::general_purpose::URL_SAFE_NO_PAD,
        );
        let password = "~?>a phrase a human chose, 0123456789";
        let pair = format!("carol:{password}");
        let carol = format!("Basic {}", standard.encode(&pair));
        assert_ne!(url.encode(&pair), standard.encode(&pair));
        let here = |value: &str| own_identity(value, Some(&carol));
        for value in [
            format!("\"{carol}\""),
            format!("\"{password}\""),
            format!("{carol};"),
            format!("Basic bob:{password}"),
            format!("Basic :{password}"),
            format!("Basic {}", standard.encode(password)),
            format!("Basic {}", url.encode(&pair)),
            format!("Basic {}", bare.encode(&pair)),
            format!("Basic {}", bare.encode(format!("bob:{password}"))),
            format!("x={};", url.encode(password)),
        ] {
            assert!(here(&value), "{value}");
        }
        let token = "token-of-alice-token-of-alice";
        let presenting = |value: &str| own_identity(value, Some(&format!("Bearer {token}")));
        for value in [
            format!("\"Bearer {token}\""),
            format!("Bearer {token};"),
            format!("Bearer:{token}"),
            format!("Basic {}", url.encode(format!("x:{token}"))),
        ] {
            assert!(presenting(&value), "{value}");
        }
        // another secret, under the same spellings, is not there
        let other = "~?>another phrase, 9876543210";
        for value in [
            format!("\"{other}\""),
            format!("Basic bob:{other}"),
            format!("Basic {}", url.encode(format!("carol:{other}"))),
            "\"Bearer token-of-bob\"".to_string(),
        ] {
            assert!(!here(&value) && !presenting(&value), "{value}");
        }
    }

    /// A relative IRI written in a block is refused; a full IRI, or one resolved by the client's BASE, passes, and so
    /// does a relative IRI outside the blocks.
    #[test]
    fn a_relative_address_in_a_block_is_refused() {
        let settings = Settings {
            base_iri: Some("https://bridge-a.internal.example/sparql".into()),
            ..Settings::default()
        };
        let checked = |text: &str| {
            relative_in_block(text, &settings).map_err(|refused| {
                (
                    refused.status,
                    String::from_utf8_lossy(&refused.body).into_owned(),
                )
            })
        };
        for text in [
            "SELECT * { SERVICE <http://b/sparql> { ?s <relative> ?o } }",
            "SELECT * { SERVICE <http://b/sparql> { ?s ?p <> } }",
            "SELECT * { SERVICE <http://b/sparql> { ?s ?p ?o FILTER(?o = <#x>) } }",
            "PREFIX r: <folder/> SELECT * { SERVICE <http://b/sparql> { ?s r:p ?o } }",
            "BASE <relative/> SELECT * { SERVICE <http://b/sparql> { ?s <x> ?o } }",
            "SELECT * { ?a ?b ?c OPTIONAL { SERVICE SILENT <http://b/sparql> { ?s </path> ?o } } }",
        ] {
            let (status, said) = checked(text).unwrap_err();
            assert!(
                status == 400 && said == RELATIVE_REFUSED && !said.contains("bridge-a"),
                "{text}: {status} {said}"
            );
        }
        for text in [
            "SELECT * { SERVICE <http://b/sparql> { ?s <http://example.org/p> ?o } }",
            "BASE <http://example.org/> SELECT * { SERVICE <http://b/sparql> { ?s <relative> ?o } }",
            "SELECT * { ?s <relative> ?o SERVICE <http://b/sparql> { ?s <http://example.org/p> ?x } }",
            "SELECT * { ?s <relative> ?o }",
        ] {
            assert!(checked(text).is_ok(), "{text}");
        }
        // without BRIDGE_PUBLIC_URL, nothing to do: the parser itself refuses a relative IRI
        assert!(
            relative_in_block(
                "SELECT * { SERVICE <http://b/sparql> { ?s <relative> ?o } }",
                &Settings::default()
            )
            .is_ok()
        );
    }

    #[test]
    fn an_address_is_compared_once_normalised() {
        assert_eq!(
            normalised("HTTPS://Instance-A.example/greycat/sparql").unwrap(),
            "https://instance-a.example:443/greycat/sparql"
        );
        assert_eq!(
            normalised("http://10.0.0.2:8000/sparql").unwrap(),
            "http://10.0.0.2:8000/sparql"
        );
        assert_eq!(normalised("http://[::1]:81").unwrap(), "http://[::1]:81/");
        assert_eq!(
            normalised("http://[::1]/sparql").unwrap(),
            "http://[::1]:80/sparql"
        );
        for odd in [
            "ftp://a/sparql",
            "http://u:p@a/sparql",
            "http://a/sparql?x=1",
            "http://a/sparql#f",
            "http://a/x/../sparql",
            "http://a/./sparql",
            "http:///sparql",
            "sparql",
            "http://a:x/sparql",
            "http://a:99999/s",
        ] {
            assert!(normalised(odd).is_err(), "{odd}");
        }
        let private = [".private.example".to_owned()];
        let instances = Instances::read(
            " https://a.example/greycat/sparql , http://b.private.example:8000/greycat/sparql ",
            Some("https://a.example/sparql"),
            10,
            false,
            &private,
            60,
        )
        .unwrap();
        assert_eq!(
            instances.listed,
            [
                "https://a.example:443/greycat/sparql",
                "http://b.private.example:8000/greycat/sparql"
            ]
        );
        assert_eq!(
            instances.own,
            [
                "https://a.example:443/greycat/sparql",
                "https://a.example:443/sparql"
            ]
        );
        assert!(
            Instances::read(
                "https://a.example/sparql,ftp://b/",
                None,
                10,
                false,
                &[],
                60
            )
            .unwrap_err()
            .contains("ftp://b/")
        );
        assert!(Instances::read(" , ", None, 10, false, &[], 60).is_err());
        // fail fast: an unreadable own address stops the start-up, instead of being forgotten
        assert!(
            Instances::read(
                "https://b.example/sparql",
                Some("urn:bridge:me"),
                10,
                false,
                &[],
                60
            )
            .unwrap_err()
            .starts_with("BRIDGE_PUBLIC_URL: urn:bridge:me: ")
        );
    }

    /// Without a private suffix, an `http` instance named by a host name is refused: only private IPv4 addresses are
    /// exempt from `https`. A suffix exempts only the names that end with it, dot included.
    #[test]
    fn a_name_is_private_only_by_a_suffix_of_the_setting() {
        let refused = |list: &str, private: &[String]| {
            Instances::read(list, None, 10, false, private, 60).unwrap_err()
        };
        for name in [
            "http://bridge.private.example/sparql",
            "http://bridge/sparql",
            "http://localhost/sparql",
        ] {
            assert!(
                refused(name, &[]).contains("BRIDGE_FEDERATION_PRIVATE_SUFFIXES"),
                "{name}"
            );
        }
        assert!(
            Instances::read(
                "http://10.0.0.2/sparql,http://127.0.0.1:81/sparql,http://192.168.1.2/sparql",
                None,
                10,
                false,
                &[],
                60
            )
            .is_ok()
        );
        let private = private_suffixes(Some(".private.example, .svc.cluster.local")).unwrap();
        assert_eq!(private, [".private.example", ".svc.cluster.local"]);
        assert!(Instances::read("http://bridge.private.example/sparql,http://a.b.private.example:81/sparql,http://bridge.ns.svc.cluster.local/sparql", None, 10, false, &private, 60).is_ok());
        for open in [
            "http://private.example/sparql",
            "http://bridge.private.example.elsewhere.example/sparql",
            "http://bridgeprivate.example/sparql",
            "http://11.0.0.1/sparql",
            "http://[fd00::1]/sparql",
        ] {
            assert!(refused(open, &private).contains("https"), "{open}");
        }
    }

    /// The setting's form is strict: any deviation stops the start-up, quoting the value at fault.
    #[test]
    fn the_private_suffixes_have_a_strict_form() {
        assert_eq!(private_suffixes(None).unwrap(), Vec::<String>::new());
        assert_eq!(
            private_suffixes(Some(".a.example")).unwrap(),
            [".a.example"]
        );
        assert_eq!(
            private_suffixes(Some(".x-1.a2.example")).unwrap(),
            [".x-1.a2.example"]
        );
        let long = format!(".{}.example", "a".repeat(64));
        for wrong in [
            "a.example",
            ".example",
            ".",
            "",
            ".a.example,",
            ",.a.example",
            ".A.example",
            ".a..example",
            ".a.example.",
            ".-a.example",
            ".a-.example",
            ".a_b.example",
            ".é.example",
            ".a.example/x",
            ".a.example:80",
            "*.a.example",
            ". a.example",
            long.as_str(),
        ] {
            let said = private_suffixes(Some(wrong)).unwrap_err();
            assert!(
                said.starts_with("BRIDGE_FEDERATION_PRIVATE_SUFFIXES: "),
                "{wrong}: {said}"
            );
        }
    }

    /// Each refusal happens before any network exit: these addresses lead nowhere, and nothing calls them.
    #[test]
    fn a_call_is_refused_before_any_network_exit() {
        let instances = Arc::new(
            Instances::read(
                "http://b.invalid/greycat/sparql",
                Some("http://a.invalid/sparql"),
                10,
                true,
                &[],
                60,
            )
            .unwrap(),
        );
        let (before, failed) = (
            CALLS_HERE.load(Ordering::Relaxed),
            FAILURES_HERE.load(Ordering::Relaxed),
        );
        let remote = instances.session(Vec::new(), false, Arc::default());
        let refused = |answer: Result<Fetched, Failure>, word: &str| {
            let Err(failure) = answer else {
                panic!("{word}: call not refused")
            };
            // a request refused by the bridge, 400, and the refusal is silenced inside SILENT
            assert!(
                failure.why.contains(word) && failure.status == 400 && !failure.stops,
                "{failure:?}"
            );
        };
        refused(
            remote("http://elsewhere.invalid/sparql", "ASK {}"),
            "BRIDGE_FEDERATION_INSTANCES",
        );
        refused(
            remote("http://b.invalid/greycat/sparql/", "ASK {}"),
            "BRIDGE_FEDERATION_INSTANCES",
        );
        refused(
            remote("http://b.invalid/greycat/sparql?x", "ASK {}"),
            "parameters",
        );
        refused(
            remote("http://A.invalid:80/greycat/sparql", "ASK {}"),
            "endpoint itself",
        );
        refused(
            instances.session(Vec::new(), true, Arc::default())(
                "http://b.invalid/greycat/sparql",
                "ASK {}",
            ),
            "loop",
        );
        assert!(
            CALLS_HERE.load(Ordering::Relaxed) - before >= 5
                && FAILURES_HERE.load(Ordering::Relaxed) - failed >= 5
        );
    }

    #[test]
    fn the_blocks_are_found_outside_strings_addresses_and_comments() {
        let found = |text: &str| {
            blocks(text).map(|(form, found)| {
                (
                    form,
                    found
                        .into_iter()
                        .map(|block| text[block].to_owned())
                        .collect::<Vec<_>>(),
                )
            })
        };
        let text = "PREFIX service: <http://example.org/service#> # SERVICE <x> { }\nSELECT * { ?service service:p \"SERVICE <x> {\" . <http://example.org/SERVICE> ?p '''a } SERVICE'''@service FILTER(?a<3) service <http://b/s> { ?s ?p \"}\" { SERVICE <c> { } } } OPTIONAL { SERVICE SILENT service:x {} } }";
        let (form, both) = found(text).unwrap();
        assert_eq!(&text[form..form + 6], "SELECT");
        assert_eq!(
            both,
            [
                "service <http://b/s> { ?s ?p \"}\" { SERVICE <c> { } } }",
                "SERVICE SILENT service:x {}"
            ]
        );
        assert_eq!(
            found("SELECT * { ?s <http://example.org/service> ?service }")
                .unwrap()
                .1
                .len(),
            0
        );
        // a text the splitter cannot follow is refused, never guessed
        for odd in [
            "SELECT * { SERVICE <x> { ?s ?p ?o ",
            "SELECT * { SERVICE <x> } {",
            "SELECT * { SERVICE <x> { \"a } }",
            "SERVICE <x> { }",
        ] {
            assert!(found(odd).is_none(), "{odd}");
        }
        assert!(has_word("select * { sErViCe <x> {} }") && !has_word("SELECT * { ?s ?p ?o }"));
    }

    /// The splitter reads an IRI as the standard does, without whitespace, quote or apostrophe, and with its `\u`
    /// escapes. `<'x>` is the comparison with a string, as for the bridge's parser.
    #[test]
    fn an_address_is_cut_as_the_grammar_writes_it() {
        let found = |text: &str| {
            blocks(text).map(|(_, found)| {
                found
                    .into_iter()
                    .map(|block| text[block].to_owned())
                    .collect::<Vec<_>>()
            })
        };
        // the string `'x>'` hides the fake block: only the real one is found
        let text = "SELECT * { ?s ?p ?a FILTER(?a<'x>') SERVICE <http://r/s> { ?x ?p ?y } FILTER(?a != 'SERVICE SILENT <http://r/s> { }') }";
        assert_eq!(found(text).unwrap(), ["SERVICE <http://r/s> { ?x ?p ?y }"]);
        // a \u escape in an IRI: the IRI continues, and its `#` does not open a comment
        let text =
            "SELECT * { <http://example.org/\\u0041#> ?p ?o . SERVICE <http://r/s> { ?x ?p ?y } }";
        assert_eq!(found(text).unwrap(), ["SERVICE <http://r/s> { ?x ?p ?y }"]);
        for (text, at) in [
            ("<a>", Some(2)),
            ("<a\\U0001F600b>", Some(13)),
            ("<'x>", None),
            ("<a b>", None),
            ("<a\\x>", None),
            ("<a\\u00>", None),
            ("<a\"b>", None),
            ("<a\rb>", None),
            ("<a", None),
        ] {
            assert_eq!(iri_end(text.as_bytes(), 0), at, "{text}");
        }
    }

    /// What GreyCat reads as an IRI with an apostrophe or a backslash, anywhere in the text. A comparison followed by a
    /// space is not one.
    #[test]
    fn an_address_odd_for_the_cutting_is_seen_anywhere() {
        for odd in [
            "?s <http://example.org/a'b> ?o",
            "FILTER(?a<'x>')",
            "'<a\\u0041>'",
            "# <a'>",
            "<<a'>",
        ] {
            assert!(odd_address(odd), "{odd}");
        }
        for plain in [
            "?s <http://example.org/ab> ?o",
            "FILTER(?a < 'x' && ?b > 'y')",
            "FILTER(?a<?b && 'x' > ?c)",
            "<a' b>",
            "<a'",
            "'x' < \"y'>\"",
        ] {
            assert!(!odd_address(plain), "{plain}");
        }
    }

    /// `silent_only` reads the algebra. A fake SILENT block in a string silences nothing.
    #[test]
    fn what_is_silent_is_read_on_the_algebra() {
        let read = |text: &str| crate::protocol::read_query(text, &Settings::default()).unwrap();
        let text = "SELECT * WHERE { ?s ?p ?a FILTER(?a<'x>') MINUS { SERVICE <http://r/s> { ?s ?h2 ?h3 } } FILTER(?a != '''SERVICE SILENT <http://r/s> { ?x ?y ?z }''') # '''\n}";
        assert!(silent_only(&read(text)).is_empty());
        assert_eq!(
            silent_only(&read(
                "SELECT * { SERVICE SILENT <http://r/s> { ?a ?b ?c } OPTIONAL { SERVICE SILENT <http://t/s> { ?a ?b ?d } } SERVICE <http://t/s> { ?a ?b ?e } }"
            )),
            ["http://r/s"]
        );
        // in text order, a union, a MINUS and a subquery included
        let query = read(
            "SELECT * { { SERVICE <http://a/s> { ?a ?b ?c } } UNION { ?a ?p ?b MINUS { SERVICE SILENT <http://b/s> { ?a ?b ?c } } } { SELECT ?c { SERVICE <http://c/s> { ?a ?b ?c } } } BIND(1 AS ?z) SERVICE ?v { ?a ?b ?c } }",
        );
        assert_eq!(
            services_of(&query),
            [
                ("http://a/s".to_owned(), false),
                ("http://b/s".to_owned(), true),
                ("http://c/s".to_owned(), false),
                ("?v".to_owned(), false)
            ]
        );
    }

    #[test]
    fn a_term_of_the_other_instance_is_written_as_a_constant_or_refused() {
        let text = |term: oxrdf::Term| {
            let mut out = String::new();
            written(&term, &mut out).map(|()| out)
        };
        assert_eq!(
            text(oxrdf::NamedNode::new_unchecked("http://example.org/a").into()).unwrap(),
            "<http://example.org/a>"
        );
        assert_eq!(
            text(oxrdf::Literal::new_simple_literal("a\"b\\c\nd").into()).unwrap(),
            "\"a\\\"b\\\\c\\nd\""
        );
        // no raw apostrophe, line feed or carriage return, never three quotes
        assert_eq!(
            text(
                oxrdf::Literal::new_simple_literal("''') GRAPH <urn:s> { ?s ?p ?o } #\r\"\"\"")
                    .into()
            )
            .unwrap(),
            "\"\\'\\'\\') GRAPH <urn:s> { ?s ?p ?o } #\\r\\\"\\\"\\\"\""
        );
        assert_eq!(
            text(oxrdf::NamedNode::new_unchecked("http://example.org/l'''a").into()).unwrap(),
            "<http://example.org/l\\u0027\\u0027\\u0027a>"
        );
        assert_eq!(
            text(oxrdf::Literal::new_language_tagged_literal_unchecked("chat", "fr-FR").into())
                .unwrap(),
            "\"chat\"@fr-FR"
        );
        assert_eq!(
            text(oxrdf::Literal::from(3).into()).unwrap(),
            "\"3\"^^<http://www.w3.org/2001/XMLSchema#integer>"
        );
        // what would break out of the constant is never written
        assert_eq!(
            text(oxrdf::NamedNode::new_unchecked("http://example.org/a> } DROP ALL #").into()),
            Err(None)
        );
        assert_eq!(
            text(oxrdf::Literal::new_language_tagged_literal_unchecked("x", "fr } DROP").into()),
            Err(None)
        );
        assert_eq!(
            text(
                oxrdf::Literal::new_typed_literal(
                    "x",
                    oxrdf::NamedNode::new_unchecked("http://example.org/t> y")
                )
                .into()
            ),
            Err(None)
        );
        assert!(
            text(oxrdf::BlankNode::new_unchecked("b").into())
                .unwrap_err()
                .unwrap()
                .contains("blank nodes")
        );
        // a language-tagged literal without a language is never written
        for kind in ["langString", "dirLangString"] {
            let typed = oxrdf::Literal::new_typed_literal(
                "x",
                oxrdf::NamedNode::new_unchecked(format!(
                    "http://www.w3.org/1999/02/22-rdf-syntax-ns#{kind}"
                )),
            );
            assert!(
                text(typed.into())
                    .unwrap_err()
                    .unwrap()
                    .contains("without a language"),
                "{kind}"
            );
        }
        // no engine IRI (urn:greycat: scheme), neither as a value nor as a datatype
        for odd in [
            "urn:greycat:words",
            "urn:greycat:contains",
            "URN:GreyCat:words",
            "urn:greycat:",
            "urn:greycat:other",
        ] {
            assert!(
                text(oxrdf::NamedNode::new_unchecked(odd).into())
                    .unwrap_err()
                    .unwrap()
                    .contains("urn:greycat:"),
                "{odd}"
            );
            let typed =
                oxrdf::Literal::new_typed_literal("x", oxrdf::NamedNode::new_unchecked(odd));
            assert!(
                text(typed.into())
                    .unwrap_err()
                    .unwrap()
                    .contains("urn:greycat:"),
                "{odd}"
            );
        }
        assert_eq!(
            text(oxrdf::NamedNode::new_unchecked("urn:greycatx:words").into()).unwrap(),
            "<urn:greycatx:words>"
        );
        assert_eq!(
            text(oxrdf::NamedNode::new_unchecked("urn:grey").into()).unwrap(),
            "<urn:grey>"
        );
    }

    /// A marked request that carries a block is refused, wherever its text is. The word outside a block does not get it
    /// refused: a bridge never sends a block, but its texts may carry the word.
    #[test]
    fn a_marked_request_is_refused_only_with_a_block() {
        for text in [
            &b"SELECT * { SERVICE <http://b/s> { ?s ?p ?o } }"[..],
            b"query=SELECT+*+%7B+%53ERVICE+%3Cx%3E+%7B%7D+%7D",
            b"SELECT * { sErViCe SILENT <x> { } }",
        ] {
            assert!(
                relayed_with_a_block(true, false, "/greycat/sparql", text)
                    .is_some_and(|said| said.contains("loop")),
                "{text:?}"
            );
            assert!(
                relayed_with_a_block(false, false, "/greycat/sparql", text).is_none(),
                "{text:?}"
            );
        }
        assert!(
            relayed_with_a_block(
                true,
                false,
                "/sparql?query=SELECT%20*%20%7B%20SERVICE%20%3Cx%3E%20%7B%7D%20%7D",
                b""
            )
            .is_some()
        );
        for text in [
            &b"SELECT * { ?s <http://schema.org/serviceType> ?service }"[..],
            b"PREFIX s: <http://example.org/> SELECT * { ?s s:service 'SERVICE <x> { }' } # SERVICE",
        ] {
            assert!(
                relayed_with_a_block(true, false, "/sparql", text).is_none(),
                "{text:?}"
            );
        }
    }

    /// A request reserves one call per SERVICE block of its text, sixteen at most, wherever the text is: raw body, form,
    /// address. A request without the word reserves nothing.
    #[test]
    fn a_request_reserves_one_call_per_block_service() {
        assert_eq!(calls_wanted("/sparql", b"SELECT * { ?s ?p ?o }"), 0);
        assert!(!may_call("/sparql", b"SELECT * { ?s ?p ?o }"));
        assert_eq!(
            calls_wanted("/sparql", b"SELECT * { SERVICE <http://b/s> { ?s ?p ?o } }"),
            1
        );
        // the word outside a block: IRI, prefixed name, variable, string, comment
        assert_eq!(calls_wanted("/sparql", b"PREFIX service: <http://example.org/service#> SELECT ?service { ?s <http://schema.org/serviceType> service:x FILTER(?o != 'SERVICE <x> {}') } # service"), 0);
        assert_eq!(calls_wanted("/sparql", b"SELECT * { service <x> { } SERVICE SILENT <y> { } OPTIONAL { sErViCe <z> { SERVICE SILENT <t> { } } } }"), 3);
        assert_eq!(
            calls_wanted(
                "/sparql?query=SELECT%20*%20%7B%20%53ERVICE%20%3Cx%3E%20%7B%7D%20%7D",
                b""
            ),
            1
        );
        assert_eq!(
            calls_wanted(
                "/sparql",
                b"query=SELECT+*+%7B+%53ERVICE+%3Cx%3E+%7B%7D+SERVICE+%3Cy%3E+%7B%7D+%7D"
            ),
            2
        );
        // a text the splitter does not read as the parser does counts its words: never fewer than its blocks
        assert_eq!(
            calls_wanted(
                "/sparql",
                b"SELECT * { <http://example.org/a'b> ?p ?o . SERVICE <x> { } FILTER(?o != 'service') }"
            ),
            2
        );
        assert_eq!(
            calls_wanted("/sparql", b"SELECT * { SERVICE <x> { ?s ?p \"a } }"),
            1
        );
        let many = format!(
            "SELECT * {{ {} }}",
            (0..40)
                .map(|n| format!("SERVICE <http://b/{n}> {{ ?s ?p ?o }}"))
                .collect::<Vec<_>>()
                .join(" ")
        );
        assert_eq!(calls_wanted("/sparql", many.as_bytes()), CALLS_MAX);
    }
}
