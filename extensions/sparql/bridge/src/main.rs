//! SPARQL endpoint in front of GreyCat. The SPARQL engine is Oxigraph's. GreyCat stores the triples
//! and answers simple lookups.
//!
//! Settings, from the environment:
//! - `GREYCAT_URL`: GreyCat's address, over the private network;
//! - `GREYCAT_USER`, `GREYCAT_PASSWORD`: the GreyCat account the bridge reads with;
//! - `GREYCAT_WRITE_USER`, `GREYCAT_WRITE_PASSWORD`: the GreyCat account it writes with.
//!   Without them, the bridge only reads;
//! - `SPARQL_USER`, `SPARQL_PASSWORD`: the account required from the bridge's clients (none: open access);
//! - `SPARQL_WRITE_USER`, `SPARQL_WRITE_PASSWORD`: the account required to write. Without them, the
//!   read account is enough;
//! - `SPARQL_ACCOUNTS`: further accounts, `name:right:password`, one per line or separated by
//!   semicolons. The right is `read` (read) or `write` (write);
//! - `BRIDGE_UNION_DEFAULT_GRAPH=1`: the default graph of a query is the union of all graphs;
//! - `BRIDGE_ENGINE=greycat`: queries are evaluated by GreyCat's SPARQL engine (the GreyCat-native
//!   architecture). The bridge is then only an HTTP front. Without this setting, Oxigraph's engine
//!   evaluates them (the embedded Oxigraph architecture);
//! - `BRIDGE_PUBLIC_URL`: the public address of the endpoint. A relative address written in a query is
//!   resolved against it. Without it, a relative address is refused;
//! - `BRIDGE_FEDERATION=1` and `BRIDGE_FEDERATION_INSTANCES`: the bridge may query the instances in this list
//!   (`SERVICE`), with the identity the client gives for each one (`SPARQL-Service-Authorization`), never with
//!   the `Authorization` header it received. Off by default: it is an outbound path from the bridge to other machines.
//!   See `federation.rs`;
//! - `BRIDGE_TRACE_GREYCAT_CALLS=1`: every call to GreyCat is written to the log;
//! - `PORT`: listening port, 8080 by default.
//!
//! The production settings (maximum duration of a query, ceilings, sizes) are described in
//! `config.rs`: `BRIDGE_REQUEST_TIMEOUT_SECONDS`, `BRIDGE_GREYCAT_CALLS_MAX`, `BRIDGE_RESPONSE_MAX_MIB` and the others.
//!
//! Connections are held by `hyper`, on a single thread (see `listen.rs`): a slow or silent connection
//! costs no worker. A request is authenticated before its body is read. Its body is read within a maximum
//! size and duration. It is then handed to a worker through a bounded queue.
//!
//! `GET /` always answers 200: the bridge is running. `GET /health` answers 200 if GreyCat answers the bridge, 503 otherwise.
//! `GET /metrics` returns the bridge's counters in the Prometheus text format.
//!
//! Every response carries the `X-Request-Id` header. The same identifier is in the log. A response is
//! gzip-compressed when the client accepts it. On the shutdown signal, the bridge lets the requests in progress finish.
//!
//! Every request leaves one line in the log: its status, the number of calls to GreyCat,
//! the number of triples read and its duration.

mod cli;
mod config;
mod dataset;
mod federation;
mod greycat;
mod isolate;
mod listen;
mod mem;
mod ops;
mod overlay;
mod parse;
mod protocol;
mod shape;
mod source;
mod tokens;
mod update;

#[global_allocator]
static ALLOCATOR: mem::Counting = mem::Counting;

use base64::Engine;
use protocol::{Request, Settings, Writing, answer};
use std::env;
use std::io::Read;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

/// Resolves a name for an outbound request from the bridge (`LOAD`), and refuses any address that is not public:
/// the machine itself, a private network, a link-local address. Without this, anyone who can write makes the
/// bridge read the services on its private network, GreyCat included. The same resolution is used to connect: a name
/// that changes address between the check and the call does not get through.
fn public_only(name: &str) -> std::io::Result<Vec<std::net::SocketAddr>> {
    use std::net::{IpAddr, ToSocketAddrs};
    let private = |address: &IpAddr| match address {
        IpAddr::V4(a) => {
            let o = a.octets();
            a.is_loopback() || a.is_private() || a.is_link_local() || a.is_unspecified() || a.is_broadcast() || a.is_multicast()
                || o[0] == 0                                   // "this network"
                || (o[0] == 100 && (o[1] & 0xc0) == 64)        // shared between carriers
                || (o[0] == 192 && o[1] == 0 && o[2] == 0)     // IETF protocol assignments
                || (o[0] == 192 && o[1] == 0 && o[2] == 2) || (o[0] == 198 && o[1] == 51 && o[2] == 100) || (o[0] == 203 && o[1] == 0 && o[2] == 113) // documentation
                || (o[0] == 198 && (o[1] & 0xfe) == 18)        // benchmarking
                || o[0] >= 240 // reserved
        }
        IpAddr::V6(a) => {
            let s = a.segments();
            a.is_loopback() || a.is_unspecified() || a.is_multicast() || a.to_ipv4_mapped().is_some()
                || (s[0] & 0xfe00) == 0xfc00                   // unique local
                || (s[0] & 0xffc0) == 0xfe80                   // link local
                || (s[0] & 0xffc0) == 0xfec0                   // site local, deprecated
                || (s[0] == 0x64 && s[1] == 0xff9b)            // NAT64: an IPv4 address behind it
                || s[0] == 0x2002                              // 6to4: an IPv4 address inside it
                || (s[0] == 0x2001 && s[1] == 0)               // Teredo: an IPv4 address inside it
                || (s[0] == 0x100 && s[1..4].iter().all(|part| *part == 0)) // discard only
                || (s[0] == 0x2001 && s[1] == 2 && s[2] == 0)  // benchmarking
                || (s[0] == 0x2001 && s[1] == 0xdb8)           // documentation
                || (s[0] == 0x3fff && (s[1] & 0xf000) == 0)    // documentation, 3fff::/20
                || s[..6].iter().all(|part| *part == 0) // IPv4-compatible, deprecated
        }
    };
    let found: Vec<_> = name.to_socket_addrs()?.collect();
    if found.is_empty() || found.iter().any(|address| private(&address.ip())) {
        return Err(std::io::Error::new(
            std::io::ErrorKind::PermissionDenied,
            format!(
                "{name} is not a public address: outbound request refused (BRIDGE_TEST_PRIVATE_LOAD_TARGETS)"
            ),
        ));
    }
    Ok(found)
}

/// The longest fetch of a `LOAD` document, and the longest wait for one byte from the server that serves it.
/// The fetch lasts 30 s at most: three windows of the minimum rate. With 120 s, four clients whose server sends
/// at the minimum rate (`FETCH_RATE_MIN`) would hold the `LOAD` slots for two minutes, renewable. A 100 MiB
/// document, what the memory of one request can read, needs a server that serves at least 3.4 MiB per second.
const FETCH_TIME: Duration = Duration::from_secs(30);
const FETCH_SILENCE: Duration = Duration::from_secs(10);
/// The rate below which the fetch of a `LOAD` document is cut: 64 KiB per second over the last
/// `FETCH_SILENCE` seconds (a sliding window), once the first `FETCH_SILENCE` seconds have passed. An honest server
/// serves much faster. A server that sends one byte per second is cut after ten seconds, without holding the
/// request for two minutes. The bridge's HTTP client decompresses nothing, and a compressed response is refused: the
/// bytes counted are the network's. Counted as an average over decompressed bytes, 8 MiB of compressed whitespace
/// (a few KiB on the network), then one byte every 9 s, would hold a `LOAD` slot for 117 s.
const FETCH_RATE_MIN: u64 = 64 << 10;

/// `BRIDGE_TEST_PRIVATE_LOAD_TARGETS=1`, read by `Config::read` (refused on the platform), in the bridge as in each
/// compute process: `LOAD` may then read private addresses.
static PRIVATE_LOAD_TARGETS: AtomicBool = AtomicBool::new(false);

/// The `LOAD` HTTP client: it lasts no longer than the request nor than `FETCH_TIME`, waits at most
/// `FETCH_SILENCE` for one byte, and only goes to public addresses, unless a setting says otherwise (`BRIDGE_TEST_PRIVATE_LOAD_TARGETS=1`, for
/// tests). `SERVICE` has its own, bounded to its list of instances (`federation.rs`).
/// The fetch runs under the request's deadline (`Bridge::handle` runs the read-ahead under
/// `source::under_deadline`). Without it, a slow document would hold the request for two minutes.
fn outbound() -> Result<ureq::Agent, String> {
    let time = source::time_left(FETCH_TIME).map_err(|e| e.0)?;
    // no proxy read from the environment: the checked resolution is that of the requested address
    let config = ureq::Agent::config_builder()
        .timeout_global(Some(time))
        .timeout_connect(Some(FETCH_SILENCE))
        .timeout_recv_response(Some(FETCH_SILENCE))
        .timeout_per_read(Some(FETCH_SILENCE))
        .max_redirects(3)
        .proxy(None)
        .build();
    Ok(if PRIVATE_LOAD_TARGETS.load(Ordering::Relaxed) {
        config.into()
    } else {
        ureq::Agent::with_parts(
            config,
            ureq::unversioned::transport::DefaultConnector::default(),
            PublicOnly,
        )
    })
}

/// The `LOAD` resolution: `public_only` for every connection, redirects included.
#[derive(Debug)]
struct PublicOnly;

impl ureq::unversioned::resolver::Resolver for PublicOnly {
    fn resolve(
        &self,
        uri: &ureq::http::Uri,
        _: &ureq::config::Config,
        timeout: ureq::unversioned::transport::NextTimeout,
    ) -> Result<ureq::unversioned::resolver::ResolvedSocketAddrs, ureq::Error> {
        let (Some(scheme), Some(authority)) = (uri.scheme(), uri.authority()) else {
            return Err(ureq::Error::BadUri(uri.to_string()));
        };
        let name = ureq::unversioned::resolver::DefaultResolver::host_and_port(scheme, authority)
            .ok_or_else(|| ureq::Error::BadUri(uri.to_string()))?;
        let mut found = self.empty();
        let wait = (*timeout.after).min(FETCH_SILENCE);
        // beyond the room ureq keeps (16 addresses), the rest are dropped: all of them have been checked
        for address in resolved_within(name, wait, |name| public_only(&name))? {
            if found.try_push(address).is_err() {
                break;
            }
        }
        Ok(found)
    }
}

/// Runs the name resolution of a `LOAD` (`resolve`, blocking in the system's resolver) in its own thread, and waits for
/// it at most `wait`. A name server that does not answer would otherwise hold the request until its own deadline
/// (300 s by default). Beyond `wait`, the request fails as a resolution timeout; the thread ends when the system's
/// resolver gives up, and holds nothing but itself.
/// An abandoned resolution frees its `LOAD` slot (half of `BRIDGE_CONCURRENT_REQUESTS`) while its thread lives on: a
/// writer that retries can leave several threads per slot. The bound is the number of slots times the system
/// resolver's own timeout divided by `wait` (10 s at most).
fn resolved_within<F>(
    name: String,
    wait: Duration,
    resolve: F,
) -> Result<Vec<std::net::SocketAddr>, ureq::Error>
where
    F: FnOnce(String) -> std::io::Result<Vec<std::net::SocketAddr>> + Send + 'static,
{
    let (sent, received) = std::sync::mpsc::sync_channel(1);
    std::thread::Builder::new()
        .name("load-resolve".into())
        .spawn(move || {
            let _ = sent.send(resolve(name));
        })
        .map_err(ureq::Error::Io)?;
    match received.recv_timeout(wait) {
        Ok(found) => found.map_err(ureq::Error::Io),
        Err(_) => Err(ureq::Error::Timeout(ureq::Timeout::Resolve)),
    }
}

/// The address of a `LOAD` as the log and the error messages show it: scheme, host, port and path. The query and the
/// fragment may carry a signature, and a user name or password is refused before any request
/// (`update::load_address_refused`): neither reaches the log.
fn logged_address(address: &str) -> String {
    match address.parse::<ureq::http::Uri>() {
        Ok(uri) => format!(
            "{}://{}{}",
            uri.scheme_str().unwrap_or("?"),
            uri.authority()
                .map(|authority| authority.as_str().rsplit('@').next().unwrap_or(""))
                .unwrap_or(""),
            uri.path()
        ),
        Err(_) => "(an unreadable address)".into(),
    }
}

/// The refusal returned when an outbound request from the bridge fails. The detail (unknown name, private address, connection refused) goes
/// to the log: returned to the client, it would tell it which names exist on the bridge's private network.
fn unreachable_document(address: &str, error: &ureq::Error) -> String {
    let shown = logged_address(address);
    let detail = logged_error(address, error);
    ops::warn(&format!(
        "outbound request from the bridge to {shown} failed: {detail}"
    ));
    format!("{shown}: address unreachable or refused (the detail is in the bridge's log)")
}

/// The error of the HTTP client of a `LOAD` as the log shows it. Only the errors that carry no text from elsewhere are
/// written in full: an unreadable address, a malformed redirect or response can repeat an address other than the one
/// asked for (the `Location` of a redirect, with its signature), and are named by their kind only. The address asked
/// for is replaced by its logged form everywhere.
fn logged_error(address: &str, error: &ureq::Error) -> String {
    use ureq::Error::*;
    match error {
        StatusCode(_) | Timeout(_) | HostNotFound | RedirectFailed | ConnectionFailed
        | TooManyRedirects | BodyExceedsLimit(_) | LargeResponseHeader(..) | TlsRequired
        | BodyStalled | Tls(_) | Io(_) => error.to_string().replace(address, &logged_address(address)),
        BadUri(_) => "unreadable address (a redirect included; its text is not logged: it may carry a signature)".into(),
        Protocol(_) | Http(_) => "malformed response or redirect (its text is not logged: it may carry an address and its signature)".into(),
        _ => "request refused by the HTTP client (its text is not logged: it may carry an address)".into(),
    }
}

