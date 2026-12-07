//! Integration tests of the HTTP layer: the real bridge program is started, and attacked at the connection level.
//!
//! Each test replays a connection-level attack that would silence or bring down a naive HTTP server. GreyCat is not started: `ASK {}` is answered without it. A mute GreyCat
//! (it accepts connections and never answers) holds a worker thread for a known time.

mod client;
mod common;

use std::io::{Read, Write};
use std::net::TcpStream;
use std::process::{Child, Command, Stdio};
use std::time::{Duration, Instant};

struct Bridge {
    child: Child,
    address: String,
    url: String,
}

impl Drop for Bridge {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

/// Starts the bridge on a port the system gives it (`PORT=0`), read from its "listening on" line: never a port drawn
/// then released, which another process could take in between (see `common::listening_address`).
fn start(settings: &[(&str, &str)]) -> Bridge {
    let mut command = Command::new(env!("CARGO_BIN_EXE_oxigraph-bridge"));
    command
        .env_clear()
        .env("GREYCAT_URL", common::accounts_only())
        .env("PORT", "0");
    for (name, value) in settings {
        command.env(name, value);
    }
    let child = command
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .unwrap();
    let mut bridge = Bridge {
        child,
        address: String::new(),
        url: String::new(),
    };
    let address =
        common::listening_address(&mut bridge.child).expect("the bridge stopped before listening");
    (bridge.url, bridge.address) = (format!("http://{address}"), address);
    for _ in 0..100 {
        if client::get(&format!("{}/", bridge.url)).call().is_ok() {
            return bridge;
        }
        if bridge.child.try_wait().ok().flatten().is_some() {
            break;
        }
        std::thread::sleep(Duration::from_millis(50));
    }
    panic!("the bridge does not answer");
}

/// A GreyCat that answers only the bridge's account check, mute for everything else.
fn mute_greycat() -> ((), String) {
    ((), common::mute_but_accounts())
}

fn status_of(result: Result<client::Response, client::Error>) -> u16 {
    match result {
        Ok(response) | Err(client::Error::Status(_, response)) => response.status(),
        Err(e) => panic!("no response: {e}"),
    }
}

/// The platform's health check and a real query both answer, without waiting for what clutters the bridge. The
/// bound is wide: on a loaded machine, launching a compute process takes time. A blocked bridge does not answer at
/// all before what blocks it ends.
fn served(bridge: &Bridge, authorization: Option<&str>) {
    let started = Instant::now();
    assert_eq!(
        status_of(
            client::get(&format!("{}/", bridge.url))
                .timeout(Duration::from_secs(10))
                .call()
        ),
        200
    );
    let mut ask = client::post(&format!("{}/sparql", bridge.url))
        .timeout(Duration::from_secs(10))
        .set("Content-Type", "application/sparql-query");
    if let Some(value) = authorization {
        ask = ask.set("Authorization", value);
    }
    assert_eq!(status_of(ask.send_string("ASK {}")), 200);
    assert!(
        started.elapsed() < Duration::from_secs(8),
        "{:?}",
        started.elapsed()
    );
}

fn open(bridge: &Bridge, sent: &str) -> TcpStream {
    let mut stream = TcpStream::connect(&bridge.address).unwrap();
    stream.set_read_timeout(Some(client::patience())).unwrap();
    stream.write_all(sent.as_bytes()).unwrap();
    stream
}

/// The first line of the response, or "closed" if the connection is closed without a response, "cut" if it is cut
/// short (under Linux, a connection the bridge closes without having read it), or "nothing" if nothing arrives in
/// time.
fn first_line(stream: &mut TcpStream) -> String {
    let mut read = [0u8; 256];
    match stream.read(&mut read) {
        Ok(0) => "closed".into(),
        Ok(length) => String::from_utf8_lossy(&read[..length])
            .lines()
            .next()
            .unwrap_or("")
            .to_owned(),
        Err(e)
            if matches!(
                e.kind(),
                std::io::ErrorKind::WouldBlock | std::io::ErrorKind::TimedOut
            ) =>
        {
            "nothing".into()
        }
        Err(_) => "cut".into(),
    }
}

/// Nothing has arrived on this connection yet, and it is open: the request is held by the bridge.
fn held_open(stream: &mut TcpStream) -> bool {
    stream.set_nonblocking(true).unwrap();
    let held = first_line(stream) == "nothing";
    stream.set_nonblocking(false).unwrap();
    held
}

/// Waits until `count` of these connections have received a response, `most` at most, and returns the first line of
/// each: none for those the bridge still holds.
///
/// The bridge does not take the places in the order the requests leave: each is admitted by a separate thread
/// (`spawn_blocking`), and takes its big-body place when its admission returns. Among requests sent together, which
/// ones pass is not fixed; how many is. A test that expected a fixed order would fail whenever a client's second
/// request is refused in place of its third, which is then held until the body timeout (408).
fn answered(streams: &mut [TcpStream], count: usize, most: Duration) -> Vec<Option<String>> {
    let started = Instant::now();
    let mut lines: Vec<Option<String>> = vec![None; streams.len()];
    while lines.iter().filter(|line| line.is_some()).count() < count && started.elapsed() < most {
        for (stream, line) in streams
            .iter_mut()
            .zip(lines.iter_mut())
            .filter(|(_, line)| line.is_none())
        {
            stream.set_nonblocking(true).unwrap();
            let read = first_line(stream);
            stream.set_nonblocking(false).unwrap();
            if read != "nothing" {
                *line = Some(read);
            }
        }
        std::thread::sleep(Duration::from_millis(20));
    }
    lines
}

/// `refused` of the connections received `refusal`, the others are held by the bridge, without a response. Returns
/// the places of the held connections.
fn refused_and_held(
    streams: &mut [TcpStream],
    refusal: &str,
    refused: usize,
    context: &str,
) -> Vec<usize> {
    let lines = answered(streams, refused, Duration::from_secs(10));
    assert_eq!(
        lines
            .iter()
            .filter(|line| line.as_deref() == Some(refusal))
            .count(),
        refused,
        "{context}: {lines:?}"
    );
    let held: Vec<usize> = (0..lines.len()).filter(|&at| lines[at].is_none()).collect();
    assert_eq!(held.len(), streams.len() - refused, "{context}: {lines:?}");
    held
}

/// The held connections have still received nothing.
fn still_held(streams: &mut [TcpStream], held: &[usize]) -> bool {
    held.iter().all(|&at| held_open(&mut streams[at]))
}

/// Closes the sending side of these connections, and waits until the bridge closes them: their places are then given
/// back. A fixed pause does not guarantee it on a loaded machine.
fn released(streams: Vec<TcpStream>) {
    for mut stream in streams {
        let _ = stream.shutdown(std::net::Shutdown::Write);
        assert!(
            closed_within(&mut stream, Duration::from_secs(10)).is_some(),
            "the bridge keeps a connection whose client has finished sending"
        );
    }
}

/// The counter of connections the bridge closed without a response, for lack of room (`BRIDGE_CONNECTIONS_MAX`).
fn refused_connections(bridge: &Bridge) -> u64 {
    let counters = client::get(&format!("{}/metrics", bridge.url))
        .call()
        .unwrap()
        .into_string()
        .unwrap();
    counters
        .lines()
        .find_map(|line| line.strip_prefix("bridge_connections_refused_total "))
        .unwrap()
        .parse()
        .unwrap()
}

/// Waits until the bridge closes the connection. Returns the time waited, or nothing if it is still open after `most`.
fn closed_within(stream: &mut TcpStream, most: Duration) -> Option<Duration> {
    let started = Instant::now();
    // (no effect on a connection the bridge has already closed, which macOS then refuses: the read will report it)
    let _ = stream.set_read_timeout(Some(Duration::from_millis(100)));
    let mut read = [0u8; 65536];
    while started.elapsed() < most {
        match stream.read(&mut read) {
            Ok(0) => return Some(started.elapsed()),
            Ok(_) => {}
            Err(e)
                if matches!(
                    e.kind(),
                    std::io::ErrorKind::WouldBlock | std::io::ErrorKind::TimedOut
                ) => {}
            Err(_) => return Some(started.elapsed()),
        }
    }
    None
}

/// Waits until `done` is true, ten seconds at most, and fails by saying what did not happen.
fn until(what: &str, mut done: impl FnMut() -> bool) {
    let started = Instant::now();
    while !done() {
        assert!(
            started.elapsed() < Duration::from_secs(10),
            "never happened within 10 s: {what}"
        );
        std::thread::sleep(Duration::from_millis(20));
    }
}

/// The bridge's metrics (`BRIDGE_METRICS_OPEN=1`), read on a separate connection closed after the response: the
/// shared client would keep its own open, it would hold one of the client's places and delay the shutdown. A
/// successful read of the metrics takes no worker thread, and enters neither the log nor the metrics; it counts
/// itself in `bridge_requests_open` while it is served.
fn counters(bridge: &Bridge) -> String {
    let mut stream = TcpStream::connect(&bridge.address).unwrap();
    stream
        .set_read_timeout(Some(Duration::from_secs(10)))
        .unwrap();
    stream
        .write_all(b"GET /metrics HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
        .unwrap();
    let mut text = String::new();
    stream.read_to_string(&mut text).unwrap();
    assert!(text.starts_with("HTTP/1.1 200"), "{text}");
    text
}

/// A gauge of the metrics.
fn gauge(bridge: &Bridge, name: &str) -> u64 {
    let text = counters(bridge);
    text.lines()
        .find_map(|line| line.strip_prefix(&format!("{name} ")))
        .unwrap_or_else(|| panic!("{name} missing from the metrics"))
        .trim()
        .parse()
        .unwrap()
}

/// The requests received and not answered yet, not counting the metrics read that reads them.
fn received(bridge: &Bridge) -> u64 {
    gauge(bridge, "bridge_requests_open") - 1
}

/// The number of responses with this status, all architectures together.
fn answered_with(bridge: &Bridge, status: u16) -> u64 {
    let wanted = format!("status=\"{status}\"}} ");
    counters(bridge)
        .lines()
        .filter(|line| line.starts_with("bridge_requests_total{"))
        .filter_map(|line| {
            line.split_once(&wanted)
                .map(|(_, count)| count.trim().parse::<u64>().unwrap())
        })
        .sum()
}

fn log_of(mut bridge: Bridge) -> String {
    let _ = Command::new("kill")
        .args(["-TERM", &bridge.child.id().to_string()])
        .status();
    let mut log = String::new();
    bridge
        .child
        .stdout
        .take()
        .unwrap()
        .read_to_string(&mut log)
        .unwrap();
    log
}

/// These tests all speak from the same address, so as a single client. Those that open more than eight requests at
/// once to test something other than the per-client ceiling (`BRIDGE_CLIENT_CONNECTIONS_MAX`, 8 by default)
/// raise it.
const WIDE: (&str, &str) = ("BRIDGE_CLIENT_CONNECTIONS_MAX", "64");

const BASIC: &str = "Basic dGVzdGVyOnRlc3QtcGFzc3dvcmQtYWFhYWFhYWFhYWFhYWFhYWFhYWFhYQ=="; // "tester" and its 36-character test password (32 at least)
const PROTECTED: [(&str, &str); 2] = [
    ("SPARQL_USER", "tester"),
    ("SPARQL_PASSWORD", "test-password-aaaaaaaaaaaaaaaaaaaaaa"),
];

/// A `GET /` that announces a body without sending it blocks neither the dispatch thread nor the bridge.
#[test]
fn a_body_announced_and_never_sent_holds_nothing() {
    let bridge = start(&[
        ("BRIDGE_CONCURRENT_REQUESTS", "2"),
        ("BRIDGE_METRICS_OPEN", "1"),
        WIDE,
    ]);
    let mut held = open(
        &bridge,
        "GET / HTTP/1.1\r\nHost: x\r\nContent-Length: 1000\r\n\r\n",
    );
    assert_eq!(first_line(&mut held), "HTTP/1.1 200 OK");
    served(&bridge, None);
    // the same thing on a request to handle: it holds its connection, not a thread
    let _more: Vec<_> = (0..8).map(|_| open(&bridge, "POST /sparql HTTP/1.1\r\nHost: x\r\nContent-Type: application/sparql-query\r\nContent-Length: 1000\r\n\r\n")).collect();
    until(
        "the eight requests without a body are received by the bridge",
        || received(&bridge) >= 8,
    );
    served(&bridge, None);
}

/// A huge announced length does not kill the process (no allocation of that size).
#[test]
fn a_huge_announced_length_kills_nothing() {
    let bridge = start(&[]);
    for length in [
        "900000000000000000",
        "18446744073709551615",
        "99999999999999999999999999",
    ] {
        let mut on_health = open(
            &bridge,
            &format!("GET / HTTP/1.1\r\nHost: x\r\nContent-Length: {length}\r\n\r\n"),
        );
        let line = first_line(&mut on_health);
        assert!(
            line == "HTTP/1.1 200 OK" || line.starts_with("HTTP/1.1 4"),
            "{length}: {line}"
        );
        let mut on_query = open(
            &bridge,
            &format!(
                "POST /sparql HTTP/1.1\r\nHost: x\r\nContent-Type: application/sparql-query\r\nContent-Length: {length}\r\n\r\n"
            ),
        );
        let line = first_line(&mut on_query);
        assert!(line.starts_with("HTTP/1.1 4"), "{length}: {line}");
    }
    served(&bridge, None);
}

/// A connection that sends requests one after another without reading the responses does not block the dispatch
/// thread. It is cut when sending its responses no longer progresses.
#[test]
fn a_client_that_never_reads_is_cut_and_blocks_no_one() {
    // (`/metrics` keeps the connection open after its response; the `GET /` health check closes it)
    let bridge = start(&[
        ("BRIDGE_SEND_RATE_GRACE_SECONDS", "1"),
        ("BRIDGE_METRICS_OPEN", "1"),
    ]);
    let mut greedy = TcpStream::connect(&bridge.address).unwrap();
    greedy
        .set_write_timeout(Some(Duration::from_millis(500)))
        .unwrap();
    let block = "GET /metrics HTTP/1.1\r\nHost: x\r\n\r\n".repeat(1000);
    let mut sent = 0;
    for _ in 0..60 {
        if greedy.write_all(block.as_bytes()).is_err() {
            break;
        }
        sent += 1000;
    }
    assert!(sent >= 1000);
    served(&bridge, None);
    // the bridge cuts the connection: the write ends up failing, or the read sees the end
    let started = Instant::now();
    let mut cut = false;
    while started.elapsed() < Duration::from_secs(6) && !cut {
        cut = greedy.write_all(block.as_bytes()).is_err_and(|e| {
            !matches!(
                e.kind(),
                std::io::ErrorKind::WouldBlock | std::io::ErrorKind::TimedOut
            )
        });
        std::thread::sleep(Duration::from_millis(100));
    }
    assert!(cut, "the connection that does not read was not cut");
    served(&bridge, None);
}

/// More connections than descriptors does not bring the bridge down, and a mute connection does not cost a thread
/// forever. The number of connections is capped, and a mute connection is closed.
#[test]
fn mute_connections_are_capped_then_closed() {
    let bridge = start(&[
        ("BRIDGE_CONNECTIONS_MAX", "20"),
        ("BRIDGE_HEADERS_TIMEOUT_SECONDS", "1"),
        ("BRIDGE_METRICS_OPEN", "1"),
    ]);
    let mut mute: Vec<TcpStream> = (0..60)
        .map(|_| TcpStream::connect(&bridge.address).unwrap())
        .collect();
    // the bridge lives; the mute connections are closed after the header timeout, and service comes back
    let waited =
        closed_within(&mut mute[0], Duration::from_secs(4)).expect("mute connection never closed");
    assert!(waited < Duration::from_secs(3), "{waited:?}");
    // all the others are too (those beyond the ceiling as soon as they are accepted): their places are given back
    for (at, stream) in mute.iter_mut().enumerate().skip(1) {
        assert!(
            closed_within(stream, Duration::from_secs(4)).is_some(),
            "mute connection {at} never closed"
        );
    }
    served(&bridge, None);
    let counters = client::get(&format!("{}/metrics", bridge.url))
        .call()
        .unwrap()
        .into_string()
        .unwrap();
    let refused: u64 = counters
        .lines()
        .find_map(|line| line.strip_prefix("bridge_connections_refused_total "))
        .unwrap()
        .parse()
        .unwrap();
    assert!(refused >= 40, "{refused}");
    assert!(counters.contains("bridge_requests_open "));
}

/// Same family: a connection that has already served a request, then falls silent, is closed too.
#[test]
fn a_connection_left_idle_after_a_request_is_closed() {
    let bridge = start(&[("BRIDGE_HEADERS_TIMEOUT_SECONDS", "1")]);
    // (a request that keeps its connection: the `GET /` health check closes it)
    let mut kept = open(&bridge, &post_text("ASK {}"));
    assert_eq!(first_line(&mut kept), "HTTP/1.1 200 OK");
    let waited =
        closed_within(&mut kept, Duration::from_secs(4)).expect("idle connection never closed");
    assert!(waited < Duration::from_secs(3), "{waited:?}");
    // headers sent drop by drop do not hold any longer
    let mut slow = open(&bridge, "GET / HTTP/1.1\r\n");
    let started = Instant::now();
    let mut cut = false;
    while started.elapsed() < Duration::from_secs(4) && !cut {
        cut = slow.write_all(b"X-A: b\r\n").is_err();
        std::thread::sleep(Duration::from_millis(200));
    }
    assert!(
        cut || closed_within(&mut slow, Duration::from_secs(1)).is_some(),
        "slow headers hold the connection"
    );
}

/// On a protected bridge, connections without an account that announce a body without sending it receive 401
/// without holding a thread. Likewise with 413.
#[test]
fn a_refused_request_does_not_wait_for_its_body() {
    let bridge = start(&[
        PROTECTED[0],
        PROTECTED[1],
        ("BRIDGE_CONCURRENT_REQUESTS", "2"),
        ("BRIDGE_UPLOAD_MAX_MIB", "1"),
        WIDE,
    ]);
    let post = |more: &str, length: u64| {
        format!(
            "POST /sparql HTTP/1.1\r\nHost: x\r\nContent-Type: application/sparql-query\r\n{more}Content-Length: {length}\r\n\r\n"
        )
    };
    let mut unknown: Vec<_> = (0..8).map(|_| open(&bridge, &post("", 1000))).collect();
    assert_eq!(first_line(&mut unknown[0]), "HTTP/1.1 401 Unauthorized");
    served(&bridge, Some(BASIC));
    let mut too_big: Vec<_> = (0..8)
        .map(|_| {
            open(
                &bridge,
                &post(&format!("Authorization: {BASIC}\r\n"), 99_999_999),
            )
        })
        .collect();
    assert_eq!(
        first_line(&mut too_big[0]),
        "HTTP/1.1 413 Payload Too Large"
    );
    served(&bridge, Some(BASIC));
    // a refused connection does not stay open waiting for its body
    assert!(closed_within(&mut unknown[7], Duration::from_secs(4)).is_some());
    assert!(closed_within(&mut too_big[7], Duration::from_secs(4)).is_some());
}

/// Same family: bodies sent drop by drop by an admitted client hold no thread, and are refused when they last too
/// long. Big bodies are no more numerous than the worker threads.
#[test]
fn slow_bodies_hold_no_worker_and_big_ones_are_counted() {
    let bridge = start(&[
        ("BRIDGE_CONCURRENT_REQUESTS", "2"),
        ("BRIDGE_BODY_TIMEOUT_SECONDS", "1"),
        ("BRIDGE_QUERY_TEXT_MAX_KIB", "80"),
        ("BRIDGE_METRICS_OPEN", "1"),
        WIDE,
    ]);
    let post = |length: u64| {
        format!(
            "POST /sparql HTTP/1.1\r\nHost: x\r\nContent-Type: application/sparql-query\r\nContent-Length: {length}\r\n\r\nASK"
        )
    };
    let mut slow: Vec<_> = (0..20).map(|_| open(&bridge, &post(5000))).collect();
    // received: being read, or already refused at their timeout on a slow machine
    until("the twenty slow bodies are received by the bridge", || {
        received(&bridge) + answered_with(&bridge, 408) >= 20
    });
    served(&bridge, None);
    assert_eq!(first_line(&mut slow[0]), "HTTP/1.1 408 Request Timeout");
    // Three big bodies at once: the big-body places are counted, so at least one is refused at once, and at least
    // one is received until its timeout. Which one depends on the order in which the bridge handles the three
    // connections, which is not the order they were opened in. Small requests pass.
    // (300,000 bytes: more than a small body, less than four times BRIDGE_QUERY_TEXT_MAX_KIB, the highest the stack holds)
    let mut big: Vec<_> = (0..3).map(|_| open(&bridge, &post(300_000))).collect();
    served(&bridge, None);
    let answers: Vec<String> = big.iter_mut().map(first_line).collect();
    let count = |status: &str| {
        answers
            .iter()
            .filter(|line| line.as_str() == status)
            .count()
    };
    let (refused, late) = (
        count("HTTP/1.1 503 Service Unavailable"),
        count("HTTP/1.1 408 Request Timeout"),
    );
    assert!(
        refused >= 1 && late >= 1 && refused + late == 3,
        "{answers:?}"
    );
    // the places are given back: no request received without a response any more
    until(
        "all the requests have finished, their places given back",
        || received(&bridge) == 0,
    );
    let whole = format!("ASK {{}} #{}", "x".repeat(70_000));
    assert_eq!(
        status_of(
            client::post(&format!("{}/sparql", bridge.url))
                .set("Content-Type", "application/sparql-query")
                .send_string(&whole)
        ),
        200
    );
}

/// A body cut before the announced length is not taken for a complete body, nor written into GreyCat.
#[test]
fn a_body_cut_short_is_not_a_body() {
    let bridge = start(&[("BRIDGE_METRICS_OPEN", "1")]);
    for (method, path, kind) in [
        ("POST", "/sparql", "application/sparql-update"),
        ("POST", "/sparql?default", "application/n-triples"),
        ("PUT", "/sparql?default", "text/turtle"),
    ] {
        let mut stream = open(
            &bridge,
            &format!(
                "{method} {path} HTTP/1.1\r\nHost: x\r\nContent-Type: {kind}\r\nContent-Length: 5000\r\n\r\n<http://example.org/s> <http://example.org/p> \"first\" .\n"
            ),
        );
        // the bridge has received the request, and is reading its body, when sending stops
        until(&format!("{method} {path} received by the bridge"), || {
            received(&bridge) >= 1
        });
        stream.shutdown(std::net::Shutdown::Write).unwrap();
        let line = first_line(&mut stream);
        assert!(
            line == "HTTP/1.1 400 Bad Request" || line == "closed",
            "{method} {path}: {line}"
        );
    }
    served(&bridge, None);
}

/// Waiting for a thread counts in the request's duration, and a refusal for saturation has its log line and its
/// identifier.
#[test]
fn waiting_for_a_worker_counts_and_a_full_queue_is_told_in_the_log() {
    let (_listener, greycat) = mute_greycat();
    let bridge = start(&[
        ("GREYCAT_URL", &greycat),
        ("BRIDGE_CONCURRENT_REQUESTS", "1"),
        ("BRIDGE_QUEUE_MAX", "1"),
        ("BRIDGE_REQUEST_TIMEOUT_SECONDS", "2"),
        ("BRIDGE_LOG_FORMAT", "json"),
        ("BRIDGE_METRICS_OPEN", "1"),
    ]);
    let url = format!("{}/sparql", bridge.url);
    let ask = move |text: &'static str| {
        let url = url.clone();
        std::thread::spawn(move || {
            let started = Instant::now();
            let result = client::post(&url)
                .timeout(Duration::from_secs(20))
                .set("Content-Type", "application/sparql-query")
                .send_string(text);
            let (status, id) = match result {
                Ok(response) | Err(client::Error::Status(_, response)) => (
                    response.status(),
                    response.header("X-Request-Id").unwrap_or("").to_owned(),
                ),
                Err(e) => panic!("no response: {e}"),
            };
            (status, id, started.elapsed())
        })
    };
    // the first holds the only thread for 2 s (mute GreyCat); the second waits in the queue; the third has no place
    // (reading the metrics takes neither a worker thread nor a place in the queue)
    let first = ask("SELECT * { ?s ?p ?o } LIMIT 1");
    until("the first request holds the only thread", || {
        gauge(&bridge, "bridge_requests_processing") == 1
    });
    let second = ask("SELECT * { ?s ?p ?o } LIMIT 2");
    until("the second request is received", || received(&bridge) >= 2);
    let third = ask("ASK {}");
    let (first, second, third) = (
        first.join().unwrap(),
        second.join().unwrap(),
        third.join().unwrap(),
    );
    assert_eq!(first.0, 504);
    assert_eq!(third.0, 503);
    assert!(third.2 < Duration::from_secs(1) && !third.1.is_empty());
    // the second waited 1.7 s in the queue: it has 0.3 s left, not 2 s more
    assert_eq!(second.0, 504, "{second:?}");
    assert!(second.2 < Duration::from_secs(3), "{second:?}");
    let log = log_of(bridge);
    let saturated = log
        .lines()
        .find(|line| line.contains(&third.1))
        .expect("the refusal for saturation is not in the log");
    assert!(saturated.contains("\"status\":503"));
    let waited: serde_json::Value =
        serde_json::from_str(log.lines().find(|line| line.contains(&second.1)).unwrap()).unwrap();
    assert!(
        waited["duration_milliseconds"].as_u64().unwrap() >= 1500,
        "{waited}"
    );
}

/// A client that leaves while waiting costs no computation: its request is logged as 499.
#[test]
fn a_client_gone_while_waiting_is_not_computed() {
    let (_listener, greycat) = mute_greycat();
    let bridge = start(&[
        ("GREYCAT_URL", &greycat),
        ("BRIDGE_CONCURRENT_REQUESTS", "1"),
        ("BRIDGE_REQUEST_TIMEOUT_SECONDS", "1"),
        ("BRIDGE_LOG_FORMAT", "json"),
        ("BRIDGE_METRICS_OPEN", "1"),
    ]);
    let post = |text: &str| {
        format!(
            "POST /sparql HTTP/1.1\r\nHost: x\r\nContent-Type: application/sparql-query\r\nContent-Length: {}\r\n\r\n{text}",
            text.len()
        )
    };
    let mut holding = open(&bridge, &post("SELECT * { ?s ?p ?o } LIMIT 1"));
    until("the first request holds the only thread", || {
        gauge(&bridge, "bridge_requests_processing") == 1
    });
    // the second client waits until its request is received, then leaves
    let leaving = open(&bridge, &post("ASK {}"));
    until("the second request is received", || received(&bridge) >= 2);
    drop(leaving);
    assert!(first_line(&mut holding).starts_with("HTTP/1.1 504"));
    // the abandoned request is counted as 499 at the same time as its log line is written
    until("the abandoned request is counted as 499", || {
        answered_with(&bridge, 499) >= 1
    });
    let log = log_of(bridge);
    assert!(
        log.lines().any(|line| line.contains("\"status\":499")),
        "{log}"
    );
}

/// Simultaneous `GET /health` without an account, with a mute GreyCat, do not take all the threads.
#[test]
fn many_health_checks_at_once_make_one_call_and_hold_nothing() {
    let (_listener, greycat) = mute_greycat();
    let bridge = start(&[
        ("GREYCAT_URL", &greycat),
        ("BRIDGE_CONCURRENT_REQUESTS", "2"),
        ("BRIDGE_HEALTH_CHECK_TIMEOUT_SECONDS", "2"),
        ("BRIDGE_METRICS_OPEN", "1"),
        WIDE,
    ]);
    let checks: Vec<_> = (0..16)
        .map(|_| {
            let url = format!("{}/health", bridge.url);
            std::thread::spawn(move || {
                let started = Instant::now();
                (
                    status_of(client::get(&url).timeout(Duration::from_secs(20)).call()),
                    started.elapsed(),
                )
            })
        })
        .collect();
    // each is received by the bridge, or already answered (an answered check is no longer counted among the received)
    until("the sixteen health checks are received", || {
        received(&bridge) + checks.iter().filter(|check| check.is_finished()).count() as u64 >= 16
    });
    served(&bridge, None);
    for check in checks {
        let (status, took) = check.join().unwrap();
        assert_eq!(status, 503);
        assert!(took < Duration::from_secs(3), "{took:?}");
    }
}

/// If the reader of the log goes away, requests are served all the same, without 500.
#[test]
fn a_log_nobody_reads_fails_no_request() {
    let mut bridge = start(&[]);
    drop(bridge.child.stdout.take());
    for _ in 0..3 {
        served(&bridge, None);
    }
}

/// With `BRIDGE_SHUTDOWN_GRACE_SECONDS=0`, a bridge at rest stops with code 0.
#[test]
fn a_bridge_at_rest_stops_with_zero_even_without_any_delay() {
    let mut bridge = start(&[("BRIDGE_SHUTDOWN_GRACE_SECONDS", "0")]);
    // two requests served on connections the bridge closes after the response: when the client sees the end of the
    // connection, the bridge has nothing left running for it, and it is at rest
    for request in [
        "GET / HTTP/1.1\r\nHost: x\r\n\r\n".to_owned(),
        post_text("ASK {}").replace("\r\n\r\n", "\r\nConnection: close\r\n\r\n"),
    ] {
        let mut stream = open(&bridge, &request);
        let mut answer = String::new();
        stream.read_to_string(&mut answer).unwrap();
        assert!(answer.starts_with("HTTP/1.1 200 OK"), "{request}: {answer}");
    }
    Command::new("kill")
        .args(["-TERM", &bridge.child.id().to_string()])
        .status()
        .unwrap();
    let started = Instant::now();
    let status = loop {
        if let Some(status) = bridge.child.try_wait().unwrap() {
            break status;
        }
        assert!(
            started.elapsed() < Duration::from_secs(5),
            "the bridge did not stop"
        );
        std::thread::sleep(Duration::from_millis(50));
    };
    assert_eq!(status.code(), Some(0));
}

/// Shutdown lets a running request finish, then exits with 0; a request that does not finish in time gives 1.
#[test]
fn stopping_lets_a_running_request_finish_or_says_it_was_cut() {
    let (_listener, greycat) = mute_greycat();
    for (stop_time, code) in [("5", 0), ("1", 1)] {
        let mut bridge = start(&[
            ("GREYCAT_URL", &greycat),
            ("BRIDGE_REQUEST_TIMEOUT_SECONDS", "2"),
            ("BRIDGE_SHUTDOWN_GRACE_SECONDS", stop_time),
            ("BRIDGE_METRICS_OPEN", "1"),
        ]);
        let mut running = open(
            &bridge,
            "POST /sparql HTTP/1.1\r\nHost: x\r\nContent-Type: application/sparql-query\r\nContent-Length: 29\r\n\r\nSELECT * { ?s ?p ?o } LIMIT 1",
        );
        until("the request is being handled", || {
            gauge(&bridge, "bridge_requests_processing") == 1
        });
        Command::new("kill")
            .args(["-TERM", &bridge.child.id().to_string()])
            .status()
            .unwrap();
        let line = first_line(&mut running);
        let started = Instant::now();
        let status = loop {
            if let Some(status) = bridge.child.try_wait().unwrap() {
                break status;
            }
            assert!(
                started.elapsed() < Duration::from_secs(8),
                "the bridge did not stop"
            );
            std::thread::sleep(Duration::from_millis(50));
        };
        assert_eq!(status.code(), Some(code), "shutdown timeout {stop_time}");
        if code == 0 {
            assert!(line.starts_with("HTTP/1.1 504"), "{line}");
        }
    }
}

/// A result of a few mebibytes, computed without GreyCat.
fn big_answer() -> String {
    let values: String = (1..=300)
        .map(|n| n.to_string())
        .collect::<Vec<_>>()
        .join(" ");
    format!("SELECT * {{ VALUES ?a {{ {values} }} VALUES ?b {{ {values} }} }}")
}

fn post_text(text: &str) -> String {
    format!(
        "POST /sparql HTTP/1.1\r\nHost: x\r\nContent-Type: application/sparql-query\r\nContent-Length: {}\r\n\r\n{text}",
        text.len()
    )
}

/// A response whose sending lasts longer than the header timeout is not cut on the way. The connection is not mute while a response is leaving.
#[test]
fn a_slow_reader_gets_its_whole_answer() {
    let bridge = start(&[("BRIDGE_HEADERS_TIMEOUT_SECONDS", "1")]);
    let mut stream = open(&bridge, &post_text(&big_answer()));
    // (on a loaded machine, computing the response alone takes more than ten seconds)
    stream.set_read_timeout(Some(client::patience())).unwrap();
    let (mut read, mut buffer) = (Vec::new(), vec![0u8; 256 << 10]);
    let mut started = Instant::now();
    // a slow reader: sending lasts more than three times the header timeout
    let mut announced: Option<usize> = None;
    loop {
        let got = match stream.read(&mut buffer) {
            Ok(0) | Err(_) => break,
            Ok(got) => got,
        };
        read.extend_from_slice(&buffer[..got]);
        if announced.is_none()
            && let Some(end) = read.windows(4).position(|window| window == b"\r\n\r\n")
        {
            let head = String::from_utf8_lossy(&read[..end]).to_ascii_lowercase();
            let length: usize = head
                .lines()
                .find_map(|line| line.strip_prefix("content-length:"))
                .unwrap()
                .trim()
                .parse()
                .unwrap();
            announced = Some(end + 4 + length);
            // the reader's slowness counts from the first byte received, not from sending the request
            started = Instant::now();
        }
        if announced.is_some_and(|whole| read.len() >= whole) {
            break;
        }
        if started.elapsed() < Duration::from_millis(3500) {
            std::thread::sleep(Duration::from_millis(250));
        }
    }
    let whole = announced.expect("no headers");
    assert!(whole > 2 << 20, "response too small for the test: {whole}");
    assert_eq!(
        read.len(),
        whole,
        "response cut after {:?}",
        started.elapsed()
    );
    assert!(started.elapsed() >= Duration::from_secs(3));
}

/// A log that nobody reads (full pipe) blocks neither the worker threads nor the connection thread: the bridge
/// answers, and the shutdown signal stops it.
#[test]
fn a_log_nobody_drains_blocks_nothing() {
    let mut bridge = start(&[("BRIDGE_METRICS_OPEN", "1")]);
    // the log is never read: its pipe fills up (64 KiB), well before these requests end
    let url = format!(
        "{}/sparql?query={}",
        bridge.url,
        "ASK%20%7B%7D%20%23".to_owned() + &"x".repeat(900)
    );
    for _ in 0..400 {
        assert_eq!(
            status_of(client::get(&url).timeout(Duration::from_secs(5)).call()),
            200
        );
    }
    served(&bridge, None);
    let counters = client::get(&format!("{}/metrics", bridge.url))
        .call()
        .unwrap()
        .into_string()
        .unwrap();
    assert!(counters.contains("bridge_log_lines_lost_total "));
    Command::new("kill")
        .args(["-TERM", &bridge.child.id().to_string()])
        .status()
        .unwrap();
    let started = Instant::now();
    while bridge.child.try_wait().unwrap().is_none() {
        assert!(
            started.elapsed() < Duration::from_secs(6),
            "the bridge does not stop: its log blocks it"
        );
        std::thread::sleep(Duration::from_millis(50));
    }
}

/// Clients that do not read their responses do not make the bridge keep more than its budget. Responses waiting to
/// be sent have a budget: beyond it, 503, and small requests pass.
///
/// The test reads the budget gauge and waits for what it says, rather than a fixed delay. Its responses stay under a
/// client's share, so as to be held.
#[test]
fn answers_nobody_reads_are_held_within_a_budget() {
    let bridge = start(&[
        ("BRIDGE_PENDING_MEMORY_MAX_MIB", "128"),
        ("BRIDGE_RESPONSE_MAX_MIB", "256"),
        ("BRIDGE_REQUEST_MEMORY_MAX_MIB", "0"),
        ("BRIDGE_CONCURRENT_REQUESTS", "8"),
        ("BRIDGE_CLIENT_CONCURRENCY_LIMIT", "0"),
        ("BRIDGE_METRICS_OPEN", "1"),
        WIDE,
    ]);
    let held = || {
        let counters = client::get(&format!("{}/metrics", bridge.url))
            .call()
            .unwrap()
            .into_string()
            .unwrap();
        counters
            .lines()
            .find_map(|line| line.strip_prefix("bridge_pending_memory_bytes "))
            .unwrap()
            .trim()
            .parse::<u64>()
            .unwrap()
    };
    // responses of about ten mebibytes, which twelve connections of the same client ask for without ever reading
    // them: its share of the budget is 32 MiB
    let values: String = (1..=1000)
        .map(|n| n.to_string())
        .collect::<Vec<_>>()
        .join(" ");
    let big = format!("SELECT * {{ VALUES ?a {{ {values} }} VALUES ?b {{ {values} }} }}");
    let post = format!(
        "POST /sparql HTTP/1.1\r\nHost: x\r\nContent-Type: application/sparql-query\r\nAccept: text/csv\r\nContent-Length: {}\r\n\r\n{big}",
        big.len()
    );
    let _deaf: Vec<_> = (0..12).map(|_| open(&bridge, &post)).collect();
    // the bridge holds what the client's share allows, never more
    let started = Instant::now();
    let mut most = 0;
    while most < 16 << 20 {
        assert!(
            started.elapsed() < client::patience(),
            "the budget holds nothing: {most} bytes after {:?}",
            started.elapsed()
        );
        std::thread::sleep(Duration::from_millis(100));
        most = most.max(held());
    }
    for _ in 0..20 {
        std::thread::sleep(Duration::from_millis(100));
        most = most.max(held());
    }
    assert!(
        most <= 32 << 20,
        "{most} bytes held for a client whose share is 32 MiB"
    );
    // the same client's next response is refused, and says why
    let refused = client::post(&format!("{}/sparql", bridge.url))
        .set("Accept", "text/csv")
        .set("Content-Type", "application/sparql-query")
        .send_string(&big);
    match refused {
        Err(client::Error::Status(503, response)) => assert!(
            response
                .into_string()
                .unwrap()
                .contains("BRIDGE_PENDING_MEMORY_MAX_MIB")
        ),
        other => panic!(
            "expected response: 503, received: {:?}",
            other.map(|response| response.status())
        ),
    }
    served(&bridge, None);
    let printed = Command::new("ps")
        .args(["-o", "rss=", "-p", &bridge.child.id().to_string()])
        .output()
        .unwrap();
    let resident_mib = String::from_utf8_lossy(&printed.stdout)
        .trim()
        .parse::<u64>()
        .unwrap()
        >> 10;
    assert!(resident_mib < 400, "{resident_mib} MiB");
}

/// A single client holds neither all the connections (requests whose body does not arrive), nor all the big-body
/// places (chunked sends drop by drop).
#[test]
fn one_client_cannot_hold_all_the_room() {
    // behind a trusted proxy, the client is the address the proxy adds
    let bridge = start(&[
        ("BRIDGE_TRUSTED_PROXIES", "1"),
        ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
        ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
        ("BRIDGE_CLIENT_CONNECTIONS_MAX", "5"),
        ("BRIDGE_CONCURRENT_REQUESTS", "4"),
        ("BRIDGE_BODY_TIMEOUT_SECONDS", "20"),
    ]);
    let slow = |client: &str| {
        format!(
            "POST /sparql HTTP/1.1\r\nHost: x\r\nX-Forwarded-For: {client}\r\nContent-Type: application/sparql-query\r\nContent-Length: 500\r\n\r\nASK"
        )
    };
    let mut held: Vec<_> = (0..12).map(|_| open(&bridge, &slow("1.2.3.4"))).collect();
    // beyond five open requests, this client is refused at once, and its connection closed
    let kept = refused_and_held(
        &mut held,
        "HTTP/1.1 429 Too Many Requests",
        7,
        "open requests",
    );
    let refused = (0..held.len()).find(|at| !kept.contains(at)).unwrap();
    assert!(closed_within(&mut held[refused], Duration::from_secs(4)).is_some());
    // another client does not suffer from it
    let other = |text: &str| {
        format!(
            "POST /sparql HTTP/1.1\r\nHost: x\r\nX-Forwarded-For: 2.2.2.2\r\nContent-Type: application/sparql-query\r\nContent-Length: {}\r\n\r\n{text}",
            text.len()
        )
    };
    assert_eq!(
        first_line(&mut open(&bridge, &other("ASK {}"))),
        "HTTP/1.1 200 OK"
    );
    released(held);
    // big bodies: four places in all, two at most for the same client
    let chunked = |client: &str| {
        format!(
            "POST /sparql HTTP/1.1\r\nHost: x\r\nX-Forwarded-For: {client}\r\nContent-Type: application/sparql-query\r\nTransfer-Encoding: chunked\r\n\r\n1\r\nA\r\n"
        )
    };
    let mut greedy: Vec<_> = (0..4).map(|_| open(&bridge, &chunked("1.2.3.4"))).collect();
    let kept = refused_and_held(
        &mut greedy,
        "HTTP/1.1 503 Service Unavailable",
        2,
        "big bodies",
    );
    let mut fair = open(
        &bridge,
        "POST /sparql HTTP/1.1\r\nHost: x\r\nX-Forwarded-For: 2.2.2.2\r\nContent-Type: application/sparql-query\r\nTransfer-Encoding: chunked\r\n\r\n6\r\nASK {}\r\n0\r\n\r\n",
    );
    assert_eq!(first_line(&mut fair), "HTTP/1.1 200 OK");
    assert!(
        still_held(&mut greedy, &kept),
        "a held big body received a response"
    );
}

/// Big-body places are counted per client, not per whole address. Otherwise, an account from two addresses, or two
/// addresses of the same /64 in open access, would hold all the places with slow bodies, and every big body from the
/// others would receive 503 at once. The client is counted as for its write turn:
/// its checked account, otherwise its /64 and its /48 in IPv6. Here four places, two per client.
#[test]
fn one_client_never_holds_every_big_body_place_from_several_addresses() {
    let chunked = |client: &str, authorization: &str| {
        format!(
            "POST /sparql HTTP/1.1\r\nHost: x\r\nX-Forwarded-For: {client}\r\n{authorization}Content-Type: application/sparql-query\r\nTransfer-Encoding: chunked\r\n\r\n1\r\nA\r\n"
        )
    };
    let fair = |client: &str, authorization: &str| {
        format!(
            "POST /sparql HTTP/1.1\r\nHost: x\r\nX-Forwarded-For: {client}\r\n{authorization}Content-Type: application/sparql-query\r\nTransfer-Encoding: chunked\r\n\r\n6\r\nASK {{}}\r\n0\r\n\r\n"
        )
    };
    let settings = [
        ("BRIDGE_TRUSTED_PROXIES", "1"),
        ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
        ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
        ("BRIDGE_CLIENT_CONNECTIONS_MAX", "20"),
        ("BRIDGE_CONCURRENT_REQUESTS", "4"),
        ("BRIDGE_BODY_TIMEOUT_SECONDS", "20"),
    ];
    // open access: two addresses of the same /64, then two /64s of the same /48
    let free = start(&settings);
    for (first, second) in [
        ("2001:db8:1:2::1", "2001:db8:1:2::2"),
        ("2001:db8:1:3::1", "2001:db8:1:4::1"),
    ] {
        let mut greedy: Vec<_> = [first, first, second, second]
            .iter()
            .map(|client| open(&free, &chunked(client, "")))
            .collect();
        let kept = refused_and_held(
            &mut greedy,
            "HTTP/1.1 503 Service Unavailable",
            2,
            &format!("{first} then {second}"),
        );
        assert_eq!(
            first_line(&mut open(&free, &fair("2001:db8:9:1::1", ""))),
            "HTTP/1.1 200 OK",
            "{first} then {second}"
        );
        assert!(
            still_held(&mut greedy, &kept),
            "{first} then {second}: a held big body received a response"
        );
        released(greedy);
    }
    // one account from two IPv4 addresses
    let password = "test-password-for-tests-0123456789-abcdef";
    let accounts = format!("a1:read:{password}-1;a2:read:{password}-2");
    let mut protected = settings.to_vec();
    protected.push(("SPARQL_ACCOUNTS", &accounts));
    let bridge = start(&protected);
    let basic = |name: &str, number: u8| {
        use base64::Engine;
        format!(
            "Authorization: Basic {}\r\n",
            base64::engine::general_purpose::STANDARD.encode(format!("{name}:{password}-{number}"))
        )
    };
    let mut greedy: Vec<_> = ["10.0.0.1", "10.0.0.1", "10.0.0.2", "10.0.0.2"]
        .iter()
        .map(|client| open(&bridge, &chunked(client, &basic("a1", 1))))
        .collect();
    let kept = refused_and_held(
        &mut greedy,
        "HTTP/1.1 503 Service Unavailable",
        2,
        "one account from two addresses",
    );
    assert_eq!(
        first_line(&mut open(&bridge, &fair("10.0.0.1", &basic("a2", 2)))),
        "HTTP/1.1 200 OK"
    );
    assert!(
        still_held(&mut greedy, &kept),
        "a held big body received a response"
    );
}

/// The per-client throttle counts a client without an account by its /64 in IPv6, like the password throttle, and
/// not by its whole address. Otherwise, a /64 would get past the per-minute rate and the open requests per client by
/// changing address. Another /64 does not suffer from it.
#[test]
fn a_client_without_account_is_its_64() {
    let rated = start(&[
        ("BRIDGE_TRUSTED_PROXIES", "1"),
        ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
        ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
        ("BRIDGE_CLIENT_REQUESTS_PER_MINUTE", "5"),
    ]);
    let ask = |client: &str| {
        format!(
            "POST /sparql HTTP/1.1\r\nHost: x\r\nX-Forwarded-For: {client}\r\nContent-Type: application/sparql-query\r\nContent-Length: 6\r\nConnection: close\r\n\r\nASK {{}}"
        )
    };
    let lines: Vec<String> = (0..40)
        .map(|n| {
            first_line(&mut open(
                &rated,
                &ask(&format!("2001:db8:aa:bb::{:x}", n + 1)),
            ))
        })
        .collect();
    let served = lines
        .iter()
        .filter(|line| line.as_str() == "HTTP/1.1 200 OK")
        .count();
    assert!(
        served == 5
            && lines[5..]
                .iter()
                .all(|line| line == "HTTP/1.1 429 Too Many Requests"),
        "{lines:?}"
    );
    assert_eq!(
        first_line(&mut open(&rated, &ask("2001:db8:aa:bc::1"))),
        "HTTP/1.1 200 OK"
    );
    // the open requests: two per client, whatever the address within the /64
    let open_bridge = start(&[
        ("BRIDGE_TRUSTED_PROXIES", "1"),
        ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
        ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
        ("BRIDGE_CLIENT_CONNECTIONS_MAX", "2"),
        ("BRIDGE_BODY_TIMEOUT_SECONDS", "20"),
    ]);
    let slow = |client: &str| {
        format!(
            "POST /sparql HTTP/1.1\r\nHost: x\r\nX-Forwarded-For: {client}\r\nContent-Type: application/sparql-query\r\nContent-Length: 500\r\n\r\nASK"
        )
    };
    let mut held: Vec<_> = (0..3)
        .map(|n| open(&open_bridge, &slow(&format!("2001:db8:aa:bb::{:x}", n + 1))))
        .collect();
    refused_and_held(&mut held, "HTTP/1.1 429 Too Many Requests", 1, "one /64");
    assert_eq!(
        first_line(&mut open(&open_bridge, &ask("2001:db8:aa:bc::1"))),
        "HTTP/1.1 200 OK"
    );
}

/// Open requests are also counted per /48. Counting per /64 only would let a few /64s fill the connections of an
/// open-access bridge: at scale (4 per client, 100 connections), 110 slow bodies from 28 /64s of the same /56 would
/// close the bridge to any other client. A /48 holds at most one sixteenth of the
/// connections, minus one (here 6): the rest is refused (429), another client is served.
///
/// The bodies leave one by one, and each refusal is read before the next. Sent all at once, the 110 bodies would
/// exceed the connection ceiling before the bridge had closed the refused connections: those beyond the ceiling would
/// be closed without a response, cut short by the Linux kernel (unread data), and the test's read would take them for
/// held bodies. That ceiling is not what the test proves: it stays at zero here.
#[test]
fn a_48_cannot_fill_the_connections() {
    let bridge = start(&[
        ("BRIDGE_TRUSTED_PROXIES", "1"),
        ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
        ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
        ("BRIDGE_CONNECTIONS_MAX", "100"),
        ("BRIDGE_CLIENT_CONNECTIONS_MAX", "4"),
        ("BRIDGE_BODY_TIMEOUT_SECONDS", "20"),
        ("BRIDGE_METRICS_OPEN", "1"),
    ]);
    let slow = |client: &str| {
        format!(
            "POST /sparql HTTP/1.1\r\nHost: x\r\nX-Forwarded-For: {client}\r\nContent-Type: application/sparql-query\r\nContent-Length: 1000\r\n\r\nASK"
        )
    };
    let mut held = Vec::new();
    let mut lines = std::collections::BTreeMap::<String, usize>::new();
    for n in 0..110 {
        let mut stream = open(
            &bridge,
            &slow(&format!("2001:db8:6000:{:x}::{:x}", n / 4, n % 4 + 1)),
        );
        stream
            .set_read_timeout(Some(Duration::from_millis(500)))
            .unwrap();
        let line = first_line(&mut stream);
        if line == "nothing" {
            held.push(stream);
        }
        *lines.entry(line).or_default() += 1;
    }
    assert_eq!(lines.get("nothing"), Some(&6), "{lines:?}");
    assert_eq!(
        lines.get("HTTP/1.1 429 Too Many Requests"),
        Some(&104),
        "{lines:?}"
    );
    assert!(
        held.iter_mut().all(held_open),
        "a held body received a response"
    );
    // another client, in IPv4 or in another /48, is served
    let ask = |client: &str| {
        format!(
            "POST /sparql HTTP/1.1\r\nHost: x\r\nX-Forwarded-For: {client}\r\nContent-Type: application/sparql-query\r\nContent-Length: 6\r\nConnection: close\r\n\r\nASK {{}}"
        )
    };
    assert_eq!(
        first_line(&mut open(&bridge, &ask("198.51.100.7"))),
        "HTTP/1.1 200 OK"
    );
    assert_eq!(
        first_line(&mut open(&bridge, &ask("2001:db8:6001::1"))),
        "HTTP/1.1 200 OK"
    );
    assert_eq!(refused_connections(&bridge), 0);
}

/// A request refused before its body is read (401 without an account) keeps its open-request place until the end of
/// reading the body, which the bridge does for two seconds. The connection is closed after the refusal. Otherwise, a
/// hundred slow bodies from a single address would get past a ceiling of 4, and hold a hundred connections. An honest refused client always receives its response.
#[test]
fn a_refused_body_keeps_its_place_until_its_connection_ends() {
    let bridge = start(&[
        PROTECTED[0],
        PROTECTED[1],
        ("BRIDGE_TRUSTED_PROXIES", "1"),
        ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
        ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
        ("BRIDGE_CONNECTIONS_MAX", "100"),
        ("BRIDGE_CLIENT_CONNECTIONS_MAX", "4"),
    ]);
    let slow = "POST /sparql HTTP/1.1\r\nHost: x\r\nX-Forwarded-For: 203.0.113.9\r\nContent-Type: application/sparql-query\r\nContent-Length: 1000\r\n\r\nASK".to_string();
    let mut refused = Vec::new();
    let mut lines = std::collections::BTreeMap::<String, usize>::new();
    for _ in 0..20 {
        let mut stream = open(&bridge, &slow);
        stream
            .set_read_timeout(Some(Duration::from_secs(5)))
            .unwrap();
        let line = first_line(&mut stream);
        *lines.entry(line).or_default() += 1;
        refused.push(stream);
    }
    // The first four refusals hold their place while their body is read.
    assert_eq!(
        lines.get("HTTP/1.1 401 Unauthorized"),
        Some(&4),
        "{lines:?}"
    );
    assert_eq!(
        lines.get("HTTP/1.1 429 Too Many Requests"),
        Some(&16),
        "{lines:?}"
    );
    // a refusal's connection is closed at the end of that read (2 s), and the place comes back with it
    let waited = closed_within(&mut refused[0], Duration::from_secs(5))
        .expect("refused connection never closed");
    assert!(waited < Duration::from_secs(4), "{waited:?}");
    // the other three held refusals are too, the 429 refusals already were: the places are given back
    for (at, stream) in refused.iter_mut().enumerate().skip(1) {
        assert!(
            closed_within(stream, Duration::from_secs(5)).is_some(),
            "refused connection {at} never closed"
        );
    }
    // an honest client with the wrong password receives its refusal, then its connection is closed
    let wrong = "POST /sparql HTTP/1.1\r\nHost: x\r\nX-Forwarded-For: 203.0.113.9\r\nAuthorization: Basic dGVzdGVyOndyb25n\r\nContent-Type: application/sparql-query\r\nContent-Length: 6\r\n\r\nASK {}";
    let mut honest = open(&bridge, wrong);
    let mut answer = String::new();
    honest.read_to_string(&mut answer).unwrap();
    assert!(
        answer.starts_with("HTTP/1.1 401 Unauthorized")
            && answer.to_ascii_lowercase().contains("connection: close"),
        "{answer}"
    );
    // another client is served
    let ask = format!(
        "POST /sparql HTTP/1.1\r\nHost: x\r\nX-Forwarded-For: 198.51.100.7\r\nAuthorization: {BASIC}\r\nContent-Type: application/sparql-query\r\nContent-Length: 6\r\nConnection: close\r\n\r\nASK {{}}"
    );
    assert_eq!(first_line(&mut open(&bridge, &ask)), "HTTP/1.1 200 OK");
}

/// With the default settings, an address holds 8 open requests, a /48 32: filling the 1,000 connections takes
/// 125 IPv4 addresses, or 32 /48s.
#[test]
fn the_defaults_need_many_clients_to_fill_the_connections() {
    let bridge = start(&[
        ("BRIDGE_TRUSTED_PROXIES", "1"),
        ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
        ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
        ("BRIDGE_BODY_TIMEOUT_SECONDS", "20"),
    ]);
    let slow = |client: &str| {
        format!(
            "POST /sparql HTTP/1.1\r\nHost: x\r\nX-Forwarded-For: {client}\r\nContent-Type: application/sparql-query\r\nContent-Length: 1000\r\n\r\nASK"
        )
    };
    let count = |clients: &mut dyn Iterator<Item = String>| {
        let mut held = Vec::new();
        let mut lines = std::collections::BTreeMap::<String, usize>::new();
        for client in clients {
            let mut stream = open(&bridge, &slow(&client));
            stream
                .set_read_timeout(Some(Duration::from_millis(300)))
                .unwrap();
            let line = first_line(&mut stream);
            if line == "nothing" {
                held.push(stream);
            }
            *lines.entry(line).or_default() += 1;
        }
        (lines, held)
    };
    // one IPv4 address: 8 bodies held, the ninth refused
    let (lines, _ipv4) = count(&mut (0..10).map(|_| "203.0.113.9".to_owned()));
    assert_eq!(
        (
            lines.get("nothing"),
            lines.get("HTTP/1.1 429 Too Many Requests")
        ),
        (Some(&8), Some(&2)),
        "{lines:?}"
    );
    // one /48, from 5 /64s: 32 bodies held, the next 8 refused
    let (lines, _ipv6) = count(&mut (0..40).map(|n| format!("2001:db8:7000:{:x}::1", n / 8)));
    assert_eq!(
        (
            lines.get("nothing"),
            lines.get("HTTP/1.1 429 Too Many Requests")
        ),
        (Some(&32), Some(&8)),
        "{lines:?}"
    );
}

/// A request the HTTP layer refuses has its log line and its count; the health
/// check answers `HEAD /` and `GET /?…`.
#[test]
fn what_the_http_layer_refuses_is_told_and_the_health_check_is_tolerant() {
    let bridge = start(&[("BRIDGE_METRICS_OPEN", "1"), ("BRIDGE_LOG_FORMAT", "json")]);
    assert_eq!(
        first_line(&mut open(&bridge, "HEAD / HTTP/1.1\r\nHost: x\r\n\r\n")),
        "HTTP/1.1 200 OK"
    );
    assert_eq!(
        first_line(&mut open(
            &bridge,
            "GET /?probe=1 HTTP/1.1\r\nHost: x\r\n\r\n"
        )),
        "HTTP/1.1 200 OK"
    );
    assert!(first_line(&mut open(&bridge, "THIS IS NOT HTTP\r\n\r\n")).starts_with("HTTP/1.1 400"));
    let many: String = (0..200).map(|i| format!("X-Header-{i}: a\r\n")).collect();
    assert!(
        first_line(&mut open(
            &bridge,
            &format!("GET /sparql HTTP/1.1\r\nHost: x\r\n{many}\r\n")
        ))
        .starts_with("HTTP/1.1 4")
    );
    // 400 for an unreadable line, 431 for too many headers: the counted status is the one the client received.
    // The count and the log line are written at the end of the connection, after the response.
    let counted = |counters: &str, status: &str| {
        counters
            .lines()
            .find_map(|line| {
                line.strip_prefix(&format!(
                    "bridge_requests_total{{architecture=\"bridge\",status=\"{status}\"}} "
                ))
            })
            .map_or(0, |count| count.parse::<u64>().unwrap())
    };
    let mut last = String::new();
    until(
        "the two unreadable requests are counted, 400 for the line",
        || {
            last = counters(&bridge);
            counted(&last, "400") >= 1 && counted(&last, "400") + counted(&last, "431") >= 2
        },
    );
    let log = log_of(bridge);
    assert!(
        log.lines()
            .filter(|line| line.contains("\"event\":\"request_unreadable\""))
            .count()
            >= 2,
        "{log}"
    );
}

/// A misspelt setting, or one switched on with "true", stops the start: the bridge never runs on the default values
/// without any warning.
#[test]
fn a_setting_the_bridge_does_not_know_stops_the_start() {
    for (name, value) in [
        ("BRIDGE_REQUESTS_TIMEOUT_SECONDS", "5"),
        ("BRIDGE_METRICS_OPEN", "true"),
        ("BRIDGE_ENGINE", "GreyCat"),
    ] {
        let output = Command::new(env!("CARGO_BIN_EXE_oxigraph-bridge"))
            .env_clear()
            .env("GREYCAT_URL", "http://127.0.0.1:9")
            .env("PORT", "0")
            .env(name, value)
            .output()
            .unwrap();
        assert_eq!(output.status.code(), Some(2), "{name}");
        assert!(
            String::from_utf8_lossy(&output.stderr).contains(name),
            "{name}"
        );
    }
}

/// `BRIDGE_LISTEN_ADDRESS`: the bridge listens on the machine alone by default, on the given address otherwise, and logs the
/// address at start-up. An address that is not numeric stops the start.
///
/// The line gives the address obtained, not the one asked for: with `PORT=0`, it gives the port the system chose. The
/// tests therefore do not have to draw a port, release it and hand it to the bridge, which another process could take.
#[test]
fn the_bridge_listens_on_the_machine_itself_unless_told_otherwise() {
    // `start` gives PORT=0 and reads the address from the "listening on" line: the bridge answers there
    let bridge = start(&[]);
    let port = bridge
        .address
        .strip_prefix("127.0.0.1:")
        .and_then(|port| port.parse::<u16>().ok());
    assert!(port.is_some_and(|port| port != 0), "{}", bridge.address);
    assert_eq!(
        status_of(client::get(&format!("{}/", bridge.url)).call()),
        200
    );
    // an IPv6 address is written in brackets, with the port obtained
    let mut child = Command::new(env!("CARGO_BIN_EXE_oxigraph-bridge"))
        .env_clear()
        .env("GREYCAT_URL", "http://127.0.0.1:9")
        .env("PORT", "0")
        .env("BRIDGE_LISTEN_ADDRESS", "::1")
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .unwrap();
    let address = common::listening_address(&mut child).unwrap_or_default();
    let port = address
        .strip_prefix("[::1]:")
        .and_then(|port| port.parse::<u16>().ok())
        .filter(|port| *port != 0);
    let reached = port.map(|port| TcpStream::connect(("::1", port)).is_ok());
    let _ = child.kill();
    let _ = child.wait();
    assert_eq!(reached, Some(true), "{address}");
    for wrong in ["localhost", "0.0.0.0:8080", "[::1]"] {
        let output = Command::new(env!("CARGO_BIN_EXE_oxigraph-bridge"))
            .env_clear()
            .env("GREYCAT_URL", "http://127.0.0.1:9")
            .env("PORT", "0")
            .env("BRIDGE_LISTEN_ADDRESS", wrong)
            .output()
            .unwrap();
        assert_eq!(output.status.code(), Some(2), "{wrong}");
        assert!(
            String::from_utf8_lossy(&output.stderr).starts_with("BRIDGE_LISTEN_ADDRESS: "),
            "{wrong}"
        );
    }
}

/// A slow body does not hold the shutdown back for the whole timeout, and SIGHUP stops the bridge cleanly, like
/// SIGTERM.
#[test]
fn stopping_does_not_wait_for_a_body_that_does_not_come() {
    for signal in ["-TERM", "-HUP"] {
        let mut bridge = start(&[
            ("BRIDGE_SHUTDOWN_GRACE_SECONDS", "20"),
            ("BRIDGE_BODY_TIMEOUT_SECONDS", "60"),
            ("BRIDGE_METRICS_OPEN", "1"),
        ]);
        let mut slow = open(
            &bridge,
            "POST /sparql HTTP/1.1\r\nHost: x\r\nContent-Type: application/sparql-query\r\nContent-Length: 500\r\n\r\nASK",
        );
        until(
            &format!("{signal}: the request with the slow body is received"),
            || received(&bridge) >= 1,
        );
        Command::new("kill")
            .args([signal, &bridge.child.id().to_string()])
            .status()
            .unwrap();
        assert!(
            first_line(&mut slow).starts_with("HTTP/1.1 503"),
            "{signal}"
        );
        let started = Instant::now();
        let status = loop {
            if let Some(status) = bridge.child.try_wait().unwrap() {
                break status;
            }
            assert!(
                started.elapsed() < Duration::from_secs(8),
                "{signal}: the bridge waits for a body that does not come"
            );
            std::thread::sleep(Duration::from_millis(50));
        };
        assert_eq!(status.code(), Some(0), "{signal}");
    }
}

/// Reads a whole response on a kept connection: its first line, its headers in lower case, its body (announced
/// length). Nothing if the connection is closed or cut before.
fn answer(stream: &mut TcpStream) -> Option<(String, String, Vec<u8>)> {
    let (mut read, mut buffer) = (Vec::new(), [0u8; 4096]);
    let end = loop {
        if let Some(end) = read.windows(4).position(|window| window == b"\r\n\r\n") {
            break end;
        }
        match stream.read(&mut buffer) {
            Ok(0) | Err(_) => return None,
            Ok(got) => read.extend_from_slice(&buffer[..got]),
        }
    };
    let head = String::from_utf8_lossy(&read[..end]).to_ascii_lowercase();
    let length: usize = head
        .lines()
        .find_map(|line| line.strip_prefix("content-length:"))
        .map_or(0, |length| length.trim().parse().unwrap());
    while read.len() < end + 4 + length {
        match stream.read(&mut buffer) {
            Ok(0) | Err(_) => return None,
            Ok(got) => read.extend_from_slice(&buffer[..got]),
        }
    }
    let line = head.lines().next().unwrap_or("").to_owned();
    Some((line, head, read[end + 4..end + 4 + length].to_vec()))
}

/// An `ASK {}` request kept open (keep-alive), from the client `forwarded` behind a proxy if given.
fn kept_ask(forwarded: Option<&str>, authorization: Option<&str>) -> String {
    let forwarded = forwarded.map_or(String::new(), |client| {
        format!("X-Forwarded-For: {client}\r\n")
    });
    let authorization =
        authorization.map_or(String::new(), |value| format!("Authorization: {value}\r\n"));
    format!(
        "POST /sparql HTTP/1.1\r\nHost: x\r\n{forwarded}{authorization}Content-Type: application/sparql-query\r\nContent-Length: 6\r\n\r\nASK {{}}"
    )
}

/// A connection kept open after a response (keep-alive, `BRIDGE_HEADERS_TIMEOUT_SECONDS`) keeps its client's place until it
/// ends, and the `GET /` health check, which answers everyone before any count, closes its connection. Otherwise,
/// a single address would fill `BRIDGE_CONNECTIONS_MAX` with health checks or served requests kept open, and every
/// other client would see its connection closed without a response.
#[test]
fn a_kept_connection_holds_its_place_until_it_ends() {
    let bridge = start(&[
        PROTECTED[0],
        PROTECTED[1],
        ("BRIDGE_TRUSTED_PROXIES", "1"),
        ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
        ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
        ("BRIDGE_CONNECTIONS_MAX", "100"),
        ("BRIDGE_CLIENT_CONNECTIONS_MAX", "4"),
        ("BRIDGE_METRICS_OPEN", "1"),
    ]);
    let other = format!(
        "POST /sparql HTTP/1.1\r\nHost: x\r\nX-Forwarded-For: 198.51.100.7\r\nAuthorization: {BASIC}\r\nContent-Type: application/sparql-query\r\nContent-Length: 6\r\nConnection: close\r\n\r\nASK {{}}"
    );
    // `GET /` from a single address, then nothing: 150 connections kept on the client side, one by one
    let health = "GET / HTTP/1.1\r\nHost: x\r\nX-Forwarded-For: 203.0.113.9\r\n\r\n";
    let mut kept = Vec::new();
    let mut lines = std::collections::BTreeMap::<String, usize>::new();
    for _ in 0..150 {
        let mut stream = open(&bridge, health);
        stream
            .set_read_timeout(Some(Duration::from_secs(5)))
            .unwrap();
        let line = answer(&mut stream).map_or_else(
            || "closed".to_owned(),
            |(line, head, _)| format!("{line} {}", head.contains("connection: close")),
        );
        *lines.entry(line).or_default() += 1;
        kept.push(stream);
    }
    // 150 times 200 with `Connection: close`
    assert_eq!(lines.get("http/1.1 200 ok true"), Some(&150), "{lines:?}");
    assert!(
        closed_within(&mut kept[149], Duration::from_secs(2)).is_some(),
        "the health check keeps its connection"
    );
    // another client is served
    assert_eq!(first_line(&mut open(&bridge, &other)), "HTTP/1.1 200 OK");
    released(kept);
    // a served request (200 with the account) then nothing, 150 times from the same address: 4 connections kept, the
    // following ones refused and closed
    let mut kept = Vec::new();
    let mut lines = std::collections::BTreeMap::<String, usize>::new();
    for _ in 0..150 {
        let mut stream = open(&bridge, &kept_ask(Some("203.0.113.9"), Some(BASIC)));
        stream
            .set_read_timeout(Some(Duration::from_secs(5)))
            .unwrap();
        let line = answer(&mut stream).map_or_else(|| "closed".to_owned(), |(line, _, _)| line);
        *lines.entry(line).or_default() += 1;
        kept.push(stream);
    }
    // 4 times 200, then 146 refusals with 429
    assert_eq!(
        (
            lines.get("http/1.1 200 ok"),
            lines.get("http/1.1 429 too many requests")
        ),
        (Some(&4), Some(&146)),
        "{lines:?}"
    );
    assert!(
        kept[..4].iter_mut().all(held_open),
        "a served connection is no longer kept"
    );
    assert_eq!(first_line(&mut open(&bridge, &other)), "HTTP/1.1 200 OK");
    assert_eq!(refused_connections(&bridge), 0);
    // the connection of a client that leaves gives its place back
    released(kept);
    assert_eq!(
        answer(&mut open(
            &bridge,
            &kept_ask(Some("203.0.113.9"), Some(BASIC))
        ))
        .map(|(line, _, _)| line)
        .as_deref(),
        Some("http/1.1 200 ok")
    );
}

/// With this count of connections, an honest client keeps its connection from one request to the next (keep-alive),
/// and holds as many connections as open requests. The platform's health check always answers.
/// Without a proxy, the client is the address of the connection: its place is taken as soon as it is accepted, and a
/// connection beyond its ceiling is closed at once.
#[test]
fn an_honest_client_keeps_its_connections_alive() {
    let bridge = start(&[
        ("BRIDGE_METRICS_OPEN", "1"),
        ("BRIDGE_CLIENT_CONNECTIONS_MAX", "4"),
    ]);
    // one connection, twenty requests in a row: all served on the same connection
    let mut stream = TcpStream::connect(&bridge.address).unwrap();
    stream.set_read_timeout(Some(client::patience())).unwrap();
    for n in 0..20 {
        stream.write_all(kept_ask(None, None).as_bytes()).unwrap();
        let (line, head, body) =
            answer(&mut stream).unwrap_or_else(|| panic!("connection closed at request {n}"));
        assert_eq!(line, "http/1.1 200 ok", "request {n}");
        assert!(!head.contains("connection: close"), "request {n}: {head}");
        assert!(
            String::from_utf8_lossy(&body).contains("true"),
            "request {n}"
        );
    }
    // three other connections kept at the same time, each served several times: four in all, the ceiling
    let mut more: Vec<_> = (0..3)
        .map(|_| TcpStream::connect(&bridge.address).unwrap())
        .collect();
    for round in 0..3 {
        for (n, stream) in more
            .iter_mut()
            .chain(std::iter::once(&mut stream))
            .enumerate()
        {
            stream.set_read_timeout(Some(client::patience())).unwrap();
            stream.write_all(kept_ask(None, None).as_bytes()).unwrap();
            assert_eq!(
                answer(stream).map(|(line, _, _)| line).as_deref(),
                Some("http/1.1 200 ok"),
                "round {round}, connection {n}"
            );
        }
    }
    // a fifth connection from the same address is closed at once, without a response
    let mut fifth = open(&bridge, &kept_ask(None, None));
    assert!(matches!(first_line(&mut fifth).as_str(), "closed" | "cut"));
    // a closed connection gives its place back
    released(more.pop().into_iter().collect());
    let mut again = open(&bridge, &kept_ask(None, None));
    assert_eq!(
        answer(&mut again).map(|(line, _, _)| line).as_deref(),
        Some("http/1.1 200 ok")
    );
    more.extend([stream, again]);
    released(more);
    // (read once the connections are given back: this counter is read from the same address)
    assert_eq!(refused_connections(&bridge), 1);
    // the platform's health check: 50 probes in a row, one connection each, all served and closed
    for n in 0..50 {
        let mut probe = open(&bridge, "GET / HTTP/1.1\r\nHost: x\r\n\r\n");
        let (line, head, _) =
            answer(&mut probe).unwrap_or_else(|| panic!("probe {n} without a response"));
        assert!(
            line == "http/1.1 200 ok" && head.contains("connection: close"),
            "probe {n}: {head}"
        );
        assert!(
            closed_within(&mut probe, Duration::from_secs(2)).is_some(),
            "probe {n} kept"
        );
    }
    served(&bridge, None);
}

/// The same count of connections behind the platform's load balancer: all the connections come from the proxy, and the client is
/// read from `X-Forwarded-For`, request by request. Connections are therefore not counted on acceptance: the bridge
/// would be closed to everyone as soon as the proxy opens more than the ceiling. A connection takes the place of its
/// request's client, and passes it to the next request's client if the proxy reuses it for another.
#[test]
fn behind_a_proxy_each_client_is_counted_not_the_proxy() {
    let bridge = start(&[
        ("BRIDGE_TRUSTED_PROXIES", "1"),
        ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
        ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
        ("BRIDGE_CLIENT_CONNECTIONS_MAX", "2"),
        ("BRIDGE_METRICS_OPEN", "1"),
    ]);
    let status = |stream: &mut TcpStream, client: &str| {
        stream.set_read_timeout(Some(client::patience())).unwrap();
        stream
            .write_all(kept_ask(Some(client), None).as_bytes())
            .unwrap();
        answer(stream).map_or_else(|| "closed".to_owned(), |(line, _, _)| line)
    };
    // a single connection from the proxy, twenty clients in a row: all served, the connection kept
    let mut shared = TcpStream::connect(&bridge.address).unwrap();
    for n in 0..20 {
        assert_eq!(
            status(&mut shared, &format!("192.0.2.{}", n + 1)),
            "http/1.1 200 ok",
            "client {n}"
        );
    }
    // twenty connections from the proxy, kept open, one client each: all served, well beyond 2
    let mut many: Vec<TcpStream> = (0..20)
        .map(|_| TcpStream::connect(&bridge.address).unwrap())
        .collect();
    for (n, stream) in many.iter_mut().enumerate() {
        assert_eq!(
            status(stream, &format!("198.51.100.{}", n + 1)),
            "http/1.1 200 ok",
            "connection {n}"
        );
    }
    // and a second time on each: the place is kept, not taken back
    for (n, stream) in many.iter_mut().enumerate() {
        assert_eq!(
            status(stream, &format!("198.51.100.{}", n + 1)),
            "http/1.1 200 ok",
            "connection {n}, second request"
        );
    }
    // a client that holds two kept connections is refused at the third, connection closed
    let mut first = TcpStream::connect(&bridge.address).unwrap();
    let mut second = TcpStream::connect(&bridge.address).unwrap();
    assert_eq!(status(&mut first, "203.0.113.9"), "http/1.1 200 ok");
    assert_eq!(status(&mut second, "203.0.113.9"), "http/1.1 200 ok");
    let mut third = TcpStream::connect(&bridge.address).unwrap();
    assert_eq!(
        status(&mut third, "203.0.113.9"),
        "http/1.1 429 too many requests"
    );
    assert!(closed_within(&mut third, Duration::from_secs(2)).is_some());
    // the proxy reuses one of its connections for another client: the place passes to that other client, and the
    // first one finds a place again
    assert_eq!(status(&mut second, "192.0.2.200"), "http/1.1 200 ok");
    let mut again = TcpStream::connect(&bridge.address).unwrap();
    assert_eq!(status(&mut again, "203.0.113.9"), "http/1.1 200 ok");
    assert_eq!(refused_connections(&bridge), 0);
}

/// The bridge listens on `::` (IPv4 and IPv6), and trusts `X-Forwarded-For` only from `::1`. A connection to `[::1]`
/// plays the load balancer; a connection to `127.0.0.1` plays a member of the private network, which reaches the same
/// port without going through it (bridge A of a federation, an automation, the operator's workstation as a WireGuard
/// peer). Returns the bridge, the proxy's address and the member's.
fn behind_one_proxy(settings: &[(&str, &str)]) -> (Bridge, String, String) {
    let mut command = Command::new(env!("CARGO_BIN_EXE_oxigraph-bridge"));
    command
        .env_clear()
        .env("GREYCAT_URL", common::accounts_only())
        .env("PORT", "0")
        .env("BRIDGE_LISTEN_ADDRESS", "::");
    command
        .env("BRIDGE_TRUSTED_PROXIES", "1")
        .env("BRIDGE_TRUSTED_PROXY_ADDRESSES", "::1")
        .env("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1");
    for (name, value) in settings {
        command.env(name, value);
    }
    let child = command
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .unwrap();
    let mut bridge = Bridge {
        child,
        address: String::new(),
        url: String::new(),
    };
    let address =
        common::listening_address(&mut bridge.child).expect("the bridge stopped before listening");
    let port = address
        .strip_prefix("[::]:")
        .unwrap_or_else(|| panic!("{address}"))
        .to_owned();
    (bridge.url, bridge.address) = (
        format!("http://127.0.0.1:{port}"),
        format!("127.0.0.1:{port}"),
    );
    for _ in 0..100 {
        if client::get(&format!("{}/", bridge.url)).call().is_ok() {
            return (bridge, format!("[::1]:{port}"), format!("127.0.0.1:{port}"));
        }
        std::thread::sleep(Duration::from_millis(50));
    }
    panic!("the bridge does not answer");
}

/// With `BRIDGE_TRUSTED_PROXIES=1`, `X-Forwarded-For` is trusted only from an address of `BRIDGE_TRUSTED_PROXY_ADDRESSES`: any
/// other connection is counted by its real address as soon as it is accepted, and its header is ignored, without a
/// refusal. Otherwise, a member of the private network that writes the address of a public client would make the
/// victim receive 429 ("too many open connections"), its wrong passwords would throttle the victim's right password,
/// and one written address per connection would fill `BRIDGE_CONNECTIONS_MAX` from a single machine.
#[test]
fn a_private_peer_is_counted_by_its_own_address_whatever_it_writes() {
    let (bridge, proxy, peer) = behind_one_proxy(&[
        PROTECTED[0],
        PROTECTED[1],
        ("BRIDGE_CONNECTIONS_MAX", "100"),
        ("BRIDGE_CLIENT_CONNECTIONS_MAX", "4"),
        ("BRIDGE_REFUSED_CREDENTIALS_PER_MINUTE", "5"),
        ("BRIDGE_METRICS_OPEN", "1"),
    ]);
    const VICTIM: &str = "198.51.100.7";
    let on = |address: &str, forwarded: Option<&str>, authorization: &str| {
        let mut stream = TcpStream::connect(address).unwrap();
        stream
            .set_read_timeout(Some(Duration::from_secs(10)))
            .unwrap();
        stream
            .write_all(kept_ask(forwarded, Some(authorization)).as_bytes())
            .unwrap();
        let line = answer(&mut stream).map_or_else(|| "closed".to_owned(), |(line, _, _)| line);
        (line, stream)
    };
    let victim = || on(&proxy, Some(VICTIM), BASIC).0;
    let tally = |lines: &[String]| {
        lines.iter().fold(
            std::collections::BTreeMap::<String, usize>::new(),
            |mut tally, line| {
                *tally.entry(line.clone()).or_default() += 1;
                tally
            },
        )
    };
    let expected = |pairs: &[(&str, usize)]| {
        pairs
            .iter()
            .map(|(line, count)| ((*line).to_owned(), *count))
            .collect::<std::collections::BTreeMap<_, _>>()
    };
    assert_eq!(victim(), "http/1.1 200 ok");
    // (b) the member writes the victim's address and keeps its connections: it is counted at its own address, and the
    // victim stays served
    let (lines, kept): (Vec<_>, Vec<_>) = (0..4).map(|_| on(&peer, Some(VICTIM), BASIC)).unzip();
    assert_eq!(
        tally(&lines),
        expected(&[("http/1.1 200 ok", 4)]),
        "{lines:?}"
    );
    assert_eq!(victim(), "http/1.1 200 ok");
    // a fifth connection from the member, whatever address it writes, is closed without a response: it is full
    assert_eq!(on(&peer, Some("192.0.2.77"), BASIC).0, "closed");
    released(kept);
    // (d) one written address per connection, 30 connections kept: 4 served, the others closed without a response:
    // the member does not fill the bridge
    let (lines, kept): (Vec<_>, Vec<_>) = (0..30)
        .map(|n| on(&peer, Some(&format!("10.9.{n}.9")), BASIC))
        .unzip();
    assert_eq!(
        tally(&lines),
        expected(&[("closed", 26), ("http/1.1 200 ok", 4)]),
        "{lines:?}"
    );
    assert_eq!(victim(), "http/1.1 200 ok");
    released(kept);
    // (c) wrong passwords under the victim's address throttle the member, not the victim, which keeps
    // its right password
    let wrong = "Basic Z3Vlc3Q6ZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZg=="; // "guest" and 64 times "f", wrong
    let lines: Vec<_> = (0..10).map(|_| on(&peer, Some(VICTIM), wrong).0).collect();
    assert_eq!(
        tally(&lines),
        expected(&[
            ("http/1.1 401 unauthorized", 5),
            ("http/1.1 429 too many requests", 5)
        ]),
        "{lines:?}"
    );
    assert_eq!(victim(), "http/1.1 200 ok");
    assert_eq!(
        on(&peer, None, BASIC).0,
        "http/1.1 429 too many requests",
        "the refusal throttle applies to the member's real address"
    );
    // the log of each of the member's requests carries its real address, never the one it wrote
    let log = log_of(bridge);
    let from_peer = log
        .lines()
        .filter(|line| line.contains("\"client\":\"127.0.0.1\""))
        .count();
    // (4 + 4 + 10 requests, and at least one more)
    assert!(
        from_peer > 4 + 4 + 10,
        "{from_peer} lines from the member\n{log}"
    );
    assert!(
        !log.contains("10.9.") && !log.contains("192.0.2.77"),
        "{log}"
    );
}

/// A connection from an admitted proxy is counted by the client the
/// proxy wrote, not by the proxy's address. The same bridge, also reached directly, counts this member separately.
#[test]
fn an_admitted_proxy_still_carries_many_clients() {
    let (bridge, proxy, peer) = behind_one_proxy(&[
        ("BRIDGE_CLIENT_CONNECTIONS_MAX", "2"),
        ("BRIDGE_METRICS_OPEN", "1"),
    ]);
    let status = |address: &str, client: Option<&str>| {
        let mut stream = TcpStream::connect(address).unwrap();
        stream
            .set_read_timeout(Some(Duration::from_secs(10)))
            .unwrap();
        stream.write_all(kept_ask(client, None).as_bytes()).unwrap();
        (
            answer(&mut stream).map_or_else(|| "closed".to_owned(), |(line, _, _)| line),
            stream,
        )
    };
    // twenty connections from the proxy, kept open, one client each: all served, well beyond 2
    let (lines, many): (Vec<_>, Vec<_>) = (0..20)
        .map(|n| status(&proxy, Some(&format!("198.51.100.{}", n + 1))))
        .unzip();
    assert!(
        lines.iter().all(|line| line == "http/1.1 200 ok"),
        "{lines:?}"
    );
    // a client behind the proxy is refused at its third kept connection
    let (first, a) = status(&proxy, Some("203.0.113.9"));
    let (second, b) = status(&proxy, Some("203.0.113.9"));
    assert_eq!(
        (
            first.as_str(),
            second.as_str(),
            status(&proxy, Some("203.0.113.9")).0.as_str()
        ),
        (
            "http/1.1 200 ok",
            "http/1.1 200 ok",
            "http/1.1 429 too many requests"
        )
    );
    // the member of the private network has its own places, counted at its address
    let (one, c) = status(&peer, Some("203.0.113.10"));
    let (two, d) = status(&peer, None);
    assert_eq!(
        (
            one.as_str(),
            two.as_str(),
            status(&peer, Some("203.0.113.11")).0.as_str()
        ),
        ("http/1.1 200 ok", "http/1.1 200 ok", "closed")
    );
    drop((bridge, many, a, b, c, d));
}

/// Starts the bridge with these settings alone and waits until it stops, ten seconds at most: returns its exit code
/// and its error. A bridge still running at the end of the timeout is stopped, and returns `None`: it started.
fn refused_start(settings: &[(&str, &str)]) -> (Option<i32>, String) {
    use std::io::Read;
    let mut child = Command::new(env!("CARGO_BIN_EXE_oxigraph-bridge"))
        .env_clear()
        .env("GREYCAT_URL", "http://127.0.0.1:9")
        .env("PORT", "0")
        .envs(settings.iter().copied())
        .stdout(Stdio::null())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    let began = std::time::Instant::now();
    let code = loop {
        if let Some(status) = child.try_wait().unwrap() {
            break status.code();
        }
        if began.elapsed() > Duration::from_secs(10) {
            let _ = child.kill();
            let _ = child.wait();
            return (
                None,
                "the bridge started: still running after 10 s".to_owned(),
            );
        }
        std::thread::sleep(Duration::from_millis(50));
    };
    let mut error = String::new();
    child
        .stderr
        .take()
        .unwrap()
        .read_to_string(&mut error)
        .unwrap();
    (code, error)
}

/// Request Flow is not supported: a bridge set up for it (`BRIDGE_TRUSTED_PROXIES=2`, or an admitted local address)
/// does not start. Otherwise, a member of the private network going through Varnish, an admitted local relay, would
/// be trusted on `X-Forwarded-For`: the victim would receive 429, its passwords would be throttled, and the member
/// would hold hundreds of connections. Only the test setting, to act as a load balancer on the machine itself, admits a
/// local address.
#[test]
fn a_bridge_set_for_request_flow_does_not_start() {
    for settings in [
        &[
            ("BRIDGE_LISTEN_ADDRESS", "::"),
            ("BRIDGE_TRUSTED_PROXIES", "2"),
            ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "192.0.2.10,127.0.0.1"),
        ][..],
        &[
            ("BRIDGE_LISTEN_ADDRESS", "::"),
            ("BRIDGE_TRUSTED_PROXIES", "1"),
            ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "192.0.2.10,127.0.0.1"),
        ],
        &[
            ("BRIDGE_LISTEN_ADDRESS", "::"),
            ("BRIDGE_TRUSTED_PROXIES", "1"),
            ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "::1"),
        ],
    ] {
        let (code, error) = refused_start(settings);
        assert_eq!(code, Some(2), "{settings:?}: {error}");
        assert!(
            error.contains("Request Flow is not supported") && !error.contains("listening on"),
            "{settings:?}: {error}"
        );
    }
    // the same setting with the test setting: the bridge starts (this is how the tests play the load balancer)
    let bridge = start(&[
        ("BRIDGE_TRUSTED_PROXIES", "1"),
        ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
        ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
    ]);
    assert_eq!(
        status_of(client::get(&format!("{}/", bridge.url)).call()),
        200
    );
}