/// Fetches the document of a `LOAD`: over HTTP only. A document of more than `most` bytes is refused.
/// No error message repeats the whole address: it names the address in its logged form (`logged_address`), since a
/// `LOAD SILENT` that fails writes the message to the log.
fn fetch(address: &str, most: u64) -> Result<update::Loaded, String> {
    // checked again here, whoever calls: `update::changes_checked` refuses these addresses before fetching
    if let Some(refused) = update::load_address_refused(address) {
        return Err(refused);
    }
    let address_shown = logged_address(address);
    let answer = outbound()?
        .get(address)
        .header(
            "Accept",
            "application/n-triples, text/turtle;q=0.9, application/rdf+xml;q=0.8, */*;q=0.1",
        )
        .call()
        .map_err(|e| unreachable_document(address, &e))?;
    let kind = answer
        .headers()
        .get("Content-Type")
        .and_then(|kind| kind.to_str().ok())
        .map(str::to_owned);
    // The bridge's HTTP client decompresses nothing and asks for no compression (`Cargo.toml`): the bytes read are
    // the network's. A response compressed anyway could not be read: it is refused with a message that gives the reason.
    let encoding = answer.headers().get("Content-Encoding").map(|value| {
        String::from_utf8_lossy(value.as_bytes())
            .trim()
            .to_ascii_lowercase()
    });
    if encoding
        .as_deref()
        .is_some_and(|encoding| !encoding.is_empty() && encoding != "identity")
    {
        return Err(format!(
            "{address_shown}: compressed document ({}): the bridge only reads an uncompressed LOAD document",
            encoding.unwrap_or_default()
        ));
    }
    let mut content = Vec::new();
    let mut reader = answer.into_body().into_reader().take(most + 1);
    let began = Instant::now();
    let mut pace = Pace::default();
    let mut chunk = vec![0u8; 64 << 10];
    loop {
        let got = match reader.read(&mut chunk) {
            Ok(0) => break,
            Ok(got) => got,
            Err(e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
            Err(e)
                if e.kind() == std::io::ErrorKind::TimedOut
                    || e.get_ref()
                        .and_then(|inner| inner.downcast_ref::<ureq::Error>())
                        .is_some_and(|inner| matches!(inner, ureq::Error::Timeout(_))) =>
            {
                return Err(format!(
                    "{address_shown}: document not fully received in time ({} bytes in {} s; {} s at most, 10 s at most without a byte)",
                    content.len(),
                    began.elapsed().as_secs(),
                    FETCH_TIME.as_secs()
                ));
            }
            Err(e) => {
                return Err(format!(
                    "{address_shown}: {}",
                    e.to_string().replace(address, &address_shown)
                ));
            }
        };
        content.extend_from_slice(&chunk[..got]);
        if pace.too_slow(content.len() as u64, began.elapsed()) {
            return Err(format!(
                "{address_shown}: document received too slowly ({} bytes in {} s, {} KiB per second are needed over the last {} seconds)",
                content.len(),
                began.elapsed().as_secs(),
                FETCH_RATE_MIN >> 10,
                FETCH_SILENCE.as_secs()
            ));
        }
    }
    if content.len() as u64 > most {
        return Err(format!(
            "{address_shown}: document larger than {most} bytes (BRIDGE_FETCHED_DOCUMENT_MAX_MIB)"
        ));
    }
    Ok((content, kind))
}

/// The bytes received from a `LOAD` document over time: enough to measure its rate over a sliding window.
#[derive(Default)]
struct Pace {
    /// (time since the start, bytes received so far), from oldest to newest.
    seen: std::collections::VecDeque<(Duration, u64)>,
}

impl Pace {
    /// True if a document arrives too slowly: once `FETCH_SILENCE` has passed, less than `FETCH_RATE_MIN` per second received
    /// during the last `FETCH_SILENCE` seconds. `received`: everything received since the start.
    fn too_slow(&mut self, received: u64, elapsed: Duration) -> bool {
        self.seen.push_back((elapsed, received));
        // the window's starting point: the last reading taken at least FETCH_SILENCE ago (or the start)
        let start = elapsed.saturating_sub(FETCH_SILENCE);
        while self.seen.get(1).is_some_and(|(at, _)| *at <= start) {
            self.seen.pop_front();
        }
        let (from_time, from_bytes) = match self.seen.front() {
            Some((at, bytes)) if *at <= start => (*at, *bytes),
            _ => (Duration::ZERO, 0),
        };
        let window = elapsed.saturating_sub(from_time);
        elapsed > FETCH_SILENCE
            && ((received - from_bytes) as f64) < FETCH_RATE_MIN as f64 * window.as_secs_f64()
    }
}

#[cfg(test)]
mod pace_tests {
    use super::{FETCH_RATE_MIN, Pace};
    use std::time::Duration;

    /// 8 MiB in one go, then one byte every 9 s, keep an average above 64 KiB per second until
    /// 117 s. Over a sliding window, the document is cut at the first reading after ten seconds of relative silence.
    #[test]
    fn a_burst_then_a_trickle_is_cut_on_the_last_ten_seconds() {
        let mut pace = Pace::default();
        let mut received = 0;
        for chunk in 0..128u64 {
            received += 64 << 10;
            assert!(!pace.too_slow(received, Duration::from_millis(chunk)));
        }
        received += 1;
        assert!(
            !pace.too_slow(received, Duration::from_secs(9)),
            "within the first ten seconds, nothing is measured"
        );
        received += 1;
        assert!(
            pace.too_slow(received, Duration::from_secs(18)),
            "two bytes in ten seconds: cut"
        );
        // on average since the start, it would pass: 8 MiB in 18 s, more than 64 KiB per second
        assert!(received as f64 > FETCH_RATE_MIN as f64 * 18.0);
    }

    /// An honest server, even barely above the required rate, is never cut.
    #[test]
    fn a_steady_document_above_the_rate_is_never_cut() {
        let mut pace = Pace::default();
        let mut received = 0;
        for tenth in 1..=1200u64 {
            received += (FETCH_RATE_MIN + 1024) / 10;
            assert!(
                !pace.too_slow(received, Duration::from_millis(tenth * 100)),
                "{tenth}"
            );
        }
        // the same server slowing below the rate for ten seconds is cut
        let mut cut = false;
        for tenth in 1201..=1320u64 {
            received += FETCH_RATE_MIN / 20;
            cut |= pace.too_slow(received, Duration::from_millis(tenth * 100));
        }
        assert!(cut);
    }
}

fn header(headers: &[(String, String)], name: &str) -> Option<String> {
    headers
        .iter()
        .find(|(field, _)| field.eq_ignore_ascii_case(name))
        .map(|(_, value)| value.clone())
}

/// All the lines of a header that may repeat, joined into a comma-separated list.
fn header_list(headers: &[(String, String)], name: &str) -> Option<String> {
    let values: Vec<&str> = headers
        .iter()
        .filter(|(field, _)| field.eq_ignore_ascii_case(name))
        .map(|(_, value)| value.as_str())
        .collect();
    (!values.is_empty()).then(|| values.join(", "))
}

/// The refusal of a response larger than what one client can hold on the bridge's memory budget: coming back
/// later would change nothing, and a "503, come back in a moment" would make the client come back forever.
pub fn no_room_ever(size: u64, most: u64) -> String {
    format!(
        "the query failed: {}: the response is {size} bytes, the bridge holds no more than {most} for one client (BRIDGE_PENDING_MEMORY_MAX_MIB). Add LIMIT, or ask for less.",
        source::TOO_MUCH
    )
}

fn plain(status: u16, message: impl Into<String>) -> protocol::Response {
    protocol::Response {
        status,
        content_type: "text/plain; charset=utf-8".into(),
        body: message.into().into_bytes(),
        location: None,
    }
}

/// The stack of a worker, and of the computation thread of a compute process, where parsing happens. The SPARQL
/// parser goes down one level per nesting: the stack holds the deepest nesting a text of
/// `BRIDGE_QUERY_TEXT_MAX_KIB` can write (`config::TEXT_MAX_KIB_HELD`). The stack is only reserved as address space: only the
/// pages touched cost memory. The debug build takes several times more stack per level: it
/// has four times more stack, so that its tests parse the same texts as the release build.
pub const WORKER_STACK: usize = if cfg!(debug_assertions) {
    1 << 30
} else {
    256 << 20
};
/// What the per-client throttle says about a refused request.
const TOO_FAST: &str = "too many requests in the minute for this client";

/// The write volume quota refusal, a fixed text: the client's minute is used up.
pub const WRITE_VOLUME_SPENT: &str = "write volume of this client exceeded: with this write, it would go beyond what its quota allows in the last minute (BRIDGE_WRITE_MIB_PER_MINUTE; each write counts at least 64 KiB, or the bytes of the triples it writes or removes if there are more, and each LOAD document counts its size). Nothing was written. Come back after the delay in the Retry-After header.\n";
/// The refusal of a write larger than the quota of a whole minute: sending it again would get the same refusal.
pub const WRITE_VOLUME_NEVER: &str = "write larger than the write volume quota of a whole minute (BRIDGE_WRITE_MIB_PER_MINUTE; its body, its LOAD documents and the bytes of the triples it writes or removes count): it will never pass. Nothing was written. Send it in several parts, or use the loading tools.\n";
/// The start of GreyCat's refusal for an update that would write more than the bytes reserved for it (the server's
/// `SpWrites::SPENT`). Matched in GreyCat's response: the text stays as GreyCat writes it.
pub const GREYCAT_WRITE_SPENT: &str = "write quota exceeded";
/// What follows it in the refusal of an update, before the bytes the update needs and ` bytes` (the server's
/// `SpWrites::NEEDS`).
pub const GREYCAT_WRITE_NEEDS: &str = "this update needs ";
/// What follows ` bytes` when other operations follow the one refused (the server's `SpWrites::MORE`): the bytes
/// stated are only what the update needs so far.
pub const GREYCAT_WRITE_MORE: &str = " (other operations follow)";
/// The refusal of an update of a single remaining operation whose second run needed more than its first run reported,
/// although it had exactly that: what it reads or computes changed between the two runs. A fixed text.
pub const WRITE_VOLUME_GREW: &str = "write refused: on its second run, this update needed more of the write volume quota (BRIDGE_WRITE_MIB_PER_MINUTE) than its first run reported. What it reads or computes changed between the two runs: data written meanwhile, or a template whose size varies (RAND, NOW, UUID, STRUUID). Nothing was written. Send it again. If this answer repeats, what it reads keeps changing or its template varies: send it once the other writes stop, fix the size of the template, or split it into smaller updates.\n";
/// GreyCat refused an update on the bytes reserved for it without stating what it needs: the server and the bridge do
/// not match. Nothing was written.
const WRITE_VOLUME_UNSAID: &str = "internal bridge error: GreyCat refused the update on the write volume quota without stating the number of bytes it needs. Nothing was written.\n";

/// What GreyCat's refusal of an update on the bytes reserved for it states.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Needs {
    /// The bytes of triples the update needs, up to the end of the operation refused.
    pub bytes: u64,
    /// Other operations follow the one refused: the update may need more.
    pub follows: bool,
}

/// GreyCat's refusal on the bytes reserved for an update: what GreyCat says, from `GREYCAT_WRITE_SPENT` on, for an error
/// status whose GreyCat message starts with it (`protocol::greycat_said`). Recognised at the start only: a client who
/// writes these words in its update would see them quoted by a parse error, which must stay that error.
fn greycat_spent(status: u16, body: &[u8]) -> Option<String> {
    if status < 400 {
        return None;
    }
    let text = String::from_utf8_lossy(&body[..body.len().min(600)]);
    let said = protocol::greycat_said(&text);
    said.starts_with(GREYCAT_WRITE_SPENT)
        .then(|| said.to_owned())
}

/// What an update needs, as GreyCat's refusal on the bytes reserved for it states (`greycat_spent`): right after
/// `GREYCAT_WRITE_SPENT` and `: `, `GREYCAT_WRITE_NEEDS`, a decimal number, ` bytes`, and `GREYCAT_WRITE_MORE` when
/// other operations follow. Nothing for any other response, nor for a number that does not fit.
pub fn greycat_needs(status: u16, body: &[u8]) -> Option<Needs> {
    let said = greycat_spent(status, body)?;
    let after = said.strip_prefix(&format!("{GREYCAT_WRITE_SPENT}: {GREYCAT_WRITE_NEEDS}"))?;
    let digits = after.bytes().take_while(u8::is_ascii_digit).count();
    let rest = after[digits..].strip_prefix(" bytes")?;
    Some(Needs {
        bytes: after[..digits].parse().ok()?,
        follows: rest.starts_with(GREYCAT_WRITE_MORE),
    })
}
/// What a request whose token could not be read receives: the system refused, for now, to launch the
/// reading process (`isolate::NotLaunched::Busy`).
const TOKEN_NOT_LAUNCHED: &str = "the system is saturated: it could not launch the process that reads the token (too many processes or out of memory). Come back in a moment. Nothing is judged about the token, nothing was written.\n";
const TOO_MANY_AT_ONCE: &str = "too many requests from this client in progress at the same time (BRIDGE_CLIENT_CONCURRENCY_LIMIT)";
/// How long a response of the full health check is served again without calling GreyCat again:
/// `/health` is read without an account, and must not be a way to load GreyCat.
const HEALTH_KEPT: Duration = Duration::from_secs(2);

/// The same failed read of the list of revoked tokens is logged at most once per this interval: while GreyCat is
/// down, each reread fails, and each one would write the same line, up to once a second.
const REVOKED_READ_QUIET: Duration = Duration::from_secs(60);
/// The failed reads of the list of revoked tokens logged recently, each quieted on its own (see `ops::Quiet`).
static REVOKED_READ_FAILURES: Mutex<ops::Quiet> = Mutex::new(ops::Quiet::new(REVOKED_READ_QUIET));

/// The log line for a failed read of the list of revoked tokens at instant `now`, or nothing if the same failure was
/// logged less than `REVOKED_READ_QUIET` ago.
fn revoked_read_failed(
    failures: &mut ops::Quiet,
    error: &dyn std::fmt::Display,
    now: Instant,
) -> Option<String> {
    failures.line(&format!("revoked token list: read failed; a list already read is kept for at most {} refresh intervals after its last successful read; with no list, or beyond that age, every token is refused: {error}", tokens::STALE_INTERVALS), now)
}

/// Everything needed to handle a request, shared by the workers.
pub struct Bridge {
    pub config: config::Config,
    pub source: Arc<greycat::GreyCat>,
    /// This process is a compute process, launched by the bridge for one request: see `isolate.rs`.
    in_child: bool,
    settings: Settings,
    /// The same settings for `/greycat/sparql`: the engine is GreyCat's.
    engine_settings: Settings,
    tokens: Option<tokens::Tokens>,
    throttle: ops::Throttle,
    /// The per-client rate limit for derived tokens that carry a lower rate than their issuer's: one bucket
    /// per rate.
    /// The limit on refused passwords and tokens, per address.
    guesses: ops::Throttle,
    /// The same limit counted per /48 in IPv6, with its own threshold (`BRIDGE_REFUSED_CREDENTIALS_PER_MINUTE_48`).
    guesses_48: ops::Throttle,
    /// The (/64, account) pairs that succeeded, with the time of the last success: the per-/48 count does not limit this
    /// account from this /64 during `KNOWN_64_FOR`.
    known_64: Mutex<std::collections::HashMap<String, Instant>>,
    /// The permissions of the bridge's GreyCat accounts have been read and match their role. Until then, every
    /// request receives 503, and the reason goes to the log (`accounts_unread`).
    accounts_checked: AtomicBool,
    /// Why the account check has not succeeded yet: what the last failed read says.
    accounts_unread: Mutex<String>,
    pub metrics: ops::Metrics,
    /// The memory the bridge holds for received bodies and responses not yet sent.
    pub bytes: Arc<ops::Budget>,
    watchdog: Arc<ops::Watchdog>,
    requests: AtomicU64,
    /// The instances `SERVICE` may query. `None`: federated queries are off.
    federation: Option<Arc<federation::Instances>>,
    /// The ceiling of remote calls per client and per minute (`BRIDGE_FEDERATION_CALLS_PER_MINUTE`), and the one for a whole
    /// /48 in IPv6 for a client without an account (`BRIDGE_FEDERATION_CALLS_PER_MINUTE_48`).
    remote_calls: ops::Window,
    remote_calls_48: ops::Window,
    /// The write volume quota per client (`BRIDGE_WRITE_MIB_PER_MINUTE`).
    pub volume: Arc<ops::Volume>,
    /// The size of GreyCat's storage, read every `BRIDGE_STORE_SIZE_POLL_SECONDS` (`survey_storage`).
    pub storage: ops::Storage,
    words: protocol::WordsCheck,
    trace: bool,
    health: Mutex<Option<(Instant, protocol::Response)>>,
    /// A full health check is running: the other calls receive the last known response.
    health_running: AtomicBool,
}

/// A request admitted by the per-client throttle: it counts as in progress until its handling ends, even
/// if the handling stops on an unexpected error.
struct Entered<'a> {
    bridge: &'a Bridge,
    /// The per-client throttle key, if the handling entered it: none if the HTTP layer did so before it (`Throttled`).
    key: Option<String>,
}

impl Drop for Entered<'_> {
    fn drop(&mut self) {
        if let Some(key) = &self.key {
            self.bridge.throttle.leave(key);
        }
        self.bridge.metrics.running.fetch_sub(1, Ordering::Relaxed);
    }
}

/// A write that the HTTP layer passed through the per-client throttle before waiting for the write lock: it counts
/// among its client's requests in progress while this value lives, waiting included.
pub struct Throttled(Arc<Bridge>, String);

impl Throttled {
    /// Gives back this write's rate unit: the lock refused it, nothing was handled.
    pub fn give_back(&self) {
        self.0.throttle.give_back(&self.1);
    }
}

impl Drop for Throttled {
    fn drop(&mut self) {
        self.0.throttle.leave(&self.1);
    }
}

/// What is known about a request before its body is read.
#[derive(Clone)]
pub struct Call {
    pub method: String,
    /// The path and its parameters, without the `/greycat` prefix.
    pub url: String,
    in_greycat: bool,
    content_type: Option<String>,
    accept: Option<String>,
    authorization: Option<String>,
    accept_encoding: Option<String>,
    forwarded: Option<String>,
    /// The connection comes from the machine itself.
    local: bool,
    /// The client's address: the connection's, or the one a trusted proxy added.
    address: String,
    /// The request identifier: returned to the client, written to the log, and the marker of its blank nodes.
    pub id: String,
    now: Duration,
    pub started: Instant,
    /// The rate the issuer set in the presented token, read at admission.
    pub own_rate: Option<u64>,
    /// The HTTP layer has already passed this request through the per-client throttle (`Bridge::enter_throttle`).
    pub throttled: bool,
    /// The presented token never writes, according to its text read at admission (`Tokens::never_writes`).
    pub never_writes: bool,
    /// The request comes from another bridge, for a `SERVICE` block: it cannot in turn query another
    /// instance (`federation::RELAYED`).
    relayed: bool,
    /// The `SPARQL-Service-Authorization` lines. Like `authorization`, they only go to the compute process, through
    /// its input.
    service_authorization: Vec<String>,
    /// The remote calls the bridge reserved for this request on its client's ceiling
    /// (`BRIDGE_FEDERATION_CALLS_PER_MINUTE`), for its compute process. Zero in the bridge itself.
    remote_allowed: u64,
    /// The bytes of the write volume quota the bridge reserved for this request (`ops::Reservation`), for an update
    /// that GreyCat computes in its compute process. Zero in the bridge itself.
    write_left: u64,
    /// The `LOAD` documents and sends of changes this request had counted on the write volume quota
    /// (`write_volume_refused`), shared by the copies of the request: held until the last copy is dropped, when the
    /// request ends, then dated in the client's window (`ops::Ticket`). Never sent to a compute process.
    held_writes: Arc<Mutex<Vec<ops::Ticket>>>,
}

impl Call {
    /// True if the request presents a token.
    pub fn bearer(&self) -> bool {
        self.authorization
            .as_deref()
            .is_some_and(|value| value.starts_with("Bearer "))
    }

    /// True if the request writes a document through the Graph Store protocol: `PUT` or `POST` on `/store`. Only these
    /// requests have a large body, and make it take several times its size in memory.
    pub fn writes_document(&self) -> bool {
        matches!(self.method.as_str(), "PUT" | "POST")
            && self
                .url
                .split('?')
                .next()
                .is_some_and(|route| route == "/store" || route.starts_with("/store/"))
    }

    /// True if the request writes to GreyCat: a SPARQL update, or a write through the Graph Store protocol.
    /// Such a request is not interrupted when its client leaves: what it has started writing finishes
    /// being written, and the log says what happened.
    ///
    /// What the request does decides, once the body is read. Decided by the content type, a read sent as a
    /// form (`query=…`) would pass for a write, and would run to the end with the client gone. The decision is
    /// the protocol's (`protocol::reads`), the same one as for the write lock. Anything that is not a recognised
    /// read counts as a write.
    pub fn writes(&self, body: &[u8]) -> bool {
        !protocol::reads(&Request {
            method: &self.method,
            url: &self.url,
            content_type: self.content_type.as_deref(),
            accept: None,
            authorization: None,
            body,
        })
    }

    /// The request as it is sent to a compute process.
    pub fn carry(&self) -> serde_json::Value {
        serde_json::json!({
            "method": self.method, "url": self.url, "in_greycat": self.in_greycat, "content_type": self.content_type, "accept": self.accept,
            "authorization": self.authorization, "accept_encoding": self.accept_encoding, "forwarded": self.forwarded, "local": self.local,
            "address": self.address, "id": self.id, "now_ms": u64::try_from(self.now.as_millis()).unwrap_or(u64::MAX),
            "elapsed_ms": u64::try_from(self.started.elapsed().as_millis()).unwrap_or(u64::MAX), "own_rate": self.own_rate,
            "relayed": self.relayed, "service_authorization": self.service_authorization, "remote_allowed": self.remote_allowed,
            "write_left": self.write_left,
        })
    }

    /// The same, read back by the compute process. `started` is the time it arrived in the bridge.
    /// `Err`: the field is missing or malformed. Fail fast: every field `carry` always writes is required. A default
    /// would give an empty method, a time of zero (no token expired), or a relayed request counted as local.
    pub fn carried(head: &serde_json::Value, started: Instant) -> Result<Call, String> {
        let missing = |name: &str| format!("{name} missing or malformed");
        let text = |name: &str| head[name].as_str().map(str::to_owned);
        let given = |name: &str| text(name).ok_or_else(|| missing(name));
        // an optional field: text, or null
        let optional = |name: &str| {
            if head[name].is_null() {
                Ok(None)
            } else {
                given(name).map(Some)
            }
        };
        let flag = |name: &str| head[name].as_bool().ok_or_else(|| missing(name));
        Ok(Call {
            method: given("method")?,
            url: given("url")?,
            in_greycat: flag("in_greycat")?,
            content_type: optional("content_type")?,
            accept: optional("accept")?,
            authorization: optional("authorization")?,
            accept_encoding: optional("accept_encoding")?,
            forwarded: optional("forwarded")?,
            local: flag("local")?,
            address: given("address")?,
            id: given("id")?,
            now: Duration::from_millis(head["now_ms"].as_u64().ok_or_else(|| missing("now_ms"))?),
            started,
            own_rate: if head["own_rate"].is_null() {
                None
            } else {
                Some(
                    head["own_rate"]
                        .as_u64()
                        .ok_or_else(|| missing("own_rate"))?,
                )
            },
            throttled: false,
            never_writes: false,
            relayed: flag("relayed")?,
            service_authorization: head["service_authorization"]
                .as_array()
                .ok_or_else(|| missing("service_authorization"))?
                .iter()
                .map(|line| {
                    line.as_str()
                        .map(str::to_owned)
                        .ok_or_else(|| missing("service_authorization"))
                })
                .collect::<Result<_, _>>()?,
            remote_allowed: head["remote_allowed"]
                .as_u64()
                .ok_or_else(|| missing("remote_allowed"))?,
            write_left: head["write_left"]
                .as_u64()
                .ok_or_else(|| missing("write_left"))?,
            held_writes: Arc::default(),
        })
    }
}

/// The result of handling a request, before the log is written.
pub struct Outcome {
    pub response: protocol::Response,
    pub retry_after: Option<u64>,
    pub architecture: &'static str,
    pub calls: u64,
    pub rows: u64,
    /// What the response has already taken from the bridge's memory budget (a response from a compute process).
    pub held: Option<ops::Held>,
    /// The processor time this request's token cost the compute process, in milliseconds. Zero for a
    /// request no compute process handled. This figure only exists in the result of the request that
    /// produced it: kept per worker, a request refused before any computation would read the figure of the
    /// previous request on the same worker.
    pub token_ms: u64,
    /// The remote calls reserved for the request and not sent, given back by its compute process in its header
    /// line: the bridge gives them back to the client's ceiling (`BRIDGE_FEDERATION_CALLS_PER_MINUTE`).
    pub remote_left: u64,
    /// The response came during the computation of a federated query: it never counts against the client
    /// (`isolate::federated_calculation`).
    pub spared: bool,
    /// The bytes of `LOAD` documents the compute process received after the request was read, without the
    /// bridge being able to refuse them: the bridge counts them on the client's write volume quota at closing (`close`).
    pub loaded_late: u64,
    /// The triple bytes that an update computed by GreyCat (GreyCat-native architecture) wrote or removed, according to GreyCat:
    /// the bridge counts them on the client's quota (`Volume::settle`). None when it is not known: a call sent without
    /// a response, or a compute process stopped. The bridge then counts the whole reservation.
    pub written: Option<u64>,
}

impl Outcome {
    /// A response from the bridge itself, which read nothing from GreyCat.
    pub fn plain(status: u16, message: impl Into<String>, retry_after: Option<u64>) -> Self {
        Outcome {
            response: plain(status, message),
            retry_after,
            architecture: "bridge",
            calls: 0,
            rows: 0,
            held: None,
            token_ms: 0,
            remote_left: 0,
            spared: false,
            loaded_late: 0,
            written: None,
        }
    }
}

/// The response ready to go: status, headers, body.
pub struct Handled {
    pub status: u16,
    pub headers: Vec<(&'static str, String)>,
    pub body: Vec<u8>,
    /// What the body has already taken from the bridge's memory budget.
    pub held: Option<ops::Held>,
}

/// What a refusal is counted against: the address in IPv4, its /64 in IPv6. Counted per exact address, an IPv6 client,
/// which has at least one /64, would try 300 passwords by rotating its addresses. An IPv4 address written as
/// IPv6 (`::ffff:a.b.c.d`) counts as its IPv4 address. What does not parse as an address is counted as is.
/// The write turn of a client without an account has the same key (`listen::Turns`).
pub fn guess_scope(address: &str) -> String {
    let bare = address
        .trim()
        .trim_start_matches('[')
        .split(']')
        .next()
        .unwrap_or_default();
    let ip = bare.parse::<std::net::IpAddr>().ok().or_else(|| {
        address
            .trim()
            .parse::<std::net::SocketAddr>()
            .ok()
            .map(|socket| socket.ip())
    });
    match ip {
        Some(std::net::IpAddr::V6(v6)) => match v6.to_ipv4_mapped() {
            Some(v4) => v4.to_string(),
            None => {
                let s = v6.segments();
                format!("{:x}:{:x}:{:x}:{:x}::/64", s[0], s[1], s[2], s[3])
            }
        },
        Some(std::net::IpAddr::V4(v4)) => v4.to_string(),
        None => address.to_owned(),
    }
}

/// The /48 of an IPv6 address, for the second count of refusals. None for an IPv4 address (written as IPv6 included) or
/// what does not parse as an address. Counted per /64 only, a client that holds a /48 (65,536 /64s, what a
/// hosting provider often gives) finds a password in 394 attempts over 16 /64s, without a single 429.
pub fn guess_scope_48(address: &str) -> Option<String> {
    let scope = guess_scope(address);
    let v6 = scope.strip_suffix("::/64")?;
    let segments: Vec<&str> = v6.split(':').collect();
    (segments.len() == 4).then(|| format!("{}:{}:{}::/48", segments[0], segments[1], segments[2]))
}

/// The account an `Authorization` header presents, for the exemption from the per-/48 count: `account:<name>`
/// for a password, `token` for any token. A token cannot be guessed (its signature cannot be forged): its
/// refusals seek no secret, and its name is only read by running its rules. None for a header that
/// names no account.
fn presented(authorization: Option<&str>) -> Option<String> {
    if authorization?.starts_with("Bearer ") {
        return Some("token".to_owned());
    }
    ops::basic_name(authorization).map(|name| format!("account:{name}"))
}

/// The refusal of `Bridge::identify`: status, message, and seconds to wait.
type Refusal = (u16, String, Option<u64>);

impl Bridge {
    /// The refusal rate: `BRIDGE_REFUSED_CREDENTIALS_PER_MINUTE`, or the per-client rate if it is lower.
    fn guess_rate(&self) -> Option<u64> {
        (self.config.rate_per_minute > 0).then_some(self.config.rate_per_minute)
    }

    /// The seconds to wait if the refusals of this address, or of its /48 in IPv6, are used up.
    /// A /64 that presented a good password or a good token less than an hour ago (`known`) is not limited
    /// by the count of its /48. Its own count, per /64 (per address in IPv4), always limits it. Without this
    /// exemption, the per-/48 count would also refuse the right password: a single household (a /56, 256 /64s) would shut out the
    /// 255 other households of its /48, and 74% of an honest neighbour's requests would receive 429.
    ///
    /// The exemption only applies to the account that succeeded from this /64 (`presented`). If it applied to the whole /64, a
    /// client that holds any account, or a token, would log in once from each /64 of its /48, then
    /// try the password of another account: 600 attempts at once over 20 /64s, for 120 allowed.
    fn guesses_spent(
        &self,
        address: &str,
        started: Instant,
        authorization: Option<&str>,
    ) -> Option<u64> {
        let token = authorization.is_some_and(|value| value.starts_with("Bearer "));
        let by_address =
            self.guesses
                .spent(&Self::guess_key(address, token), started, self.guess_rate());
        if self.known(address, started, authorization) {
            return by_address;
        }
        let by_48 = Self::guess_key_48(address, token)
            .and_then(|key| self.guesses_48.spent(&key, started, None));
        by_address.max(by_48)
    }

    /// True if the account `authorization` presents succeeded from the /64 of this IPv6 address less than
    /// `KNOWN_64_FOR` ago. Always false for an IPv4 address, which has no per-/48 count.
    fn known(&self, address: &str, started: Instant, authorization: Option<&str>) -> bool {
        let Some(key) = Self::known_key(address, authorization) else {
            return false;
        };
        let known = self
            .known_64
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        known
            .get(&key)
            .is_some_and(|last| started.saturating_duration_since(*last) < KNOWN_64_FOR)
    }

    /// The exemption key: the /64 of the IPv6 address and the presented account (`presented`). None for an IPv4 address,
    /// or a header that names no account.
    fn known_key(address: &str, authorization: Option<&str>) -> Option<String> {
        guess_scope_48(address)?;
        Some(format!(
            "{} {}",
            guess_scope(address),
            presented(authorization)?
        ))
    }

    /// Records that the account presented by `authorization` succeeded from the /64 of this address. The
    /// table only grows through clients that know a password or hold a valid token. Past
    /// `KNOWN_64_MAX` entries, the entries older than an hour are removed, then, if too many remain, all of them.
    fn welcomed(&self, address: &str, started: Instant, authorization: Option<&str>) {
        let Some(key) = Self::known_key(address, authorization) else {
            return;
        };
        let mut known = self
            .known_64
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        if known.len() >= KNOWN_64_MAX {
            known.retain(|_, last| started.saturating_duration_since(*last) < KNOWN_64_FOR);
            if known.len() >= KNOWN_64_MAX {
                known.clear();
            }
        }
        known.insert(key, started);
    }

    /// Counts a refusal against the address that presented a password or a token. A request relayed by another
    /// bridge is a request like any other: its refusals count against the address that presents it.
    /// Tokens have their own count: token refusals do not shut the address out of password accounts,
    /// nor the reverse.
    fn guessed(&self, address: &str, started: Instant, token: bool) {
        let key = Self::guess_key(address, token);
        if self.guesses.enter_at(&key, started, self.guess_rate()) == ops::Verdict::Go {
            self.guesses.leave(&key);
        }
        // the same refusal also counts against the /48, under its own threshold, without the per-client rate
        if let Some(key) = Self::guess_key_48(address, token)
            && self.guesses_48.enter_at(&key, started, None) == ops::Verdict::Go
        {
            self.guesses_48.leave(&key);
        }
    }

    fn guess_key(address: &str, token: bool) -> String {
        let scope = guess_scope(address);
        if token {
            format!("refusal:token:{scope}")
        } else {
            format!("refusal:{scope}")
        }
    }

    fn guess_key_48(address: &str, token: bool) -> Option<String> {
        guess_scope_48(address).map(|scope| {
            if token {
                format!("refusal:token:{scope}")
            } else {
                format!("refusal:{scope}")
            }
        })
    }

    /// Tells who is calling, before reading anything of the body. Returns the admitted account (none if the bridge has
    /// open access), or the refusal: status, message, and seconds to wait.
    ///
    /// A refused password or token is counted against the address that presents it, never against the
    /// named account: trying passwords does not use up the real holder's rate. An address that has
    /// tried too much receives 429 without anything being checked: the response teaches it nothing more.
    fn identify(
        &self,
        authorization: Option<&str>,
        settings: &Settings,
        address: &str,
        started: Instant,
        now: u64,
    ) -> Result<(Option<String>, Option<u64>), Refusal> {
        let by_token = authorization.is_some_and(|value| value.starts_with("Bearer "));
        if authorization.is_some()
            && let Some(wait) = self.guesses_spent(address, started, authorization)
        {
            self.metrics.throttled.fetch_add(1, Ordering::Relaxed);
            return Err((
                429,
                format!(
                    "too many refused passwords or tokens from this address: come back in {wait} s"
                ),
                Some(wait),
            ));
        }
        let refused = |message: &str| {
            // (a token refusal is counted when its response closes, like all its refusals: see `close`)
            if authorization.is_some() && !by_token {
                self.guessed(address, started, false);
            }
            Err((401, message.to_owned(), None))
        };
        let bearer = authorization
            .and_then(|value| value.strip_prefix("Bearer "))
            .map(str::trim);
        match (bearer, &self.tokens) {
            (Some(_), None) => refused("this bridge does not accept tokens"),
            (Some(token), Some(tokens)) => {
                // the list of revoked tokens lives in GreyCat: it is read again from time to time, without a restart
                // a failed reread keeps the previous list (see `Tokens::refresh`), and the log records the same failure
                // at most once per `REVOKED_READ_QUIET`
                let read = || {
                    source::under_deadline(Some(started + self.config.health_time), || {
                        source::Source::revoked(self.source.as_ref())
                    })
                    // (nothing here takes the list's lock: the first read, and the read of a list too old, happen under that lock)
                    .map_err(|e| {
                        let line = revoked_read_failed(
                            &mut ops::locked(
                                &REVOKED_READ_FAILURES,
                                "recent failed reads of the revoked token list",
                            ),
                            &e,
                            Instant::now(),
                        );
                        if let Some(line) = line {
                            ops::warn(&line);
                        }
                    })
                    .ok()
                };
                tokens.refresh(read, started, self.config.revoked_every);
                // while the list has never been read, a revoked token cannot be recognised: none is admitted
                if !tokens.list_read() {
                    return Err((503, tokens::UNREAD.to_owned(), Some(1)));
                }
                // a list too old may miss a token revoked since: none is admitted either
                if !tokens.list_current(started, self.config.revoked_every) {
                    return Err((503, tokens::STALE.to_owned(), Some(1)));
                }
                // a token that is too large, unreadable, wrongly signed or revoked is refused without running any of its rules
                if token.len() > self.config.token_max {
                    return refused("token too large (BRIDGE_TOKEN_MAX_KIB)");
                }
                if !tokens.signed(token) {
                    return refused("token unreadable, signed by another issuer, or revoked");
                }
                // Reading the token's name runs its rules, which its holder may have made as heavy as they like: this computation
                // runs in a separate process, under a memory and duration ceiling.
                // An origin token whose derived tokens have exceeded the limits too often is suspended: nothing runs any more.
                if tokens.suspended(token, started) {
                    return refused(
                        "token suspended for a few minutes: a token derived from the same origin token exceeded the bridge's computation limits several times",
                    );
                }
                let identity = if !self.in_child {
                    isolate::identity(token, now)
                } else {
                    tokens
                        .identity(token, now)
                        .map(|(user, rate)| isolate::Named {
                            user,
                            rate,
                            cost_ms: 0,
                        })
                        .map_err(|reason| isolate::Unnamed {
                            heavy: false,
                            reason: Some(reason),
                            internal: None,
                            busy: None,
                        })
                };
                match identity {
                    Ok(named) => {
                        // a read that succeeds but costs a lot is counted like the other overruns
                        if named.cost_ms >= isolate::HEAVY_MS {
                            tokens.note_heavy(token, started);
                        }
                        self.welcomed(address, started, authorization);
                        Ok((Some(format!("token:{}", named.user)), named.rate))
                    }
                    // Fail fast: the bridge could not have the token read. A bridge failure is not a 401
                    // "token refused", and does not count against the client's address.
                    Err(isolate::Unnamed {
                        internal: Some(what),
                        ..
                    }) => {
                        ops::warn(&format!("cannot read a token: {what}"));
                        Err((500, "internal bridge error: the token could not be read, nothing is judged about it. The detail is in the bridge's log.".to_owned(), None))
                    }
                    // The system refused, for now, to launch the process that reads the token: a passing
                    // saturation, 503 like the bridge's other saturations. Nothing is judged about the token, nothing counts against the address.
                    Err(isolate::Unnamed {
                        busy: Some(what), ..
                    }) => {
                        ops::warn(&format!(
                            "cannot read a token: {what}: 503, system saturated"
                        ));
                        Err((503, TOKEN_NOT_LAUNCHED.to_owned(), Some(1)))
                    }
                    Err(unnamed) => {
                        if unnamed.heavy {
                            tokens.note_heavy(token, started);
                        }
                        refused(unnamed.reason.as_deref().unwrap_or(
                            "token refused: its name cannot be read within the bridge's limits",
                        ))
                    }
                }
            }
            (None, _) if protocol::admitted(authorization, settings) => {
                // on an open-access bridge, the presented name is not checked: it does not distinguish a client
                if protocol::admitted(None, settings) {
                    return Ok((None, None));
                }
                // a good password: its /64 is no longer limited by the count of its /48
                if authorization.is_some() {
                    self.welcomed(address, started, authorization);
                }
                Ok((ops::basic_name(authorization), None))
            }
            (None, _) => refused("password required"),
        }
    }

    /// What is decided about a token request before it takes a verification slot. Returns the identifier of the
    /// origin token, the same for all its derived tokens, if it can be read: it keeps one token, wherever it comes from,
    /// from holding the verification slots on its own. Or the refusal to return at once.
    ///
    /// In order, from cheapest to most expensive:
    /// 1. the address's refusal limit: an address that presented too many refused tokens receives 429 without
    ///    anything of its token being read;
    /// 2. the number of blocks in the token, read without checking any signature: sixteen at most;
    /// 3. the identifier of the origin token, which requires checking the signature of every block.
    ///
    /// To be called off the connection thread: the third step, on that thread, for a 47-block token, would hold the
    /// health check for as long as checking 47 signatures takes.
    // The error is the response to the client (`Outcome`), returned once per request: boxing it would add an
    // allocation and change every caller, for nothing.
    #[allow(clippy::result_large_err)]
    pub fn token_gate(&self, call: &Call) -> Result<Option<String>, Outcome> {
        let Some(token) = call
            .authorization
            .as_deref()
            .and_then(|value| value.strip_prefix("Bearer "))
            .map(str::trim)
        else {
            return Ok(None);
        };
        if let Some(wait) =
            self.guesses_spent(&call.address, call.started, call.authorization.as_deref())
        {
            self.metrics.throttled.fetch_add(1, Ordering::Relaxed);
            return Err(Outcome::plain(
                429,
                format!(
                    "too many refused passwords or tokens from this address: come back in {wait} s"
                ),
                Some(wait),
            ));
        }
        // (a bridge without tokens, or a token too large: admission will refuse it, without reading anything of it)
        let Some(tokens) = self
            .tokens
            .as_ref()
            .filter(|_| token.len() <= self.config.token_max)
        else {
            return Ok(None);
        };
        if tokens::blocks(token).is_some_and(|blocks| blocks > tokens::BLOCKS_MAX) {
            return Err(Outcome::plain(401, tokens::TOO_MANY_BLOCKS, None));
        }
        Ok(tokens.origin(token))
    }

    /// True if a token request that ends with this status counts against the address that presented it: any refusal of
    /// the request, wherever it happens. Not the per-client throttle itself (429), nor a client gone (499), nor a conflicting write
    /// in GreyCat (409), which is nobody's fault.
    ///
    /// 401, 403 and also 400 count: a request refused with 400 for its form, before its token is checked,
    /// could otherwise be presented endlessly by an expired token, and hold the verification slots of the origin
    /// token.
    fn counts_against_address(status: u16) -> bool {
        (400..500).contains(&status) && !matches!(status, 409 | 429 | 499)
    }