/// Two `/1` ranges would trust `X-Forwarded-For` from all of IPv4. A range wider than a /16 in IPv4 or a /48 in IPv6 stops the start.
#[test]
fn a_range_wider_than_a_load_balancer_does_not_start() {
    for wide in ["0.0.0.0/1", "::/1", "172.16.0.0/12"] {
        let (code, error) = refused_start(&[
            ("BRIDGE_TRUSTED_PROXIES", "1"),
            ("BRIDGE_TRUSTED_PROXY_ADDRESSES", wide),
        ]);
        assert_eq!(code, Some(2), "{wide}: {error}");
        assert!(
            error.contains("range wider than a /") && error.contains("exact addresses"),
            "{wide}: {error}"
        );
    }
}

/// Starts the bridge with these settings alone, waits until it listens, stops it, and returns what it wrote on its
/// standard error: the start-up warnings.
fn startup_warnings(settings: &[(&str, &str)]) -> String {
    let mut child = Command::new(env!("CARGO_BIN_EXE_oxigraph-bridge"))
        .env_clear()
        .env("GREYCAT_URL", common::accounts_only())
        .env("PORT", "0")
        .envs(settings.iter().copied())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    let listening = common::listening_address(&mut child);
    let _ = child.kill();
    let _ = child.wait();
    let mut warnings = String::new();
    child
        .stderr
        .take()
        .unwrap()
        .read_to_string(&mut warnings)
        .unwrap();
    assert!(
        listening.is_some(),
        "the bridge stopped before listening: {warnings}"
    );
    warnings
}