    /// The name and own rate of a token whose signature is already checked: the computation done by a compute process.
    pub fn identity_of(
        &self,
        token: &str,
        now: u64,
    ) -> Option<Result<(String, Option<u64>), String>> {
        Some(self.tokens.as_ref()?.identity(token, now))
    }

    /// The full health check: GreyCat answers the bridge. The reason for a failure goes to the log, not to the client.
    /// Only one check runs at a time: meanwhile, the other calls receive the last known response.
    fn health(&self, started: Instant) -> protocol::Response {
        let kept = || ops::locked(&self.health, "last health check").clone();
        if let Some((seen, response)) = kept()
            && started.saturating_duration_since(seen) < HEALTH_KEPT
        {
            return response;
        }
        if self.health_running.swap(true, Ordering::SeqCst) {
            return kept().map_or_else(
                || plain(503, "health check in progress\n"),
                |(_, response)| response,
            );
        }
        // the flag drops even if the check stops on an unexpected error
        struct Running<'a>(&'a AtomicBool);
        impl Drop for Running<'_> {
            fn drop(&mut self) {
                self.0.store(false, Ordering::SeqCst);
            }
        }
        let _running = Running(&self.health_running);
        let (response, reason) =
            source::under_deadline(Some(started + self.config.health_time), || {
                protocol::health(self.source.as_ref())
            });
        if let Some(reason) = reason {
            ops::warn(&format!("health check: {reason}"));
        }
        *ops::locked(&self.health, "last health check") = Some((Instant::now(), response.clone()));
        response
    }

    /// What is known about a request when its headers are read.
    pub fn call(
        &self,
        method: &str,
        target: &str,
        headers: &[(String, String)],
        peer: Option<std::net::IpAddr>,
        started: Instant,
    ) -> Call {
        let (in_greycat, path) = protocol::route(target);
        // `X-Forwarded-For` may come in several lines: they form a single list, in order. Reading only
        // the first would let a client write its own in front of the proxy's.
        let forwarded = header_list(headers, "X-Forwarded-For");
        // The header is only trusted from a connection that comes from an admitted proxy (`CC_REVERSE_PROXY_IPS` or `BRIDGE_TRUSTED_PROXY_ADDRESSES`). Any
        // other connection is its own client: what it writes in the header is ignored, without a refusal. Otherwise, a
        // member of the private network could write another client's address.
        let trusted = if peer.is_some_and(|peer| self.config.comes_from_proxy(peer)) {
            self.config.trusted_proxies
        } else {
            0
        };
        let address = ops::client_address(
            forwarded.as_deref(),
            peer.map(|peer| peer.to_canonical().to_string()).as_deref(),
            trusted,
        );
        let now = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap_or_default();
        Call {
            method: method.to_owned(),
            url: path.to_owned(),
            in_greycat,
            content_type: header(headers, "Content-Type"),
            accept: header(headers, "Accept"),
            authorization: header(headers, "Authorization"),
            accept_encoding: header(headers, "Accept-Encoding"),
            forwarded,
            // an IPv4 address carried by an IPv6 one (`::ffff:127.0.0.1`, bridge listening on `::`) is read as its
            // IPv4: without this, `BRIDGE_METRICS_LOCAL` would refuse the machine itself
            local: peer.is_some_and(|peer| peer.to_canonical().is_loopback()),
            address,
            id: format!(
                "r{:x}n{:x}",
                now.as_millis(),
                self.requests.fetch_add(1, Ordering::Relaxed)
            ),
            now,
            started,
            own_rate: None,
            throttled: false,
            never_writes: false,
            relayed: header(headers, federation::RELAYED).is_some(),
            // each line applies to one instance: they are not joined
            service_authorization: headers
                .iter()
                .filter(|(field, _)| field.eq_ignore_ascii_case(federation::SERVICE_AUTHORIZATION))
                .map(|(_, value)| value.clone())
                .collect(),
            remote_allowed: 0,
            write_left: 0,
            held_writes: Arc::default(),
        }
    }

    fn settings_of(&self, call: &Call) -> &Settings {
        if call.in_greycat {
            &self.engine_settings
        } else {
            &self.settings
        }
    }

    /// Can the counters be read without an account for this call? The platform's collection agent reads them from
    /// the machine itself: a local connection that went through no proxy.
    fn metrics_free(&self, call: &Call) -> bool {
        call.url == "/metrics"
            && call.method == "GET"
            && (self.config.metrics_open
                || (self.config.metrics_local && call.forwarded.is_none() && call.local))
    }

    /// What is decided before reading the body: the responses that do not need it, and who is calling.
    /// Returns the admitted account (none if the bridge has open access), or the response to return at once.
    /// May call GreyCat (health check, revoked token list): never on the connection thread.
    // The error is the response to the client (`Outcome`), as in `token_gate`.
    #[allow(clippy::result_large_err)]
    pub fn admit(&self, call: &Call) -> Result<(Option<String>, Option<u64>), Outcome> {
        // until the bridge's GreyCat accounts are checked, nothing gets through
        if let Some(refused) = self.accounts_refusal() {
            return Err(refused);
        }
        let settings = self.settings_of(call);
        if call.url == "/health" && call.method == "GET" {
            return Err(Outcome {
                response: self.health(call.started),
                ..Outcome::plain(200, "", None)
            });
        }
        if call.method == "OPTIONS" && self.config.cors_origin.is_some() {
            // a browser's preflight question: the CORS headers are added on send
            return Err(Outcome::plain(204, "", None));
        }
        if self.metrics_free(call) {
            return Ok((None, None));
        }
        if call.url == "/metrics" && call.method == "GET" {
            // The counters count everything the bridge reads, so also what a token does not show its
            // holder: they are never read with a token, only with a bridge account.
            if call
                .authorization
                .as_deref()
                .is_some_and(|value| value.starts_with("Bearer "))
            {
                return Err(Outcome::plain(
                    403,
                    "the counters cannot be read with a token: a bridge account is required",
                    None,
                ));
            }
            // on a bridge without accounts but with tokens, "without an account" does not mean "open to all"
            if self.tokens.is_some() && protocol::admitted(None, settings) {
                return Err(Outcome::plain(
                    401,
                    "counters restricted: set a bridge account, BRIDGE_METRICS_LOCAL or BRIDGE_METRICS_OPEN",
                    None,
                ));
            }
        }
        self.identify(
            call.authorization.as_deref(),
            settings,
            &call.address,
            call.started,
            call.now.as_secs(),
        )
        .map_err(|(status, message, wait)| Outcome::plain(status, message, wait))
    }

    /// The refusal that does not depend on the request body, to return it before reading it: the write of a document
    /// by a password account that does not write, or on a read-only bridge. With a token, the token
    /// decides, in the compute process.
    pub fn refused_before_body(&self, call: &Call) -> Option<Outcome> {
        // A token that never writes is refused here, as its handling would have refused it,
        // without its document being read or parsed.
        if call.writes_document() && call.never_writes {
            return Some(Outcome::plain(
                403,
                "this token does not allow this request (write on store)",
                None,
            ));
        }
        // An upload boundary longer than 70 characters (RFC 2046) is refused without the body being read or scanned.
        if call.writes_document()
            && let Some(kind) = call.content_type.as_deref().filter(|kind| {
                kind.trim_start()
                    .to_ascii_lowercase()
                    .starts_with("multipart/form-data")
            })
            && let Err(update::UpdateError::Failed(why) | update::UpdateError::Refused(why)) =
                update::boundary(kind)
        {
            return Some(Outcome::plain(
                400,
                format!("document refused: {why}"),
                None,
            ));
        }
        if !call.writes_document() || call.bearer() {
            return None;
        }
        protocol::write_refused(call.authorization.as_deref(), self.settings_of(call))
            .map(|reason| Outcome::plain(403, reason, None))
    }

    /// True if the request goes through the write lock: a request of the embedded Oxigraph architecture that the protocol does not
    /// recognise with certainty as a read (`protocol::reads`, the only classification), and that has the right
    /// to write according to its headers. A token request takes it like the others: the handling judges
    /// its token. Unless the token never writes: its handling will refuse it, without the lock.
    pub fn takes_write_lock(&self, call: &Call, body: &[u8]) -> bool {
        let settings = self.settings_of(call);
        let may_write = if call.bearer() {
            !call.never_writes
        } else {
            protocol::write_refused(call.authorization.as_deref(), settings).is_none()
        };
        !call.in_greycat && !settings.engine_in_source && call.writes(body) && may_write
    }

    /// True if the request presents a token that never writes. Read from the token's text, without running any of its
    /// rules, and only for a request that may write. To be called off the connection thread.
    pub fn token_never_writes(&self, call: &Call) -> bool {
        let token = call
            .authorization
            .as_deref()
            .and_then(|value| value.strip_prefix("Bearer "));
        !matches!(call.method.as_str(), "GET" | "HEAD")
            && token
                .zip(self.tokens.as_ref())
                .is_some_and(|(token, tokens)| tokens.never_writes(token))
    }

    /// Passes a write through the per-client throttle before it waits for the write lock. Returns the refusal to
    /// return at once (429), or what holds its place among its client's requests in progress until the end
    /// of its handling, which does not go through the per-client throttle again (`Call::throttled`).
    // The error is the response to the client (`Outcome`), as in `token_gate`.
    #[allow(clippy::result_large_err)]
    pub fn enter_throttle(
        self: &Arc<Self>,
        call: &Call,
        account: Option<&str>,
    ) -> Result<Throttled, Outcome> {
        let key = ops::Caller {
            account: account.map(str::to_owned),
            address: call.address.clone(),
        }
        .key();
        let refused = |message: String, seconds: u64| {
            self.metrics.throttled.fetch_add(1, Ordering::Relaxed);
            Err(Outcome {
                architecture: "oxigraph",
                ..Outcome::plain(429, message, Some(seconds))
            })
        };
        match self.throttle.enter_at(&key, call.started, call.own_rate) {
            ops::Verdict::Wait(seconds) => refused(
                format!("{TOO_FAST}: come back in {seconds} s (BRIDGE_CLIENT_REQUESTS_PER_MINUTE)"),
                seconds,
            ),
            ops::Verdict::Busy => refused(TOO_MANY_AT_ONCE.into(), 1),
            ops::Verdict::Go => Ok(Throttled(Arc::clone(self), key)),
        }
    }

    /// A client's key on the write volume quota (`Caller::key`: its checked account, otherwise its address, IPv6
    /// per /64), and the label its counters carry: its kind, `token`, `password` or `anonymous`.
    /// Neither a token name, nor an account name, nor an address is written in the counters: `/metrics` is read by
    /// any bridge account and goes to the platform's collector. Who writes is read in the log (field `account`).
    pub fn volume_key(&self, call: &Call, account: Option<&str>) -> (String, String) {
        let key = ops::Caller {
            account: account.map(str::to_owned),
            address: call.address.clone(),
        }
        .key();
        let kind = match account {
            None => "anonymous",
            Some(_) if call.bearer() => "token",
            Some(_) => "password",
        };
        (format!("write:{key}"), kind.to_owned())
    }

    /// Counts `bytes` bytes received for writing on the client's quota (`BRIDGE_WRITE_MIB_PER_MINUTE`). Returns what is needed to
    /// give them back (`give_back`), or the refusal to return at once, before the write lock and before any read by
    /// a compute process: 429 with `Retry-After` when the client's minute is used up, 413 for a write larger
    /// than the whole quota, or that the same request can never fit with what it already holds (`own`).
    // The error is the response to the client (`Outcome`), as in `token_gate`.
    #[allow(clippy::result_large_err)]
    pub fn charge_write(
        &self,
        call: &Call,
        account: Option<&str>,
        own_and_bytes: (u64, u64),
    ) -> Result<ops::Ticket, Outcome> {
        let (key, label) = self.volume_key(call, account);
        ops::Volume::hold(&self.volume, &key, &label, own_and_bytes, Instant::now())
            .map_err(|refused| self.write_refusal(refused))
    }

    /// The response to a write the quota refuses: 429 with `Retry-After: 60` (`WRITE_VOLUME_RETRY_SECONDS`), or 413
    /// for a request that exceeds the whole quota on its own.
    fn write_refusal(&self, refused: ops::Charge) -> Outcome {
        match refused {
            ops::Charge::Wait => {
                self.metrics.throttled.fetch_add(1, Ordering::Relaxed);
                Outcome::plain(
                    429,
                    WRITE_VOLUME_SPENT,
                    Some(ops::WRITE_VOLUME_RETRY_SECONDS),
                )
            }
            ops::Charge::Never => Outcome::plain(413, WRITE_VOLUME_NEVER, None),
            // `hold` never refuses with `Taken`: should it, the bridge says so rather than send a 413 for nothing
            ops::Charge::Taken => {
                crate::ops::warn(
                    "internal bridge error: a write admitted by the quota was handled as a refusal",
                );
                Outcome::plain(500, "internal bridge error", None)
            }
        }
    }

    /// Prepares the second and last run of an update GreyCat computes, which GreyCat refused on its slice, writing
    /// nothing: it needs `needs.bytes` bytes of triples, of which `paid` are already counted for its body. When no
    /// other operation follows the one refused, `reservation` becomes exactly what the update needs; otherwise, the
    /// whole free rest of the client's quota, at least what it needs so far (`settle` gives back what it does not
    /// write). All or nothing. The second run then counts as one more request against the per-client throttle
    /// (`rate`: its key and own rate), taken even from an empty bucket, which the client then pays back by waiting.
    /// Otherwise, the response to give: 413 if it needs more than the whole quota, 429 with `Retry-After: 60`.
    fn reserve_needed(
        &self,
        reservation: &mut ops::Reservation<'_>,
        label: &str,
        paid: u64,
        needs: Needs,
        rate: Option<&(String, Option<u64>)>,
    ) -> Result<(), (protocol::Response, Option<u64>)> {
        let now = Instant::now();
        // Decided outside the accounts lock: `per_minute` never changes, and the request is judged on its own, so the
        // answer is the same as under the lock.
        if needs.bytes > self.volume.per_minute() {
            self.volume.refused(label);
            return Err((plain(413, WRITE_VOLUME_NEVER), None));
        }
        let bytes = needs.bytes.saturating_sub(paid);
        let charge = if needs.follows {
            reservation.at_least(bytes, now)
        } else {
            reservation.exactly(bytes, now)
        };
        match charge {
            ops::Charge::Taken => {
                if let Some((key, own_rate)) = rate {
                    self.throttle.again(key, now, *own_rate);
                }
                Ok(())
            }
            ops::Charge::Wait => {
                self.metrics.throttled.fetch_add(1, Ordering::Relaxed);
                Err((
                    plain(429, WRITE_VOLUME_SPENT),
                    Some(ops::WRITE_VOLUME_RETRY_SECONDS),
                ))
            }
            ops::Charge::Never => Err((plain(413, WRITE_VOLUME_NEVER), None)),
        }
    }

    /// The response to a second run that GreyCat refused again on what was reserved for it. It states what the update
    /// needs now (`needs`): 413 beyond the whole quota; 429 with `Retry-After: 60` when the second run had the whole
    /// free rest (other operations followed, and one of them writes more); otherwise 409 (`WRITE_VOLUME_GREW`: what
    /// the update reads or computes changed between the two runs).
    fn refused_again(
        &self,
        label: &str,
        needs: Needs,
        whole_rest: bool,
    ) -> (protocol::Response, Option<u64>) {
        self.volume.refused(label);
        // outside the accounts lock, as in `reserve_needed`: `per_minute` never changes
        if needs.bytes > self.volume.per_minute() {
            (plain(413, WRITE_VOLUME_NEVER), None)
        } else if whole_rest {
            // (`bridge_rate_limited_total` counts the 429 refusals only: neither the 413 nor the 409)
            self.metrics.throttled.fetch_add(1, Ordering::Relaxed);
            (
                plain(429, WRITE_VOLUME_SPENT),
                Some(ops::WRITE_VOLUME_RETRY_SECONDS),
            )
        } else {
            (plain(409, WRITE_VOLUME_GREW), None)
        }
    }

    /// `charge_write`, for what is never given back: a received `LOAD` document, a send of changes. Admitted, it is
    /// held with the request (`Call::held_writes`) until the request ends. `body`: the size of the request's body, held
    /// with it (at least `ops::WRITE_FLOOR`): when the request, with its documents already held, can never fit within
    /// the quota, 413, and a client that waited would only send it again for nothing. Otherwise a refusal is 429 with
    /// `Retry-After: 60`, whatever the request keeps.
    pub fn write_volume_refused(
        &self,
        call: &Call,
        account: Option<&str>,
        body: u64,
        bytes: u64,
    ) -> Option<Outcome> {
        // what the request keeps whatever happens: its documents and sends already admitted, never given back
        let kept = ops::locked(&call.held_writes, "writes held by a request")
            .iter()
            .map(ops::Ticket::bytes)
            .fold(0, u64::saturating_add);
        let own = kept.saturating_add(body.max(ops::WRITE_FLOOR));
        let (key, label) = self.volume_key(call, account);
        match ops::Volume::hold(&self.volume, &key, &label, (own, bytes), Instant::now()) {
            Ok(ticket) => {
                ops::locked(&call.held_writes, "writes held by a request").push(ticket);
                None
            }
            Err(refused) => Some(self.write_refusal(refused)),
        }
    }

    /// Gives back to the quota a write counted by `charge_write` and refused with nothing written: before anything was
    /// sent to GreyCat, or refused by GreyCat or by the quota itself with nothing written (`listen::wrote_nothing`).
    pub fn give_back_write(&self, ticket: Option<&ops::Ticket>) {
        if let Some(ticket) = ticket {
            ticket.give_back();
        }
    }

    /// Reads the size of GreyCat's storage (`diagnostic::storage_bytes`), within the health check's duration.
    pub fn survey_storage(&self) {
        let read = source::under_deadline(Some(Instant::now() + self.config.health_time), || {
            self.source.stored_bytes()
        });
        self.storage.surveyed(read.map_err(|e| e.0));
    }

    /// Reads the storage size every `BRIDGE_STORE_SIZE_POLL_SECONDS`, on its own thread, while the bridge runs.
    fn survey_storage_in_background(self: &Arc<Self>) {
        let bridge = Arc::clone(self);
        let spawned = std::thread::Builder::new()
            .name("storage-reading".into())
            .spawn(move || {
                loop {
                    std::thread::sleep(bridge.config.storage_every);
                    bridge.survey_storage();
                }
            });
        if let Err(e) = spawned {
            ops::warn(&format!(
                "cannot launch the storage size reading thread: {e}"
            ));
            eprintln!("cannot launch the storage size reading thread: {e}");
            std::process::exit(1);
        }
    }

    /// The architecture of a read that the bridge passes to GreyCat's engine without a compute process: GreyCat
    /// computes, the bridge waits for its response. None for a write, which always runs to completion, nor for what a
    /// compute process handles (embedded Oxigraph architecture, token, `/store`): the bridge can stop those when the client leaves.
    pub fn read_by_greycat(&self, call: &Call, body: &[u8]) -> Option<&'static str> {
        let route = call.url.split('?').next().unwrap_or("");
        let in_greycat = call.in_greycat || self.settings_of(call).engine_in_source;
        let delegated = call.bearer() && self.tokens.is_some();
        let aside = self.in_child
            || !in_greycat
            || delegated
            || route == "/store"
            || route.starts_with("/store/")
            || call.writes(body)
            || self.may_call(call, body);
        (!aside).then_some("greycat")
    }

    /// True if the request may query another instance: it is computed in a separate process, in both
    /// architectures. Done in the bridge itself, its parsing and rewriting would be outside any deadline, and
    /// the parser takes exponential time to read some short texts. The `Bridge-Federation` marker, which a client
    /// can set, never changes the path of the read (see `federation::relayed_with_a_block`).
    fn may_call(&self, call: &Call, body: &[u8]) -> bool {
        self.federation.is_some() && federation::may_call(&call.url, body)
    }

    /// Reserves, before the computation, the remote calls a request may send: one per `SERVICE` block of its text,
    /// `federation::CALLS_MAX` at most (`federation::calls_wanted`), taken from its client's ceiling (checked account,
    /// otherwise address, IPv6 per /64), and for a client without an account in IPv6, from the ceiling of its /48. Returns the client's key,
    /// the key of its /48, and the number reserved.
    ///
    /// The /48 ceiling matters because a client that holds a /48 can change /64 on every request: it would make
    /// the bridge send 35 false identities to B in a few seconds, and B would shut A out for all its clients.
    fn remote_reserved(
        &self,
        call: &Call,
        account: Option<&str>,
        body: &[u8],
    ) -> Option<(String, Option<String>, u64)> {
        if !self.may_call(call, body) {
            return None;
        }
        let now = Instant::now();
        let key = format!(
            "federation:{}",
            account.map_or_else(|| guess_scope(&call.address), str::to_owned)
        );
        let wide = account
            .is_none()
            .then(|| guess_scope_48(&call.address))
            .flatten()
            .map(|scope| format!("federation:{scope}"));
        let wanted = federation::calls_wanted(&call.url, body);
        let most = wide.as_ref().map_or(wanted, |wide| {
            self.remote_calls_48.take_up_to(wide, now, wanted)
        });
        let taken = self.remote_calls.take_up_to(&key, now, most);
        // what the /64 did not take goes back to the /48 at once, without counting as sent
        if let Some(wide) = &wide {
            self.remote_calls_48
                .settle(wide, now, most - taken, most - taken);
        }
        Some((key, wide, taken))
    }

    /// Handles an admitted request, body read. `cancel` is raised if the client leaves: the computation stops.
    /// `launched`: the request's compute process, launched before the write lock, which has read the request and
    /// waits for the bridge's go-ahead, or what it returned while reading (`isolate::start`, called by `listen.rs`).
    pub fn handle(
        &self,
        call: &Call,
        account: Option<String>,
        body: &bytes::Bytes,
        cancel: spareval::CancellationToken,
        launched: Option<Result<isolate::Running, Outcome>>,
    ) -> Outcome {
        let config = &self.config;
        let settings = self.settings_of(call);
        let (method, url, content_type, accept, authorization) = (
            &call.method,
            &call.url,
            &call.content_type,
            &call.accept,
            &call.authorization,
        );
        let (in_greycat, address, id, now, started) = (
            call.in_greycat,
            &call.address,
            &call.id,
            call.now,
            call.started,
        );
        let bearer = authorization
            .as_deref()
            .and_then(|value| value.strip_prefix("Bearer "))
            .map(str::trim);
        let document_max = config.document_max;
        // the document of a `LOAD` is read under the request's clock (`update::loaded`, `parse::loaded`)
        let load = move |address: &str| fetch(address, document_max);
        let (mut architecture, mut calls, mut rows) = ("bridge", 0, 0);
        let mut held: Option<ops::Held> = None;
        // what the token cost the compute process of THIS request: zero while none has handled it
        let mut token_ms = 0;
        // the response came during the computation of a federated query (`Outcome::spared`)
        let mut spared = false;
        // the `LOAD` documents the compute process received under the lock (`Outcome::loaded_late`)
        let mut loaded_late = 0;
        // An update that GreyCat computes (GreyCat-native architecture, outside `/store`): the bridge reserves a slice of the
        // client's quota for it, GreyCat refuses it entirely beyond that and states what it needs, and returns what it wrote
        // (`Outcome::written`). What the body has already taken from the quota (`listen.rs`) counts too.
        let route = url.split('?').next().unwrap_or("");
        let greycat_writes = (in_greycat || settings.engine_in_source)
            && call.writes(body)
            && route != "/store"
            && !route.starts_with("/store/");
        let paid = (body.len() as u64).max(ops::WRITE_FLOOR);
        let (volume_key, volume_label) = self.volume_key(call, account.as_deref());
        // the reservation of an update GreyCat computes, settled at the end whatever happens (`ops::Reservation`)
        let mut reserved: Option<ops::Reservation<'_>> = None;
        let mut written: Option<u64> = None;
        // the update GreyCat computes ran a second time (`reserve_needed`): with the whole free rest when other
        // operations followed the one first refused (true), with exactly what it needs otherwise (false)
        let mut second_run: Option<bool> = None;
        // the refusal of that second run before it is sent: the response then given
        let mut not_run_again: Option<(protocol::Response, Option<u64>)> = None;
        // the per-client throttle key and own rate of this request, for the unit of a second run
        let mut rate: Option<(String, Option<u64>)> = None;
        // the remote calls this request may still send: reserved by the bridge for its compute process
        let remote_left = Arc::new(std::sync::atomic::AtomicU64::new(call.remote_allowed));
        if self.in_child {
            isolate::remote_left_is(Arc::clone(&remote_left));
        }
        let throttled = |message: String, seconds: u64| {
            self.metrics.throttled.fetch_add(1, Ordering::Relaxed);
            (plain(429, message), Some(seconds))
        };
        // the per-client throttle key once the rate is taken: to give it back if the token is refused
        let charged: std::cell::Cell<Option<String>> = std::cell::Cell::new(None);
        let for_metrics = url == "/metrics" && method == "GET";
        let (response, retry_after): (protocol::Response, Option<u64>) = 'answer: {
            let request = Request {
                method,
                url,
                content_type: content_type.as_deref(),
                accept: accept.as_deref(),
                authorization: authorization.as_deref(),
                body,
            };
            // the identities the client gives to the remote instances, read before any call: never for a client without
            // an account or token, never the identity the request presents to this bridge
            if account.is_none()
                && !call.service_authorization.is_empty()
                && self.federation.is_some()
            {
                break 'answer (plain(400, federation::ANONYMOUS), None);
            }
            let identities = match federation::Instances::identities(
                self.federation.as_deref(),
                &call.service_authorization,
            ) {
                Ok(identities) => identities,
                Err(refused) => break 'answer (plain(400, refused), None),
            };
            if let Some(rank) = identities
                .iter()
                .position(|(_, value)| federation::own_identity(value, authorization.as_deref()))
            {
                break 'answer (plain(400, federation::own_identity_refused(rank + 1)), None);
            }
            let refusal = |refusal: tokens::Refusal| match refusal {
                tokens::Refusal::Invalid(reason) => (plain(401, reason), None),
                tokens::Refusal::Forbidden(reason) => (plain(403, reason), None),
            };
            if for_metrics {
                let counters = protocol::Response {
                    status: 200,
                    content_type: "text/plain; version=0.0.4; charset=utf-8".into(),
                    body: format!(
                        "{}# HELP bridge_pending_memory_bytes Bytes held for received bodies and responses not yet sent.\n# TYPE bridge_pending_memory_bytes gauge\nbridge_pending_memory_bytes {}\n{}{}",
                        self.metrics.render(Instant::now()),
                        self.bytes.held(),
                        self.volume.render(),
                        self.storage.render()
                    )
                    .into_bytes(),
                    location: None,
                };
                break 'answer (counters, None);
            }
            let asked_architecture = if in_greycat || settings.engine_in_source {
                "greycat"
            } else {
                "oxigraph"
            };
            // tokens are only admitted in the GreyCat-native architecture if the bridge is set to allow it
            if bearer.is_some() && asked_architecture == "greycat" && !config.tokens_greycat_native
            {
                break 'answer (
                    plain(
                        403,
                        "this endpoint does not admit tokens through the GreyCat engine (BRIDGE_TOKENS_GREYCAT_NATIVE): use /sparql",
                    ),
                    None,
                );
            }
            // the token is checked in full: for this exact request, at this moment
            let mut words_denied = false;
            // With a token, its rules never run in the bridge: all the handling happens in the computation
            // process, in both architectures. The bridge only keeps the per-client throttle, with the rate read at admission.
            let delegated = bearer.is_some() && self.tokens.is_some() && !self.in_child;
            let grant = match (bearer, &self.tokens) {
                (Some(_), Some(_)) if delegated => None,
                (Some(token), Some(tokens)) => {
                    let context = protocol::context(
                        &request,
                        settings,
                        self.source.as_ref(),
                        asked_architecture,
                        address,
                        now.as_secs(),
                    );
                    // each graph named by an upload is a fact given to the token: their number is bounded
                    if context.point == "store"
                        && context.more_targets.len() > protocol::DEPOSIT_GRAPHS_MAX
                    {
                        break 'answer (
                            plain(
                                413,
                                format!(
                                    "upload refused: with a token, a document names no more than {} distinct graphs. Send the document in several parts.",
                                    protocol::DEPOSIT_GRAPHS_MAX
                                ),
                            ),
                            None,
                        );
                    }
                    // the holder's rules run here: in a compute process, the watchdog thread bounds their duration
                    isolate::token_check_begins();
                    let grant = match tokens.check(token, &context) {
                        Ok(grant) => grant,
                        Err(refused) => {
                            isolate::token_check_ends();
                            break 'answer refusal(refused);
                        }
                    };
                    // a token only applies to a request the bridge can read: otherwise it can tell its rules nothing about it
                    if context.unreadable {
                        break 'answer (
                            plain(400, "request the bridge cannot read: refused with a token"),
                            None,
                        );
                    }
                    // The query text does not say everything: a predicate can be computed while it runs.
                    // If the token would refuse this query with word search, the refusal is kept at the source.
                    if !context.features.iter().any(|feature| feature == "words") {
                        let mut with_words = context.clone();
                        with_words.features.push("words".into());
                        words_denied = matches!(
                            tokens.check(token, &with_words),
                            Err(tokens::Refusal::Forbidden(_))
                        );
                    }
                    isolate::token_check_ends();
                    Some(grant)
                }
                _ => None,
            };
            architecture = asked_architecture;
            if self.in_child {
                // the compute process's watchdog thread returns its refusals under the request's architecture
                isolate::architecture_is(architecture);
            }
            // in a compute process, the per-client throttle is already passed: the bridge holds it
            let _entered = if self.in_child {
                None
            } else {
                // the per-client throttle: per admitted account, otherwise per address
                let key = ops::Caller {
                    account: account.clone(),
                    address: address.clone(),
                }
                .key();
                let own_rate = if delegated {
                    call.own_rate
                } else {
                    grant
                        .as_ref()
                        .and_then(|grant| grant.limits.get("requests_per_minute").copied())
                };
                // (the HTTP layer has already passed a write that waited for the lock through it: see `enter_throttle`)
                match if call.throttled {
                    ops::Verdict::Go
                } else {
                    self.throttle.enter_at(&key, started, own_rate)
                } {
                    ops::Verdict::Wait(seconds) => {
                        break 'answer throttled(
                            format!(
                                "{TOO_FAST}: come back in {seconds} s (BRIDGE_CLIENT_REQUESTS_PER_MINUTE)"
                            ),
                            seconds,
                        );
                    }
                    ops::Verdict::Busy => {
                        break 'answer throttled(TOO_MANY_AT_ONCE.into(), 1);
                    }
                    ops::Verdict::Go => {}
                }
                self.metrics.running.fetch_add(1, Ordering::Relaxed);
                charged.set(Some(key.clone()));
                rate = Some((key.clone(), own_rate));
                Some(Entered {
                    bridge: self,
                    key: (!call.throttled).then_some(key),
                })
            };
            // Embedded Oxigraph architecture: the computation runs in a separate process, which the bridge can stop (see isolate.rs).
            // The token is checked and the per-client throttle passed here, before launching anything.
            // In the GreyCat-native architecture, the bridge only passes `/sparql` requests to GreyCat. But the Graph Store protocol
            // (`/store`) is handled by the bridge in both architectures: it parses the document and prepares the write, or
            // rewrites a graph it read. That work also goes to a separate process, under its hard memory
            // ceiling: in the bridge, a 100 MiB document would take several times its size, outside any budget.
            let computed = architecture == "oxigraph"
                || delegated
                || url
                    .split('?')
                    .next()
                    .is_some_and(|route| route == "/store" || route.starts_with("/store/"))
                || self.may_call(call, body);
            if !self.in_child && (computed || launched.is_some()) {
                // The ceiling of federated calls: a call is counted before it is sent, whatever the instance's
                // response. What the computation did not send is given back. What a killed process says is not.
                // (A process launched before the lock computes a write, which queries no instance: nothing
                // is reserved for it.)
                let reserved_calls = if launched.is_some() {
                    None
                } else {
                    self.remote_reserved(call, account.as_deref(), body)
                };
                // the slice of the quota for a token update that GreyCat computes, passed to the compute process
                if greycat_writes && launched.is_none() {
                    reserved = Some(self.volume.reserve(
                        &volume_key,
                        &volume_label,
                        Instant::now(),
                    ));
                }
                let reserving = Call {
                    remote_allowed: reserved_calls.as_ref().map_or(0, |(_, _, taken)| *taken),
                    write_left: reserved.as_ref().map_or(0, ops::Reservation::bytes),
                    ..call.clone()
                };
                let fresh = launched.is_none();
                let mut outcome = match launched {
                    // launched before the write lock, which the HTTP layer has taken since: its bound applies
                    Some(Ok(running)) => running.finish_under_lock(self, &cancel),
                    Some(Err(read)) => read,
                    None => isolate::run(
                        self,
                        &reserving,
                        account.as_deref(),
                        body,
                        &cancel,
                        architecture,
                    ),
                };
                // Refused by GreyCat on its slice, writing nothing, the update runs once more in a new compute process,
                // under the same deadline (counted from the request's arrival), with what it needs (`reserve_needed`).
                if fresh
                    && outcome.written == Some(0)
                    && let Some(reservation) = reserved.as_mut()
                    && let Some(needs) =
                        greycat_needs(outcome.response.status, &outcome.response.body)
                {
                    second_run = Some(needs.follows);
                    match self.reserve_needed(
                        reservation,
                        &volume_label,
                        paid,
                        needs,
                        rate.as_ref(),
                    ) {
                        Ok(()) => {
                            let again = Call {
                                remote_allowed: outcome.remote_left,
                                write_left: reservation.bytes(),
                                ..reserving.clone()
                            };
                            let first = outcome;
                            outcome = isolate::run(
                                self,
                                &again,
                                account.as_deref(),
                                body,
                                &cancel,
                                architecture,
                            );
                            outcome.calls += first.calls;
                            outcome.rows += first.rows;
                            outcome.token_ms += first.token_ms;
                            outcome.loaded_late += first.loaded_late;
                        }
                        Err(refusal) => not_run_again = Some(refusal),
                    }
                }
                if let Some((key, wide, taken)) = reserved_calls {
                    let ended = Instant::now();
                    self.remote_calls
                        .settle(&key, ended, taken, outcome.remote_left);
                    if let Some(wide) = &wide {
                        self.remote_calls_48
                            .settle(wide, ended, taken, outcome.remote_left);
                    }
                    // (a 429 from the compute process of a federated query: its call ceiling. Only the bridge knows when
                    // a call frees up.)
                    if outcome.response.status == 429 {
                        let wait_48 =
                            wide.map_or(0, |wide| self.remote_calls_48.wait(&wide, ended));
                        outcome.retry_after =
                            Some(self.remote_calls.wait(&key, ended).max(wait_48));
                    }
                }
                (calls, rows) = (outcome.calls, outcome.rows);
                held = outcome.held;
                token_ms = outcome.token_ms;
                spared = outcome.spared;
                loaded_late = outcome.loaded_late;
                written = outcome.written;
                break 'answer (outcome.response, outcome.retry_after);
            }
            // a token may carry limits lower than the bridge's, never higher
            let lowered = |name: &str, of_bridge: u64| {
                grant
                    .as_ref()
                    .map_or(of_bridge, |grant| grant.limit(name, of_bridge))
            };
            let seconds = lowered(
                "duration_seconds",
                config.request_time.map_or(0, |time| time.as_secs()),
            );
            // (a huge duration in a token must not overflow the deadline computation: it bounds nothing)
            let deadline = if seconds > 0 {
                started.checked_add(Duration::from_secs(seconds))
            } else {
                None
            };
            if self.in_child {
                // the compute process's watchdog thread stops everything at this deadline, computation in progress or not
                isolate::deadline_is(deadline);
            }
            let answer_max =
                lowered("response_mib", config.answer_max >> 20).saturating_mul(1 << 20);
            // the bridge's limits count everything read from GreyCat
            let narrowed = grant.as_ref().is_some_and(tokens::Grant::narrows_data);
            let counted = source::Counted::new(
                self.source.as_ref(),
                self.trace,
                source::Limits {
                    deadline,
                    calls_max: config.calls_max,
                    rows_max: config.rows_max,
                },
            )
            .mirrored();
            // under the rights filter, this counter also counts what is hidden from the holder: it keeps its figures quiet
            let counted = if narrowed { counted.quiet() } else { counted };
            // the token's rights apply to everything read and written for this request
            let restricted = grant
                .as_ref()
                .filter(|grant| grant.narrows_data())
                .map(|grant| source::Restricted::new(&counted, grant));
            let visible: &dyn source::Source = match &restricted {
                Some(restricted) => restricted,
                None => &counted,
            };
            // the token's limits only count what its holder has the right to see: reaching a limit
            // teaches it nothing about what is hidden from it
            let of_token = grant.as_ref().map(|_| {
                source::Counted::new(
                    visible,
                    false,
                    source::Limits {
                        deadline,
                        calls_max: lowered("calls", config.calls_max),
                        rows_max: lowered("triples", config.rows_max),
                    },
                )
            });
            let counted_for_token: &dyn source::Source = match &of_token {
                Some(of_token) => of_token,
                None => visible,
            };
            let without_words = words_denied.then_some(source::NoWords {
                inner: counted_for_token,
            });
            let seen: &dyn source::Source = match &without_words {
                Some(guarded) => guarded,
                None => counted_for_token,
            };
            // the watchdog interrupts the computation at the deadline, even if the request reads nothing from GreyCat
            let _watched = deadline.map(|deadline| self.watchdog.watch(deadline, cancel.clone()));
            // the memory taken by the request is counted on this thread: beyond the ceiling, the computation is stopped
            let _memory = mem::watch(
                lowered("memory_mib", config.memory_max >> 20).saturating_mul(1 << 20),
                Some(cancel.clone()),
            );
            let writing = Writing {
                // zero trust: `Authorization` is never sent on, each instance receives only the identity given for it
                identified: identities
                    .iter()
                    .map(|(address, _)| address.clone())
                    .collect(),
                remote: self.federation.as_ref().map(|instances| {
                    instances.session(identities, call.relayed, Arc::clone(&remote_left))
                }),
                words: Some(Arc::clone(&self.words)),
                load: &load,
                mark: id,
                cancel: Some(cancel),
                answer_max,
                granted: grant.as_ref().map(|grant| grant.write),
            };
            // the word search calls happen outside the counted source: they have their own ceiling, the same one
            // in the GreyCat-native architecture, the bridge does not see what GreyCat reads: the token's rights and limits are passed to it
            let of_grant = grant
                .as_ref()
                .filter(|_| architecture == "greycat")
                .map(|grant| source::Rights {
                    // readable: the graphs open for reading and those open for writing, as in the embedded Oxigraph architecture
                    readable: grant.read_graphs.as_ref().map(|read| {
                        read.iter()
                            .chain(grant.write_graphs.iter().flatten())
                            .cloned()
                            .collect()
                    }),
                    no_words: words_denied,
                    closed: grant.closed_graphs.clone(),
                    visible: grant.only_predicates.clone(),
                    hidden: grant.hidden_predicates.clone(),
                    // never the token's raw value: a huge duration would overflow GreyCat's computation
                    seconds: if grant.limits.contains_key("duration_seconds") {
                        seconds.min(config::YEAR)
                    } else {
                        0
                    },
                    rows: if grant.limits.contains_key("triples") {
                        lowered("triples", config.rows_max)
                    } else {
                        0
                    },
                    writable: grant.write_graphs.clone(),
                });
            // before each replay of a conflicting write, the token is judged again: it may have expired in the meantime
            let still_valid = || {
                bearer
                    .zip(self.tokens.as_ref())
                    .filter(|_| grant.is_some())
                    .map(|(token, tokens)| {
                        let (token, tokens) = (token.to_owned(), tokens.clone());
                        Box::new(move || {
                            isolate::token_check_begins();
                            let valid = tokens
                                .identity(
                                    &token,
                                    SystemTime::now()
                                        .duration_since(UNIX_EPOCH)
                                        .unwrap_or_default()
                                        .as_secs(),
                                )
                                .is_ok();
                            isolate::token_check_ends();
                            valid
                        }) as Box<dyn Fn() -> bool>
                    })
            };
            if self.in_child {
                // The timed read: everything the request will parse with an Oxigraph parser is read here, before any
                // call to GreyCat, then the bridge learns of it and gives its go-ahead (after taking the write lock
                // for a write in the embedded Oxigraph architecture). The computation reuses what was read (see `read`).
                // Under the request's deadline, so that fetching a `LOAD` document never exceeds it.
                let narrowing = grant.as_ref().filter(|grant| grant.narrows_data());
                source::under_deadline(deadline, || {
                    protocol::read_ahead(&request, settings, &writing, &|graph| {
                        narrowing.is_none_or(|grant| grant.writes(graph))
                    })
                });
                isolate::read_done();
            }
            // The most triple bytes an update computed by GreyCat may write: what is already counted for it, plus
            // the slice of the quota reserved here (in a compute process: reserved by the bridge, `write_left`).
            if greycat_writes && !self.in_child {
                reserved = Some(
                    self.volume
                        .reserve(&volume_key, &volume_label, Instant::now()),
                );
            }
            let mut extra_first = 0;
            let ((response, extra, over), wrote) = loop {
                let most = greycat_writes.then(|| {
                    paid.saturating_add(if self.in_child {
                        call.write_left
                    } else {
                        reserved.as_ref().map_or(0, ops::Reservation::bytes)
                    })
                });
                let run = source::under_write_most(most, || {
                    source::under_deadline(deadline, || {
                        protocol::under_token(still_valid(), || {
                            source::under_rights(of_grant.clone(), || {
                                // in the bridge itself, a GreyCat response takes its place on the memory budget before it is read.
                                // A compute process has its own hard ceiling
                                let room = (!self.in_child).then(|| source::Room {
                                    budget: Arc::clone(&self.bytes),
                                    client: call.address.clone(),
                                });
                                source::under_room(room, || {
                                    source::under_budget(lowered("calls", config.calls_max), || {
                                        protocol::capped(
                                            answer(&request, seen, settings, &writing),
                                            answer_max,
                                        )
                                    })
                                })
                            })
                        })
                    })
                });
                // Refused by GreyCat on its slice, writing nothing: once more, under the same deadline, with what it
                // needs (`reserve_needed`; in a compute process, the bridge runs it again: see above).
                if second_run.is_some() || self.in_child || run.1 != Some(0) {
                    break run;
                }
                let (Some(reservation), Some(needs)) = (
                    reserved.as_mut(),
                    greycat_needs(run.0.0.status, &run.0.0.body),
                ) else {
                    break run;
                };
                second_run = Some(needs.follows);
                if let Err(refusal) =
                    self.reserve_needed(reservation, &volume_label, paid, needs, rate.as_ref())
                {
                    not_run_again = Some(refusal);
                    break run;
                }
                extra_first = run.0.1;
            };
            if greycat_writes {
                written = wrote;
            }
            (calls, rows) = counted.totals();
            calls += extra + extra_first;
            // The room GreyCat's response took on the budget while it was read follows the response until it is
            // sent: it is not given back then taken again. An error response, which is small, gives it back.
            let kept = source::kept_room();
            if response.body.len() > 64 << 10 {
                held = kept;
            }
            if mem::over() {
                break 'answer (
                    plain(
                        500,
                        format!(
                            "the query failed: {}: {}",
                            source::TOO_MUCH,
                            mem::too_big(call.writes_document())
                        ),
                    ),
                    None,
                );
            }
            if over {
                // a word search stopped part way would give an incomplete response: it is refused entirely
                let late = deadline.is_some_and(|deadline| Instant::now() >= deadline);
                let reason = if late {
                    source::TOO_LONG
                } else {
                    source::TOO_MUCH
                };
                break 'answer (
                    plain(
                        if late { 504 } else { 500 },
                        format!("the query failed: {reason} during the word search"),
                    ),
                    None,
                );
            }
            // no room for now: the client knows when to come back
            let retry = match response.status {
                503 => Some(2),
                // the client's ceiling of federated calls: a first estimate, which the bridge replaces with the delay
                // it knows (see `Window::wait`)
                429 => Some(60u64.div_ceil(config.federation_per_minute.max(1))),
                _ => None,
            };
            (response, retry)
        };
        // The quota reservation is given back, and what GreyCat wrote beyond what was already counted stays counted.
        // Without a response from GreyCat (call cut, compute process stopped), what was written is unknown: the whole
        // reservation stays counted. (A reservation dropped on the way, by a panic, counts in full too.)
        // A second run refused before it is sent gives its refusal (`reserve_needed`). GreyCat's refusal of a second
        // run gives `refused_again`. A refusal that states no figure is a mismatch between GreyCat and the bridge:
        // 500, not a quota refusal.
        let (response, retry_after) = match reserved {
            Some(reservation) => {
                let used = written.map_or(reservation.bytes(), |bytes| bytes.saturating_sub(paid));
                reservation.settle(used, Instant::now());
                let spent = greycat_spent(response.status, &response.body).is_some();
                if let Some(refusal) = not_run_again {
                    refusal
                } else if !spent {
                    (response, retry_after)
                } else if let (Some(whole_rest), Some(needs)) =
                    (second_run, greycat_needs(response.status, &response.body))
                {
                    self.refused_again(&volume_label, needs, whole_rest)
                } else {
                    (plain(500, WRITE_VOLUME_UNSAID), None)
                }
            }
            None => (response, retry_after),
        };
        // A properly signed token refused for this request (expired, or not allowing it) counts against the address
        // that presents it, like a wrong password: replaying it endlessly ends in 429, without computing anything more.
        // What a token cost in computation is counted from the figure returned by the compute process, not from
        // the status: a client that leaves before the cut (499) or a deadline (504) does not escape it. After
        // a few overruns, the origin token is suspended.
        let heavy = bearer.is_some()
            && !self.in_child
            && (token_ms >= isolate::HEAVY_MS
                || response.body.starts_with(tokens::TOO_HEAVY.as_bytes()));
        if let (Some(token), true, Some(tokens)) = (bearer, heavy, &self.tokens) {
            tokens.note_heavy(token, started);
        }
        if let (Some(_), false) = (bearer, self.in_child) {
            // (a refusal of the request is counted against the address when its response closes: see `close`. A heavy
            // token whose request succeeds is counted here.)
            if heavy && (spared || !Self::counts_against_address(response.status)) {
                self.guessed(address, started, true);
            }
            // A token refused before any work takes nothing from its holder's rate.
            // A refusal that comes after reads (right refused on the target graph) keeps its unit: the work is done.
            // So does a heavy token.
            if matches!(response.status, 401 | 403)
                && !heavy
                && calls == 0
                && rows == 0
                && let Some(key) = charged.take()
            {
                self.throttle.give_back(&key);
            }
        }
        // a conflicting write is replayed at once, a graph held by a bulk load later: the client knows when to try again
        // (the start of `protocol::GRAPH_CREATIONS_TOLD`: `said` reads only the first 400 bytes, shorter than the message)
        let said = |what: &str| {
            String::from_utf8_lossy(&response.body[..response.body.len().min(400)]).contains(what)
        };
        let retry_after = match response.status {
            409 if said(protocol::CONFLICTING) => Some(1),
            503 if said(protocol::HELD) => Some(60),
            429 if said("too many graphs created") => Some(60),
            _ => retry_after,
        };
        Outcome {
            response,
            retry_after,
            architecture,
            calls,
            rows,
            held,
            token_ms,
            remote_left: 0,
            spared,
            loaded_late,
            written,
        }
    }

    /// Writes a request's log line, counts the response, and prepares it for sending.
    /// Every response goes through here, HTTP layer refusals included: each has its identifier and its line.
    pub fn close(
        &self,
        call: &Call,
        account: Option<String>,
        outcome: Outcome,
        body: &[u8],
    ) -> Handled {
        let Outcome {
            mut response,
            mut retry_after,
            architecture,
            calls,
            rows,
            mut held,
            spared,
            loaded_late,
            ..
        } = outcome;
        // the `LOAD` documents received under the lock count on the client's quota, without refusal: the write is done
        if loaded_late > 0 && !self.in_child {
            let (key, label) = self.volume_key(call, account.as_deref());
            self.volume.force(&key, &label, loaded_late, Instant::now());
        }
        // Every token request that ends refused counts against the address that presented it, like a wrong
        // password, wherever the refusal happens: admission, form of the request, right, body size. Replaying it
        // endlessly ends in 429, without reading anything more of the token.
        // Except a response that came during the computation of a federated query: nothing that happens there counts against the
        // client, only what is decided before counts.
        if call.bearer()
            && !self.in_child
            && !spared
            && Self::counts_against_address(response.status)
        {
            self.guessed(&call.address, call.started, true);
        }
        // A response larger than 64 KiB holds its place on the bridge's memory budget, without a gap, until it is sent.
        // Without room, the response is dropped at once for a refusal, and that refusal is what gets counted and
        // logged: 503 if coming back later may help, 500 if it exceeds one client's share. Nothing waits
        // here: this worker goes back to the other requests.
        // The client's share is counted under its keys (`Caller::keys`), like its body's.
        let shares = ops::Caller {
            account: account.clone(),
            address: call.address.clone(),
        }
        .keys();
        if response.body.len() > 64 << 10 && held.is_none() {
            let size = response.body.len() as u64;
            match self.bytes.try_take_as(&call.address, &shares, size) {
                Ok(taken) => held = Some(taken),
                Err(ops::NoRoom::Never) => {
                    response = plain(500, no_room_ever(size, self.bytes.most_at_once()))
                }
                Err(ops::NoRoom::NotNow) => {
                    response = plain(
                        503,
                        "the bridge holds too many responses waiting to be sent, for this client or for all: come back in a moment (BRIDGE_PENDING_MEMORY_MAX_MIB)\n",
                    );
                    retry_after = Some(2);
                }
            }
        }
        // Compression: the compressed copy of a counted response takes its place as it is written, then
        // the original gives back its own. Given back before compression, it would leave compression outside any count,
        // and the responses held could take up to twice the budget. Without room for the copy, the response goes as it is.
        let packed = match (
            &held,
            self.bytes.try_take_as(&call.address, &shares, 0).ok(),
        ) {
            (Some(_), Some(mut room)) => {
                ops::compressed_within(&response.body, call.accept_encoding.as_deref(), &mut room)
                    .inspect(|packed| {
                        held = (packed.len() > 64 << 10).then_some(room);
                    })
            }
            (Some(_), None) => None,
            (None, _) => ops::compressed(&response.body, call.accept_encoding.as_deref()),
        };
        let milliseconds = u64::try_from(call.started.elapsed().as_millis()).unwrap_or(u64::MAX);
        let bytes = response.body.len() as u64;
        // the health check and a successful read of the counters fill neither the log nor the counters.
        // A refusal on /metrics does leave its trace
        let quiet = call.url == "/health" || (call.url == "/metrics" && response.status == 200);
        if !quiet {
            self.metrics.record(
                architecture,
                response.status,
                milliseconds,
                calls,
                rows,
                bytes,
            );
            let (kind, detail) =
                ops::operation(&call.method, &call.url, call.content_type.as_deref(), body);
            let caller = ops::Caller {
                account,
                address: call.address.clone(),
            };
            // a log line stays short: a huge path or detail is cut in it
            let short = |text: &str| -> String {
                if text.len() > 500 {
                    format!(
                        "{}… ({} bytes)",
                        text.chars().take(500).collect::<String>(),
                        text.len()
                    )
                } else {
                    text.to_owned()
                }
            };
            let (path, detail) = (
                short(call.url.split('?').next().unwrap_or("")),
                short(&detail),
            );
            let record = ops::Record {
                id: &call.id,
                method: &call.method,
                path: &path,
                architecture,
                kind,
                detail: &detail,
                status: response.status,
                milliseconds,
                calls,
                rows,
                bytes,
                caller: &caller,
            };
            ops::say(&ops::line(
                &record,
                call.now.as_secs(),
                self.config.log_json,
            ));
        }
        let mut headers: Vec<(&'static str, String)> = vec![
            ("Content-Type", response.content_type),
            ("X-Request-Id", call.id.clone()),
            ("Vary", "Accept-Encoding".into()),
            // the content is what its type says: a browser must not look for anything else in it (stored data)
            ("X-Content-Type-Options", "nosniff".into()),
        ];
        if packed.is_some() {
            headers.push(("Content-Encoding", "gzip".into()));
        }
        if let Some(address) = response.location {
            headers.push(("Location", address));
        }
        if let Some(seconds) = retry_after {
            headers.push(("Retry-After", seconds.to_string()));
        }
        if response.status == 401 {
            headers.push(("WWW-Authenticate", "Basic realm=\"sparql\"".into()));
        }
        if let Some(origin) = &self.config.cors_origin {
            headers.push(("Access-Control-Allow-Origin", origin.clone()));
            headers.push((
                "Access-Control-Allow-Methods",
                "GET, POST, PUT, DELETE, HEAD, OPTIONS".into(),
            ));
            headers.push((
                "Access-Control-Allow-Headers",
                "Authorization, Content-Type, Accept".into(),
            ));
            headers.push((
                "Access-Control-Expose-Headers",
                "X-Request-Id, Location, Retry-After".into(),
            ));
            headers.push(("Access-Control-Max-Age", "600".into()));
        }
        Handled {
            status: response.status,
            headers,
            body: packed.unwrap_or(response.body),
            held,
        }
    }
}

/// How long a /64 that presented a good password or a good token escapes the per-/48 count.
const KNOWN_64_FOR: Duration = Duration::from_secs(3600);
/// The number of known /64s beyond which the table is emptied of its expired entries.
const KNOWN_64_MAX: usize = 100_000;

/// What a request receives while the permissions of the bridge's GreyCat accounts have not been checked.
pub const ACCOUNTS_UNCHECKED: &str = "the bridge is waiting to check the permissions of its GreyCat accounts, which it does at GreyCat's first response";

impl Bridge {
    /// The refusal of every request while the GreyCat account check has not succeeded: 503, to retry in one
    /// second. The text is fixed: this refusal comes before any check of the client. The reason for the last failed
    /// read goes to the log only (`check_accounts_until_read`): returned, it would tell a passer-by that the bridge's
    /// GreyCat password is wrong, and for which account.
    fn accounts_refusal(&self) -> Option<Outcome> {
        if self.accounts_checked.load(Ordering::Acquire) {
            return None;
        }
        Some(Outcome::plain(
            503,
            format!("{ACCOUNTS_UNCHECKED}. Come back in a moment."),
            Some(1),
        ))
    }

    /// The GreyCat account check, repeated until it completes, once per second, on a separate thread.
    /// Succeeded: the bridge serves. Failed (an account that holds more than its role): the bridge stops, code 2,
    /// with the message, as at start-up.
    fn check_accounts_until_read(self: &Arc<Self>) {
        let bridge = Arc::clone(self);
        std::thread::spawn(move || {
            loop {
                std::thread::sleep(ACCOUNTS_RETRY);
                match greycat_accounts_checked(&bridge.source, bridge.config.health_time) {
                    Ok(None) => {
                        bridge.accounts_checked.store(true, Ordering::Release);
                        ops::say(
                            "permissions of the bridge's GreyCat accounts checked: the bridge is serving",
                        );
                        return;
                    }
                    Ok(Some(why)) => {
                        let mut unread = bridge
                            .accounts_unread
                            .lock()
                            .unwrap_or_else(std::sync::PoisonError::into_inner);
                        if *unread != why {
                            ops::warn(&format!(
                                "permissions of the bridge's GreyCat accounts still not read, the bridge returns 503: {why}"
                            ));
                            *unread = why;
                        }
                    }
                    Err(message) => {
                        ops::warn(&message);
                        eprintln!("{message}");
                        std::process::exit(2);
                    }
                }
            }
        });
    }
}