/// The test setting `BRIDGE_TEST_LOCAL_TRUSTED_PROXIES=1` lifts the refusals of an admitted local address: set in production,
/// it would give the Request Flow setup its effects back. On the platform (`CC_REVERSE_PROXY_IPS` set), it stops the
/// start; elsewhere, it is used by the tests, and the bridge writes it in the start-up log.
#[test]
fn the_local_test_does_not_start_on_the_platform_and_is_logged_elsewhere() {
    for settings in [
        &[
            ("CC_REVERSE_PROXY_IPS", "127.0.0.1"),
            ("BRIDGE_TRUSTED_PROXIES", "1"),
            ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
            ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
        ][..],
        &[
            ("CC_REVERSE_PROXY_IPS", "192.0.2.10"),
            ("BRIDGE_LISTEN_ADDRESS", "::"),
            ("BRIDGE_TRUSTED_PROXIES", "2"),
            ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "192.0.2.10,127.0.0.1"),
            ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
        ],
    ] {
        let (code, error) = refused_start(settings);
        assert_eq!(code, Some(2), "{settings:?}: {error}");
        assert!(
            error.contains("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES")
                && error.contains("CC_REVERSE_PROXY_IPS")
                && error.contains("remove it"),
            "{settings:?}: {error}"
        );
    }
    let warnings = startup_warnings(&[
        ("BRIDGE_TRUSTED_PROXIES", "1"),
        ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
        ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
    ]);
    assert!(
        warnings.contains("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES")
            && warnings.contains("do not set it in production"),
        "{warnings}"
    );
}