/// The interval between two attempts of the GreyCat account check.
const ACCOUNTS_RETRY: Duration = Duration::from_secs(1);

/// The GreyCat permissions a bridge account may hold: the read account reads. The write account reads and
/// writes. `public` is the permission of any caller. The names are GreyCat's permission names.
const READER_MAY_HOLD: [&str; 2] = ["public", "read"];
const WRITER_MAY_HOLD: [&str; 3] = ["public", "read", "write"];

/// Checks at start-up the permissions of the bridge's GreyCat accounts, read from GreyCat. `Err`: the message that
/// stops start-up, with the name of the setting and of the extra permissions, never a password.
/// Zero trust policy: stealing a bridge account, exposed to the internet, only gives its role. An account that
/// loads (`automate`) is therefore not accepted as a read account.
/// A read account that holds more than `public` and `read`, a write account that holds more than `public`,
/// `read` and `write`, or that lacks `write`, stop start-up. The read is bounded by
/// `BRIDGE_HEALTH_CHECK_TIMEOUT_SECONDS`. `Ok(None)`: both accounts are checked. `Ok(Some(reason))`: some permissions cannot be
/// read (GreyCat absent or slow, account not yet created by run.sh, password refused).
/// The bridge repeats the check until GreyCat's first response, and returns 503 until then
/// (`check_accounts_until_read`): with the bridge and GreyCat redeployed together (the usual case), permissions that cannot be
/// read at start-up would otherwise let the bridge serve without a check, for example with `GREYCAT_USER=automate`.
fn greycat_accounts_checked(
    source: &greycat::GreyCat,
    within: Duration,
) -> Result<Option<String>, String> {
    let deadline = Some(Instant::now() + within);
    let mut unread = None;
    for (writer, setting, may_hold) in [
        (false, "GREYCAT_USER", &READER_MAY_HOLD[..]),
        (true, "GREYCAT_WRITE_USER", &WRITER_MAY_HOLD[..]),
    ] {
        let Some(read) = source::under_deadline(deadline, || source.permissions(writer)) else {
            continue;
        };
        match read {
            Ok(held) => {
                let beyond: Vec<&str> = held
                    .iter()
                    .map(String::as_str)
                    .filter(|name| !may_hold.contains(name))
                    .collect();
                if !beyond.is_empty() {
                    let trade = if writer {
                        "read and write (role writer)"
                    } else {
                        "read (role reader)"
                    };
                    return Err(format!(
                        "{setting}: this GreyCat account also holds {}; a bridge account must only {trade}. The bridge is on the internet: stealing its account would give all of that. Give the bridge the account of its role (docs/security.md)",
                        beyond.join(", ")
                    ));
                }
                if writer && !held.iter().any(|name| name == "write") {
                    return Err(format!(
                        "{setting}: this GreyCat account lacks the write permission: no write from the bridge would get through. Give the bridge the writer account (docs/security.md)"
                    ));
                }
            }
            Err(e) => {
                let why = format!(
                    "permissions of the GreyCat account of {setting} not read: {}",
                    e.0
                );
                unread =
                    Some(unread.map_or(why.clone(), |before: String| format!("{before}; {why}")));
            }
        }
    }
    Ok(unread)
}

/// Builds the bridge from the environment: the same for the bridge and for a compute process.
/// Also returns GreyCat's address as the log shows it (`greycat_url_shown`). `Err`: the message of a missing or
/// unreadable setting.
fn build(
    variable: impl Fn(&str) -> Option<String> + Copy,
    in_child: bool,
) -> Result<(Bridge, String), String> {
    config::checked_environment(env::vars())?;
    let Some(url) = variable("GREYCAT_URL") else {
        return Err("GREYCAT_URL missing".into());
    };
    let shown = greycat_url_shown(&url)?;
    let mut config = config::Config::read(variable)
        .map_err(|message| format!("unreadable setting: {message}"))?;
    // An admitted load balancer never falls within a private network of the application (Network Group, WireGuard peer),
    // read on the machine at bridge start-up. A compute process is born from a bridge that has already passed this check.
    if !in_child && !config.proxy_sources.is_empty() {
        config = config
            .outside_private_networks(config::private_networks(&config::machine_interfaces()?)?)?;
    }
    // the ceiling on written IRIs, in the bridge as in each compute process, which repeats this read
    source::iri_max_is(config.iri_max);
    PRIVATE_LOAD_TARGETS.store(config.private_load_targets, Ordering::Relaxed);
    if !in_child {
        // these test settings show in the log, so that they do not stay set in production without anyone knowing
        if config.local_test {
            ops::warn(
                "BRIDGE_TEST_LOCAL_TRUSTED_PROXIES: an address of the machine itself or of a private network of the application may be admitted as a load balancer, and more than one proxy. Test setting: do not set it in production.",
            );
        }
        if config.private_load_targets {
            ops::warn(
                "BRIDGE_TEST_PRIVATE_LOAD_TARGETS: LOAD may read private addresses and the machine itself. Test setting: do not set it in production.",
            );
        }
        if config.federation_http {
            ops::warn(
                "BRIDGE_TEST_FEDERATION_HTTP: an instance outside the private network may use http, and the identity a client gives for it would be sent unencrypted over http. Test setting: do not set it in production.",
            );
        }
        if config.proxy_setting_ignored {
            ops::warn(&format!(
                "BRIDGE_TRUSTED_PROXY_ADDRESSES ignored: the bridge trusts the platform's list of load balancers, {}. Remove BRIDGE_TRUSTED_PROXY_ADDRESSES from the bridge's environment.",
                config::PLATFORM_PROXIES
            ));
        }
    }
    // test setting: the first launches of compute processes are refused as if by a saturated system
    let refusals = config::launch_refusals(variable)?;
    if refusals > 0 && !in_child {
        ops::warn(&format!(
            "BRIDGE_TEST_LAUNCH_REFUSALS: the first {refusals} launches of compute processes will be refused (503). Test setting: do not set it in production."
        ));
        isolate::refuse_launches_for_tests(refusals);
    }
    let reader = greycat::Account::new(
        &config.greycat_user,
        &variable("GREYCAT_PASSWORD").unwrap_or_default(),
    );
    let writer = variable("GREYCAT_WRITE_USER").map(|user| {
        greycat::Account::new(
            &user,
            &variable("GREYCAT_WRITE_PASSWORD").unwrap_or_default(),
        )
    });
    let source = Arc::new(
        greycat::GreyCat::new(&url, reader, writer, config.greycat_time)
            .answers_up_to(config.answer_max.saturating_mul(2).saturating_add(1 << 20)),
    );
    let basic = |user: String, password: String| {
        format!(
            "Basic {}",
            base64::engine::general_purpose::STANDARD.encode(format!("{user}:{password}"))
        )
    };
    // SPARQL_ACCOUNTS: further accounts, "name:right:password", one per line or separated by semicolons
    let (more_readers, more_writers) =
        protocol::accounts(&variable("SPARQL_ACCOUNTS").unwrap_or_default())
            .map_err(|message| format!("SPARQL_ACCOUNTS unreadable: {message}"))?;
    // A half-configured account protects nothing, silently: the bridge does not start.
    if variable("SPARQL_ACCOUNTS").is_some() && more_readers.is_empty() && more_writers.is_empty() {
        return Err("SPARQL_ACCOUNTS is set but describes no account: remove it, or write name:right:password".into());
    }
    for (user, password) in [
        ("SPARQL_USER", "SPARQL_PASSWORD"),
        ("SPARQL_WRITE_USER", "SPARQL_WRITE_PASSWORD"),
        ("GREYCAT_WRITE_USER", "GREYCAT_WRITE_PASSWORD"),
    ] {
        match (variable(user).is_some(), variable(password).is_some()) {
            (true, false) => {
                return Err(format!(
                    "{user} is set without {password}: this account would not be required"
                ));
            }
            (false, true) => {
                return Err(format!(
                    "{password} is set without {user}: this account has no name"
                ));
            }
            _ => {}
        }
    }
    // The bridge is on the internet, where a two-character password is found in 394 attempts. A bridge account
    // password shorter than 32 characters, or with fewer than 8 distinct characters, stops start-up
    // (`config::account_password`). Those of SPARQL_ACCOUNTS: `protocol::accounts`.
    // The passwords of the bridge's GreyCat accounts (GREYCAT_PASSWORD, GREYCAT_WRITE_PASSWORD) are held to the same
    // rule by `run.sh`, which sets them in GreyCat.
    for setting in ["SPARQL_PASSWORD", "SPARQL_WRITE_PASSWORD"] {
        if let Some(password) = variable(setting) {
            config::account_password(setting, &password)?;
        }
    }
    let settings = Settings {
        more_readers,
        more_writers,
        authorization: variable("SPARQL_PASSWORD")
            .map(|password| basic(variable("SPARQL_USER").unwrap_or_default(), password)),
        default_graph_is_union: config.union_default_graph,
        writable: source.writes(),
        write_authorization: variable("SPARQL_WRITE_PASSWORD")
            .map(|password| basic(variable("SPARQL_WRITE_USER").unwrap_or_default(), password)),
        base_iri: config.public_url.clone(),
        engine_in_source: config.engine_greycat,
        text_max: config.text_max,
        complexity_max: config.complexity_max,
        depth_max: config.tree_max,
        injected_max: config.injected_max,
        rewritten_max: config.rewritten_max,
    };
    // both architectures on the same bridge: /sparql for Oxigraph's engine, /greycat/sparql for GreyCat's
    let engine_settings = Settings {
        engine_in_source: true,
        ..settings.clone()
    };
    // the word search function asks GreyCat, where the word splitting lives
    let words: protocol::WordsCheck = {
        let source = Arc::clone(&source);
        Arc::new(move |value: &str, question: &str| {
            // each call counts against the request's ceiling, and stops at its maximum duration
            // (ceiling reached: the request is refused entirely after the computation, with its own message)
            if !source::extra_call() {
                return Err(format!(
                    "{}: call ceiling or maximum duration reached during the word search",
                    source::TOO_MUCH
                ));
            }
            source::Source::words_hold(source.as_ref(), value, question).map_err(|e| e.0)
        })
    };
    // BRIDGE_INSTANCE_NAME: the name of this database, given to every token. Mandatory with tokens: read after the check of the
    // per-request process, so that each missing setting is reported in the order the operator fixes it.
    let instance = config::instance(variable)?;
    // BRIDGE_BISCUIT_PUBLIC_KEY: the bridge also accepts Biscuit tokens, signed by the issuer that holds the private key
    let tokens: Option<tokens::Tokens> = match variable("BRIDGE_BISCUIT_PUBLIC_KEY") {
        None => None,
        Some(key) => {
            // (a malformed identifier in BRIDGE_BISCUIT_REVOKED_IDS is reported under its name: see `tokens::revocations`)
            let tokens = tokens::Tokens::new(
                &key,
                &variable("BRIDGE_BISCUIT_REVOKED_IDS").unwrap_or_default(),
            )
            .map_err(|message| {
                if message.starts_with("BRIDGE_BISCUIT_REVOKED_IDS") {
                    message
                } else {
                    format!("BRIDGE_BISCUIT_PUBLIC_KEY unreadable: {message}")
                }
            })?;
            // `config::instance` guarantees a name when the key is set
            Some(match instance.as_deref() {
                Some(name) => tokens
                    .on_instance(name)
                    .map_err(|message| format!("BRIDGE_INSTANCE_NAME: {message}"))?,
                None => return Err("BRIDGE_INSTANCE_NAME missing".into()),
            })
        }
    };
    // a token bridge without a password account only starts if it is public and read-only
    config::open_with_tokens(
        tokens.is_some(),
        protocol::admitted(None, &settings),
        settings.writable,
        config.public_read,
    )?;
    // BRIDGE_FEDERATION=1: the bridge may query the instances of BRIDGE_FEDERATION_INSTANCES, and only those. Without a
    // list, it does not start: a federation open to any address does not exist.
    // BRIDGE_FEDERATION_PRIVATE_SUFFIXES: the names of the installation's private network, exempt from https. Without it, only
    // private IPv4 addresses are: an http instance named by a host name stops start-up.
    let private =
        federation::private_suffixes(variable("BRIDGE_FEDERATION_PRIVATE_SUFFIXES").as_deref())?;
    // A federation setting set while federation is off stops start-up, whatever the value of
    // BRIDGE_FEDERATION (absent or 0): `BRIDGE_FEDERATION=0` with a list of instances would otherwise start silently,
    // with federation off.
    if variable("BRIDGE_FEDERATION").as_deref() != Some("1")
        && let Some(name) = federation::SETTINGS
            .iter()
            .find(|name| variable(name).is_some())
    {
        return Err(format!(
            "{name} is set without BRIDGE_FEDERATION=1: it is only used by federated queries, which would stay off"
        ));
    }
    let federation = match (variable("BRIDGE_FEDERATION").as_deref(), variable("BRIDGE_FEDERATION_INSTANCES")) {
        (Some("1"), Some(list)) => Some(Arc::new(federation::Instances::read(&list, settings.base_iri.as_deref(), config.document_max, config.federation_http, &private, config.federation_per_minute)?)),
        (Some("1"), None) => return Err("BRIDGE_FEDERATION=1 is set without BRIDGE_FEDERATION_INSTANCES: the bridge only queries named instances. Write the list of the addresses of their endpoints, separated by commas.".into()),
        // (a list without BRIDGE_FEDERATION=1 is refused above)
        _ => None,
    };
    Ok((
        Bridge {
            in_child,
            throttle: ops::Throttle::new(config.rate_per_minute, config.client_running_max),
            guesses: ops::Throttle::new(config.failures_per_minute, 0),
            guesses_48: ops::Throttle::new(config.failures_per_48_per_minute, 0),
            known_64: Mutex::new(std::collections::HashMap::new()),
            // a compute process only receives requests the bridge has admitted: it does not repeat the check
            accounts_checked: AtomicBool::new(in_child),
            accounts_unread: Mutex::new(String::from("not read yet")),
            remote_calls: ops::Window::new(config.federation_per_minute),
            remote_calls_48: ops::Window::new(config.federation_per_48_per_minute),
            volume: Arc::new(ops::Volume::new(config.write_volume_per_minute)),
            storage: ops::Storage::default(),
            metrics: ops::Metrics::new(Instant::now()),
            bytes: ops::Budget::new(config.held_max),
            watchdog: ops::Watchdog::start(Duration::from_millis(100)),
            requests: AtomicU64::new(0),
            trace: config.trace_calls,
            health: Mutex::new(None),
            health_running: AtomicBool::new(false),
            config,
            source,
            settings,
            engine_settings,
            tokens,
            federation,
            words,
        },
        shown,
    ))
}

/// Checks `GREYCAT_URL` and returns the part the log may show: its scheme, host and port. The GreyCat accounts have
/// their own settings (`GREYCAT_USER`, `GREYCAT_PASSWORD`): a user name or a password in the address would be written
/// to the log at start-up. They are refused, and so are a query and a fragment, which GreyCat's calls do not take.
fn greycat_url_shown(url: &str) -> Result<String, String> {
    let iri = oxiri::Iri::parse(url).map_err(|_| "GREYCAT_URL: unreadable address".to_owned())?;
    let scheme = iri.scheme().to_ascii_lowercase();
    if scheme != "http" && scheme != "https" {
        return Err("GREYCAT_URL: neither http nor https".into());
    }
    let authority = iri
        .authority()
        .filter(|authority| !authority.is_empty())
        .ok_or("GREYCAT_URL: address without a host")?;
    if authority.contains('@') {
        return Err("GREYCAT_URL: the address must not carry a user name or a password. The GreyCat accounts are set by GREYCAT_USER and GREYCAT_PASSWORD, GREYCAT_WRITE_USER and GREYCAT_WRITE_PASSWORD.".into());
    }
    if iri.query().is_some() || iri.fragment().is_some() {
        return Err("GREYCAT_URL: the address must carry neither a query nor a fragment".into());
    }
    Ok(format!("{scheme}://{authority}"))
}