/// `BRIDGE_TEST_PRIVATE_LOAD_TARGETS=1` lets `LOAD` read the private network, `BRIDGE_TEST_FEDERATION_HTTP=1` lets the
/// identity given for an instance be sent unencrypted over `http`. On the platform (`CC_REVERSE_PROXY_IPS` or
/// `INSTANCE_ID` set), each one stops the start, named; elsewhere, each one is used by the tests and the bridge writes it
/// in the start-up log.
#[test]
fn the_private_load_and_http_federation_tests_do_not_start_on_the_platform_and_are_logged_elsewhere()
 {
    let federation = [
        ("BRIDGE_FEDERATION", "1"),
        (
            "BRIDGE_FEDERATION_INSTANCES",
            "http://sparql.public.example/sparql",
        ),
    ];
    for (name, needed) in [
        ("BRIDGE_TEST_PRIVATE_LOAD_TARGETS", &[][..]),
        ("BRIDGE_TEST_FEDERATION_HTTP", &federation[..]),
    ] {
        for (marker, value) in [
            ("CC_REVERSE_PROXY_IPS", "192.0.2.10"),
            ("INSTANCE_ID", "instance-1"),
        ] {
            let mut settings = vec![(name, "1"), (marker, value)];
            if marker == "CC_REVERSE_PROXY_IPS" {
                settings.push(("BRIDGE_TRUSTED_PROXIES", "1"));
            }
            settings.extend_from_slice(needed);
            let (code, error) = refused_start(&settings);
            assert_eq!(code, Some(2), "{settings:?}: {error}");
            assert!(
                error.contains(&format!(
                    "{name}: test setting, refused on the platform ({marker} is set)"
                )) && error.contains("remove it"),
                "{settings:?}: {error}"
            );
        }
        let mut settings = vec![(name, "1")];
        settings.extend_from_slice(needed);
        let warnings = startup_warnings(&settings);
        assert!(
            warnings.contains(name) && warnings.contains("do not set it in production"),
            "{name}: {warnings}"
        );
    }
}