fn main() {
    // before everything else, compute processes included: large freed blocks are given back to the system (see `mem`)
    if let Err(message) = mem::give_back_big_blocks() {
        eprintln!("{message}");
        std::process::exit(2);
    }
    let variable = |name: &str| env::var(name).ok().filter(|v| !v.is_empty());
    // "oxigraph-bridge token …": the Biscuit token command, without launching the bridge
    let arguments: Vec<String> = env::args().skip(1).collect();
    if arguments.first().map(String::as_str) == Some("token") {
        let now = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map_or(0, |d| d.as_secs());
        match cli::run(&arguments[1..], variable, now) {
            Ok(printed) => print!("{printed}"),
            Err(message) => {
                eprintln!("{message}");
                std::process::exit(2);
            }
        }
        return;
    }
    // "oxigraph-bridge compute": a compute process, launched by the bridge for one request
    if arguments.first().map(String::as_str) == Some("compute") {
        ops::SAY_ON_STDERR.store(true, Ordering::Relaxed);
        match build(variable, true) {
            Ok((bridge, _)) => isolate::child(bridge),
            Err(message) => {
                eprintln!("{message}");
                std::process::exit(2);
            }
        }
    }
    let (bridge, url) = match build(variable, false) {
        Ok(built) => built,
        Err(message) => {
            eprintln!("{message}");
            std::process::exit(2);
        }
    };
    // A single bridge: the write lock of the embedded Oxigraph architecture lives in this process. On Clever Cloud, the first
    // instance of a deployment has number 0: any other instance refuses to start.
    if variable("INSTANCE_NUMBER").is_some_and(|number| number.trim() != "0") {
        eprintln!(
            "this bridge is not the first instance of its application (INSTANCE_NUMBER is not 0): it refuses to start. The write lock of the embedded Oxigraph architecture only holds within a single bridge: set the application to a single instance, without horizontal scaling."
        );
        std::process::exit(2);
    }
    let (settings, config, tokens) = (&bridge.settings, &bridge.config, &bridge.tokens);
    // the listening port: 8080 by default, a malformed number stops start-up (see `config::port`)
    let port = match config::port(variable) {
        Ok(port) => port,
        Err(message) => {
            eprintln!("{message}");
            std::process::exit(2);
        }
    };
    // the listening address: the machine alone by default (BRIDGE_LISTEN_ADDRESS, see `config::listen_address`)
    let address = match config::listen_address(variable) {
        Ok(std::net::IpAddr::V6(ip)) => format!("[{ip}]:{port}"),
        Ok(ip) => format!("{ip}:{port}"),
        Err(message) => {
            eprintln!("{message}");
            std::process::exit(2);
        }
    };
    // The bridge's GreyCat accounts hold only their role. After the settings, so that a wrong setting is reported
    // first. Before listening, so that a refused bridge never answers.
    // If GreyCat does not answer yet, the bridge listens, returns 503 with the reason, and repeats the check
    // every second (`check_accounts_until_read`, launched below). It stops if the check fails.
    let unread = match greycat_accounts_checked(&bridge.source, bridge.config.health_time) {
        Ok(None) => {
            bridge.accounts_checked.store(true, Ordering::Release);
            None
        }
        Ok(Some(why)) => Some(why),
        Err(message) => {
            eprintln!("{message}");
            std::process::exit(2);
        }
    };
    let listener = match std::net::TcpListener::bind(&address) {
        Ok(listener) => listener,
        Err(e) => {
            eprintln!("cannot listen on {address}: {e}");
            std::process::exit(1);
        }
    };
    // the obtained address, not the requested one: with PORT=0, the system picks the port, and only this line says which.
    // The tests launch the bridge this way and read its port here: a port picked then released could be taken in the meantime.
    let address = listener
        .local_addr()
        .map_or(address, |obtained| obtained.to_string());
    println!(
        "SPARQL bridge listening on {address}, GreyCat at {url}, access {}, {}",
        if protocol::admitted(None, settings) {
            "open"
        } else {
            "protected"
        },
        if settings.writable {
            "read and write"
        } else {
            "read-only"
        }
    );
    println!("settings: {}", config.summary());
    if let Some(instances) = &bridge.federation {
        println!(
            "federated queries: {} instance(s) allowed, each with the identity the client gives it (SPARQL-Service-Authorization)",
            instances.count()
        );
    }
    if tokens.is_some() {
        // (with tokens, the instance name is always set: see `config::instance`)
        println!(
            "Biscuit tokens: accepted, on instance \"{}\" (instance fact, for tokens limited to one database)",
            variable("BRIDGE_INSTANCE_NAME").unwrap_or_default()
        );
    } else {
        println!("Biscuit tokens: off (BRIDGE_BISCUIT_PUBLIC_KEY absent)");
    }
    if tokens.is_some() && protocol::admitted(None, settings) {
        // (the only allowed case: BRIDGE_PUBLIC_READ=1, without a GreyCat write account, see `config::open_with_tokens`)
        ops::warn(
            "WARNING: public read-only bridge (BRIDGE_PUBLIC_READ=1): a request without a token or account reads everything, and nothing is written, tokens included.",
        );
    }
    let bridge = Arc::new(bridge);
    // The bridge notifies its compute processes with SIGUSR1 (client gone). Received by the bridge itself, this signal
    // would stop it dead, requests lost: it ignores it. A compute process sets its own handler.
    // SAFETY: `signal` with SIG_IGN only ignores this signal for this process.
    unsafe {
        libc::signal(libc::SIGUSR1, libc::SIG_IGN);
    }
    // from here on, writing to the log no longer blocks anyone
    if let Err(message) = ops::log_in_background(10_000) {
        eprintln!("{message}");
        std::process::exit(1);
    }
    if let Some(why) = unread {
        ops::warn(&format!(
            "permissions of the bridge's GreyCat accounts not read yet, the bridge returns 503 until GreyCat's first response: {why}"
        ));
        *bridge
            .accounts_unread
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner) = why;
        bridge.check_accounts_until_read();
    }
    bridge.survey_storage_in_background();
    // the connections, the queue and the workers: see listen.rs. The exit code says whether everything finished.
    std::process::exit(listen::serve(bridge, listener));
}

#[cfg(test)]
mod tests {
    use super::{Bridge, Call, greycat_url_shown, guess_scope, guess_scope_48, public_only};

    /// GreyCat's quota refusal is read only as GreyCat writes it: an error status, the marker followed at once by the
    /// number and ` bytes`, and whether other operations follow. A negative, huge, unreadable or missing number, a
    /// success status, or the marker anywhere but at the start of what GreyCat says (a parse error that quotes the
    /// client's text) gives nothing.
    #[test]
    fn the_bytes_an_update_needs_are_read_only_from_greycats_refusal() {
        use super::{Needs, greycat_needs};
        let said = |text: &str| {
            format!(
                "the update failed: sparql_api::update_counted : HTTP 400 {{\"message\":\"execution: write quota exceeded: {text}, more than the 10 the bridge reserved for it. Nothing was written.\"}}"
            )
        };
        assert_eq!(
            greycat_needs(400, said("this update needs 6000000 bytes").as_bytes()),
            Some(Needs {
                bytes: 6_000_000,
                follows: false
            })
        );
        assert_eq!(
            greycat_needs(
                400,
                said("this update needs 12 bytes (other operations follow)").as_bytes()
            ),
            Some(Needs {
                bytes: 12,
                follows: true
            })
        );
        for wrong in [
            "this update needs -5 bytes",
            "this update needs 99999999999999999999999 bytes",
            "this update needs many bytes",
            "this update needs  bytes",
            "this update needs 12bytes",
            "this write of changes goes beyond the 10 bytes",
        ] {
            assert_eq!(greycat_needs(400, said(wrong).as_bytes()), None, "{wrong}");
        }
        // not an error of GreyCat: a success, or the marker away from the start of the refusal
        assert_eq!(
            greycat_needs(200, said("this update needs 12 bytes").as_bytes()),
            None
        );
        assert_eq!(
            greycat_needs(
                400,
                b"write quota exceeded, then later: this update needs 12 bytes"
            ),
            None
        );
        assert_eq!(
            greycat_needs(
                400,
                b"the update failed: sparql_api::update_counted : HTTP 400 {\"message\":\"execution: parse error near 'write quota exceeded: this update needs 12 bytes'\"}"
            ),
            None
        );
    }

    /// While GreyCat is down, a failed read of the list of revoked tokens is logged once per `REVOKED_READ_QUIET`,
    /// with the count of repeats it did not log, not once a second.
    #[test]
    fn a_failed_read_of_the_revoked_token_list_is_logged_once_per_interval() {
        let start = std::time::Instant::now();
        let mut failures = super::ops::Quiet::new(super::REVOKED_READ_QUIET);
        let down = "GreyCat unreachable";
        let first = super::revoked_read_failed(&mut failures, &down, start).unwrap();
        assert!(
            first.starts_with("revoked token list: read failed;"),
            "{first}"
        );
        assert!(first.ends_with(": GreyCat unreachable"), "{first}");
        // once a second for almost a minute: no line
        for second in 1..60 {
            let now = start + std::time::Duration::from_secs(second);
            assert_eq!(super::revoked_read_failed(&mut failures, &down, now), None);
        }
        let again =
            super::revoked_read_failed(&mut failures, &down, start + super::REVOKED_READ_QUIET)
                .unwrap();
        assert_eq!(
            again,
            format!("{first} (repeats not logged since the last line: 59)")
        );
    }

    /// `GREYCAT_URL` is checked and hidden: a user name and a password put in it would reach the start-up line of the
    /// log. They are refused, as are a query, a fragment and another scheme, and the
    /// log shows only the scheme, the host and the port.
    #[test]
    fn greycat_url_carries_no_secret_and_the_log_shows_only_its_host() {
        assert_eq!(
            greycat_url_shown("http://10.2.0.5:8080").unwrap(),
            "http://10.2.0.5:8080"
        );
        assert_eq!(
            greycat_url_shown("HTTPS://greycat.internal/base/").unwrap(),
            "https://greycat.internal"
        );
        assert_eq!(
            greycat_url_shown("http://[fd00::5]:8080").unwrap(),
            "http://[fd00::5]:8080"
        );
        for (url, why) in [
            (
                "http://alice:open-sesame@10.2.0.5:8080",
                "user name or a password",
            ),
            ("http://alice@10.2.0.5:8080", "user name or a password"),
            (
                "http://10.2.0.5:8080/?token=abc",
                "neither a query nor a fragment",
            ),
            (
                "http://10.2.0.5:8080/#part",
                "neither a query nor a fragment",
            ),
            ("ftp://10.2.0.5", "neither http nor https"),
            ("http:///path", "without a host"),
            ("greycat:8080", "neither http nor https"),
            ("not an address", "unreadable"),
        ] {
            let refused = greycat_url_shown(url).unwrap_err();
            assert!(
                refused.starts_with("GREYCAT_URL: ") && refused.contains(why),
                "{url}: {refused}"
            );
            assert!(!refused.contains("open-sesame") && !refused.contains("abc"));
        }
    }

    /// Fail fast: the request passed to a compute process is read back field by field. A missing field does not
    /// default to empty, false or zero: a time of zero would see no expired token, a relayed request would pass for
    /// local.
    #[test]
    fn a_request_carried_to_a_worker_without_one_of_its_fields_is_unreadable() {
        let head = serde_json::json!({
            "method": "GET", "url": "/sparql?query=ASK%7B%7D", "in_greycat": false, "content_type": null, "accept": "text/csv",
            "authorization": null, "accept_encoding": null, "forwarded": null, "local": true, "address": "127.0.0.1",
            "id": "r1n0", "now_ms": 1_700_000_000_000u64, "elapsed_ms": 3, "own_rate": null, "relayed": false, "service_authorization": [], "remote_allowed": 0,
            "write_left": 0,
        });
        let started = std::time::Instant::now();
        let call = Call::carried(&head, started).unwrap();
        assert_eq!(
            (
                call.method.as_str(),
                call.accept.as_deref(),
                call.now.as_secs(),
                call.relayed
            ),
            ("GET", Some("text/csv"), 1_700_000_000, false)
        );
        // what `carry` writes itself reads back the same request
        assert_eq!(Call::carried(&call.carry(), started).unwrap().id, "r1n0");
        for name in [
            "method",
            "url",
            "in_greycat",
            "local",
            "address",
            "id",
            "now_ms",
            "relayed",
            "service_authorization",
            "remote_allowed",
            "write_left",
        ] {
            let mut cut = head.clone();
            cut.as_object_mut().unwrap().remove(name);
            assert!(
                Call::carried(&cut, started)
                    .err()
                    .is_some_and(|why| why.starts_with(name)),
                "{name}"
            );
        }
        let mut wrong = head.clone();
        wrong["accept"] = serde_json::json!(5);
        assert!(Call::carried(&wrong, started).is_err());
    }

    /// Refusals are counted per /64 in IPv6, per address in IPv4: counted per exact address, an IPv6 client
    /// would try 300 passwords by rotating the addresses of its /64.
    #[test]
    fn the_failures_of_an_ipv6_client_are_counted_by_its_64() {
        for (one, other) in [
            ("2001:db8:aa:bb:0:0:0:1", "2001:db8:aa:bb:ffff:1:2:3"),
            ("2001:db8:aa:bb::1", "[2001:db8:aa:bb::99]:443"),
            ("::ffff:198.51.100.7", "198.51.100.7"),
        ] {
            assert_eq!(guess_scope(one), guess_scope(other), "{one} {other}");
            assert_eq!(Bridge::guess_key(one, true), Bridge::guess_key(other, true));
            assert_eq!(
                Bridge::guess_key(one, false),
                Bridge::guess_key(other, false)
            );
        }
        assert_eq!(guess_scope("2001:db8:aa:bb:1:2:3:4"), "2001:db8:aa:bb::/64");
        // another /64, another IPv4 address: another count
        assert_ne!(
            guess_scope("2001:db8:aa:bc::1"),
            guess_scope("2001:db8:aa:bb::1")
        );
        assert_ne!(guess_scope("198.51.100.7"), guess_scope("198.51.100.8"));
        assert_eq!(guess_scope("198.51.100.7:5000"), "198.51.100.7");
        // what is not an address is counted as is. Passwords and tokens keep separate counts
        assert_eq!(guess_scope("unknown"), "unknown");
        assert_ne!(
            Bridge::guess_key("198.51.100.7", true),
            Bridge::guess_key("198.51.100.7", false)
        );
    }

    /// Refusals are also counted per /48 in IPv6, so that a client that holds
    /// 65,536 /64s is not limited in each one separately. No per-/48 count for an IPv4 address.
    #[test]
    fn the_failures_of_an_ipv6_client_are_also_counted_by_its_48() {
        assert_eq!(
            guess_scope_48("2001:db8:aa:bb:1:2:3:4").as_deref(),
            Some("2001:db8:aa::/48")
        );
        assert_eq!(
            guess_scope_48("[2001:db8:aa:ffff::9]:443"),
            guess_scope_48("2001:db8:aa:1::1")
        );
        assert_ne!(
            guess_scope_48("2001:db8:ab::1"),
            guess_scope_48("2001:db8:aa::1")
        );
        assert_eq!(guess_scope_48("::1").as_deref(), Some("0:0:0::/48"));
        for none in [
            "198.51.100.7",
            "::ffff:198.51.100.7",
            "198.51.100.7:5000",
            "unknown",
        ] {
            assert_eq!(guess_scope_48(none), None, "{none}");
        }
        assert_ne!(
            Bridge::guess_key_48("2001:db8:aa::1", true),
            Bridge::guess_key_48("2001:db8:aa::1", false)
        );
    }

    /// The address check is indeed the one the `LOAD` client runs (ureq 3). A local instance that would answer with a
    /// document is never called.
    #[test]
    fn load_does_not_go_out_to_a_private_address() {
        use std::io::Write;
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let address = format!("http://{}/data.nt", listener.local_addr().unwrap());
        std::thread::spawn(move || {
            if let Ok((mut stream, _)) = listener.accept() {
                let _ = stream.write_all(b"HTTP/1.1 200 OK\r\nContent-Type: application/n-triples\r\nContent-Length: 22\r\n\r\n<urn:s> <urn:p> 1 .\n\n\n");
            }
        });
        let refused = super::fetch(&address, 1 << 20).map(|_| ()).unwrap_err();
        assert!(refused.contains("unreachable or refused"), "{refused}");
    }

    /// A name server that does not answer does not hold a `LOAD`: the resolution is abandoned after its wait, as a
    /// resolution timeout. A resolution that answers in time gives its addresses or its error.
    #[test]
    fn a_load_name_resolution_that_does_not_answer_is_abandoned() {
        use std::time::{Duration, Instant};
        let (_hold, never) = std::sync::mpsc::channel::<()>();
        let started = Instant::now();
        let abandoned = super::resolved_within(
            "silent.example:80".into(),
            Duration::from_millis(50),
            move |_| {
                let _ = never.recv();
                Ok(Vec::new())
            },
        )
        .unwrap_err();
        assert!(
            matches!(abandoned, ureq::Error::Timeout(ureq::Timeout::Resolve)),
            "{abandoned}"
        );
        assert!(started.elapsed() < Duration::from_secs(5));
        let found =
            super::resolved_within("public.example:80".into(), Duration::from_secs(5), |_| {
                Ok(vec!["192.0.2.1:80".parse().unwrap()])
            })
            .unwrap();
        assert_eq!(found, vec!["192.0.2.1:80".parse().unwrap()]);
        let refused =
            super::resolved_within("10.0.0.1:80".into(), Duration::from_secs(5), |name| {
                super::public_only(&name)
            })
            .unwrap_err();
        assert!(matches!(refused, ureq::Error::Io(_)), "{refused}");
    }

    /// A `LOAD` address with a user name or a password is refused before any request, and the log never shows the
    /// account, the query or the fragment of an address (a signature may sit there).
    #[test]
    fn a_load_address_with_an_account_is_refused_and_the_log_shows_no_secret() {
        for address in [
            "http://user:password@192.0.2.1/doc.nt",
            "https://user@public.example/doc.nt?sig=abc",
        ] {
            let refused = super::fetch(address, 1 << 20).map(|_| ()).unwrap_err();
            assert!(
                refused.contains("must not carry a user name or a password"),
                "{address}: {refused}"
            );
        }
        assert_eq!(
            super::logged_address("https://public.example:8443/data/doc.nt?sig=abc#part"),
            "https://public.example:8443/data/doc.nt"
        );
        assert_eq!(
            super::logged_address("http://user:password@public.example/doc.nt"),
            "http://public.example/doc.nt"
        );
        assert_eq!(super::logged_address("http://"), "(an unreadable address)");
    }

    /// `LOAD` and `SERVICE` only make the bridge read public addresses, never its private network.
    #[test]
    fn the_bridge_only_goes_out_to_public_addresses() {
        for private in [
            "127.0.0.1:8080",
            "10.2.3.4:80",
            "192.168.1.1:80",
            "172.16.0.1:80",
            "169.254.169.254:80",
            "100.64.0.1:80",
            "0.0.0.0:80",
            "[::1]:80",
            "[fd00::1]:80",
            "[fe80::1]:80",
            "[::ffff:10.0.0.1]:80",
        ] {
            let refused = public_only(private).unwrap_err();
            assert_eq!(
                refused.kind(),
                std::io::ErrorKind::PermissionDenied,
                "{private}"
            );
        }
        // ranges that lead to a private address, or that are not public
        for private in [
            "[64:ff9b::a00:1]:80",
            "[::a00:1]:80",
            "[2002:a00:1::1]:80",
            "[fec0::1]:80",
            "[ff02::1]:80",
            "0.1.2.3:80",
            "198.18.0.1:80",
            "224.0.0.1:80",
            "240.0.0.1:80",
            "192.0.0.1:80",
            // Teredo, discard only, benchmarking, the second documentation range
            "[2001:0:4136:e378:8000:63bf:f5ff:fffe]:80",
            "[100::1]:80",
            "[2001:2::1]:80",
            "[3fff:fff::1]:80",
        ] {
            assert!(public_only(private).is_err(), "{private}");
        }
        for public in [
            "1.2.3.4:80",
            "[2000::1]:443",
            "[100:0:0:1::1]:80",
            "[3fff:1000::1]:80",
            "100.128.0.1:80",
            "172.32.0.1:80",
        ] {
            assert_eq!(public_only(public).unwrap().len(), 1, "{public}");
        }
    }
}