/// The bridge takes the platform's list of load balancers (`CC_REVERSE_PROXY_IPS`) when it is set, with the same
/// refusals, and a message that says what to do. The platform changes this list by restarting the applications
/// itself: a manual copy (`BRIDGE_TRUSTED_PROXY_ADDRESSES`) compared with it would stop the bridge at that
/// restart.
#[test]
fn the_bridge_takes_the_load_balancers_of_the_platform() {
    // one more load balancer, without a manual setting, with blanks, a duplicate and a line ending: the bridge starts
    let bridge = start(&[
        (
            "CC_REVERSE_PROXY_IPS",
            " 192.0.2.10, 192.0.2.11 ,192.0.2.10\n",
        ),
        ("BRIDGE_TRUSTED_PROXIES", "1"),
    ]);
    assert_eq!(
        status_of(client::get(&format!("{}/", bridge.url)).call()),
        200
    );
    drop(bridge);
    // a list of the form the platform gives, made-up addresses: dozens of exact addresses in 10.x, admitted
    let mut observed = vec!["10.3.0.250".to_owned(), "10.4.0.17".to_owned()];
    observed.extend((0..=64).map(|last| format!("10.4.7.{last}")));
    let warnings = startup_warnings(&[
        ("CC_REVERSE_PROXY_IPS", &observed.join(",")),
        ("BRIDGE_TRUSTED_PROXIES", "1"),
    ]);
    assert!(!warnings.contains("CC_REVERSE_PROXY_IPS"), "{warnings}");
    // both set: only the platform's list counts, and the log says the setting is ignored
    let warnings = startup_warnings(&[
        ("CC_REVERSE_PROXY_IPS", "192.0.2.10,192.0.2.11"),
        ("BRIDGE_TRUSTED_PROXIES", "1"),
        ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "192.0.2.10"),
    ]);
    assert!(
        warnings.contains("BRIDGE_TRUSTED_PROXY_ADDRESSES ignored")
            && warnings.contains("CC_REVERSE_PROXY_IPS"),
        "{warnings}"
    );
    // a refused platform list: the message says what to do
    for (listed, said) in [
        ("192.0.2.10,127.0.0.1", "machine itself"),
        ("192.0.2.10,", "item is empty"),
        ("100.64.0.0/10", "range wider"),
    ] {
        let (code, error) = refused_start(&[
            ("CC_REVERSE_PROXY_IPS", listed),
            ("BRIDGE_TRUSTED_PROXIES", "1"),
        ]);
        assert_eq!(code, Some(2), "{listed}: {error}");
        assert!(
            error.contains("CC_REVERSE_PROXY_IPS: ")
                && error.contains(said)
                && error.contains("Clever Cloud support"),
            "{listed}: {error}"
        );
    }
    // a proxy without any list: refused
    let (code, error) = refused_start(&[("BRIDGE_TRUSTED_PROXIES", "1")]);
    assert_eq!(code, Some(2), "{error}");
    assert!(
        error.contains("CC_REVERSE_PROXY_IPS") && error.contains("BRIDGE_TRUSTED_PROXY_ADDRESSES"),
        "{error}"
    );
}
