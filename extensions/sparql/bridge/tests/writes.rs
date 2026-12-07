//! Integration tests of simultaneous writes: the real bridge program is started, in front of a fake GreyCat.
//!
//! In GreyCat, two writes that overlap in the same graph refuse each other. The bridge replays the one GreyCat refuses
//! as a conflicting write (`protocol::replayed`). The bridge holds no write turn per graph.
//! Writes of the embedded Oxigraph architecture pass one at a time, under a single lock: see `tests/write_lock.rs`.
//! Writes of the GreyCat-native architecture do not wait for one another in the bridge. What the bridge must do, each
//! point with its test:
//! - a long write of the GreyCat-native architecture makes no write wait, whether into another graph or the same one;
//! - it holds only its worker thread: the other writes, the reads and the counters pass meanwhile;
//! - it holds only what it writes of its client's write volume quota: the client's other writes pass within the rest,
//!   never beyond the quota;
//! - a conflicting write is replayed and ends accepted, applied only once;
//! - after four replays, the client receives a clear 409, with `Retry-After`; a closed graph is not replayed;
//! - an update that names 1,900 graphs does not slow the health check, through either architecture;
//! - a call that GreyCat refuses with 401 (expired session) is replayed only once after a new login, and the replay
//!   is written to the log;
//! - a read answered 400 with no body (GreyCat's answer to the leftover of an earlier refused call) is replayed once on
//!   a new connection, and the replay is written to the log.
//!
//! The same behaviour is checked in front of a real GreyCat by `tools/test_integration_writes.py`.

mod client;
mod common;

use common::*;
use std::io::{Read, Write};
use std::process::{Command, Stdio};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::time::{Duration, Instant};

fn writes(path: &str) -> bool {
    path.contains("update") || path.contains("apply")
}

fn written(calls: &Calls) -> usize {
    calls
        .lock()
        .unwrap()
        .iter()
        .filter(|(path, _)| writes(path))
        .count()
}

fn until(what: &str, done: impl Fn() -> bool) {
    let started = Instant::now();
    while !done() {
        assert!(started.elapsed() < patience(), "never happened: {what}");
        std::thread::sleep(Duration::from_millis(10));
    }
}

/// A fake GreyCat whose first write stays in progress while the gate is closed. The others pass at once.
fn gated() -> (String, Calls, Arc<AtomicBool>) {
    let (gate, seen) = (Arc::new(AtomicBool::new(false)), AtomicUsize::new(0));
    let open = Arc::clone(&gate);
    let (url, calls) = fake_greycat(move |path, stream| {
        if writes(path) && seen.fetch_add(1, Ordering::SeqCst) == 0 {
            let started = Instant::now();
            while !open.load(Ordering::SeqCst) && started.elapsed() < patience() * 2 {
                std::thread::sleep(Duration::from_millis(5));
            }
        }
        empty(path, stream);
    });
    (url, calls, gate)
}

fn settings<'a>(greycat: &'a str, more: &[(&'a str, &'a str)]) -> Vec<(&'a str, &'a str)> {
    let mut all = vec![
        ("GREYCAT_URL", greycat),
        ("GREYCAT_WRITE_USER", "w"),
        ("GREYCAT_WRITE_PASSWORD", "x"),
        ("BRIDGE_TRUSTED_PROXIES", "1"),
        ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
        ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
        ("BRIDGE_CLIENT_CONCURRENCY_LIMIT", "0"),
        ("BRIDGE_METRICS_OPEN", "1"),
    ];
    all.extend(more);
    all
}

/// What a write received: status, `Retry-After`, text, duration.
struct Answer {
    status: u16,
    retry: Option<String>,
    text: String,
    took: Duration,
}

impl Answer {
    fn ok(&self) -> bool {
        matches!(self.status, 200 | 201 | 204)
    }
}

/// A write of one triple into `graph`, by the way `by`: an update through `/sparql`, through `/greycat/sparql`, or an
/// upload.
fn write(url: &str, by: &str, graph: &str, client: &str) -> Answer {
    let asked = Instant::now();
    let result = if by == "/store" {
        client::post(&format!("{url}/store?graph={graph}"))
            .set("X-Forwarded-For", client)
            .set("Content-Type", "application/n-triples")
            .send_string("<urn:s> <urn:p> \"v\" .\n")
    } else {
        client::post(&format!("{url}{by}"))
            .set("X-Forwarded-For", client)
            .set("Content-Type", "application/sparql-update")
            .send_string(&format!(
                "INSERT DATA {{ GRAPH <{graph}> {{ <urn:s> <urn:p> \"v\" }} }}"
            ))
    };
    match result {
        Ok(response) | Err(client::Error::Status(_, response)) => {
            let (status, retry) = (
                response.status(),
                response.header("Retry-After").map(str::to_owned),
            );
            Answer {
                status,
                retry,
                text: response.into_string().unwrap_or_default(),
                took: asked.elapsed(),
            }
        }
        Err(e) => panic!("no response: {e}"),
    }
}

const WAYS: [&str; 3] = ["/sparql", "/greycat/sparql", "/store"];

/// (a) While a write of the GreyCat-native architecture stays in progress in GreyCat, writes into other graphs are
/// served, by all three ways: it does not hold the write lock of the embedded Oxigraph architecture.
#[test]
fn writes_into_different_graphs_never_wait_for_one_another() {
    let (greycat, calls, gate) = gated();
    let bridge = start(&settings(&greycat, &[]));
    let long = {
        let url = bridge.url.clone();
        std::thread::spawn(move || write(&url, "/greycat/sparql", "urn:g:long", "10.0.0.1").status)
    };
    until("the long write reaches GreyCat", || written(&calls) == 1);
    for (number, by) in WAYS.into_iter().cycle().take(9).enumerate() {
        let answer = write(
            &bridge.url,
            by,
            &format!("urn:g:{number}"),
            &format!("10.0.1.{number}"),
        );
        assert!(answer.ok(), "{by}: {} {}", answer.status, answer.text);
    }
    // all nine are applied, and the long one is still in progress
    assert_eq!((written(&calls), long.is_finished()), (10, false));
    gate.store(true, Ordering::SeqCst);
    assert_eq!(long.join().unwrap(), 200);
}

/// (b) A long write of the GreyCat-native architecture holds only its worker thread. With only two worker threads,
/// while it lasts: writes into the same graph go to GreyCat without waiting (GreyCat arbitrates), so do those into
/// another graph and those of the same client, a read passes, the counters can be read. Nothing in the bridge waits
/// for the end of a write of the GreyCat-native architecture.
#[test]
fn a_long_write_holds_nothing_of_the_bridge_but_its_worker() {
    let (greycat, calls, gate) = gated();
    let bridge = start(&settings(&greycat, &[("BRIDGE_CONCURRENT_REQUESTS", "2")]));
    let long = {
        let url = bridge.url.clone();
        std::thread::spawn(move || write(&url, "/greycat/sparql", "urn:g:long", "10.0.0.1").status)
    };
    until("the long write reaches GreyCat", || written(&calls) == 1);
    for (graph, client) in [
        ("urn:g:long", "10.0.0.2"),
        ("urn:g:long", "10.0.0.1"),
        ("urn:g:elsewhere", "10.0.0.3"),
    ] {
        for by in WAYS {
            let answer = write(&bridge.url, by, graph, client);
            assert!(
                answer.ok(),
                "{by} into {graph}: {} {}",
                answer.status,
                answer.text
            );
        }
    }
    let (status, _) = status_and_text(
        client::post(&format!("{}/sparql", bridge.url))
            .set("Content-Type", "application/sparql-query")
            .send_string("ASK {}"),
    );
    assert_eq!(status, 200);
    // a single worker thread taken, a single request without a response apart from the request that reads the counters
    assert_eq!(
        (
            gauge(&bridge, "bridge_requests_processing"),
            gauge(&bridge, "bridge_requests_open")
        ),
        (1, 2)
    );
    assert_eq!((written(&calls), long.is_finished()), (10, false));
    // no counter mentions a turn
    let counters = client::get(&format!("{}/metrics", bridge.url))
        .call()
        .unwrap()
        .into_string()
        .unwrap();
    assert!(
        !counters.contains("tour") && counters.contains("bridge_writes_replayed_total 0"),
        "{counters}"
    );
    gate.store(true, Ordering::SeqCst);
    assert_eq!(long.join().unwrap(), 200);
}

/// A crossing that could leave a hole in the write volume quota: a long update of the GreyCat-native architecture that
/// writes more than its slice, while the same client writes through the other endpoint. GreyCat refuses the update on
/// its slice, writing nothing, and says what it needs; the bridge reserves exactly that and runs it once more. While
/// that second run lasts, the client's uploads pass only within what is left of its quota, and the next one gets 429
/// with `Retry-After`: the minute never holds more than the quota.
#[test]
fn a_long_update_and_writes_through_the_other_endpoint_never_exceed_the_quota() {
    // 1.5 MiB written, under a quota of 2 MiB: a slice of 128 KiB
    const NEEDS: u64 = 1536 << 10;
    const FLOOR: u64 = 64 << 10;
    let gate = Arc::new(AtomicBool::new(false));
    let mosts: Arc<std::sync::Mutex<Vec<u64>>> = Arc::default();
    let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
    let greycat = format!("http://{}", listener.local_addr().unwrap());
    {
        let (gate, mosts) = (Arc::clone(&gate), Arc::clone(&mosts));
        std::thread::spawn(move || {
            for stream in listener.incoming() {
                let Ok(mut stream) = stream else { continue };
                let _ = stream.set_nodelay(true);
                let (gate, mosts) = (Arc::clone(&gate), Arc::clone(&mosts));
                std::thread::spawn(move || {
                    let mut reader = std::io::BufReader::new(stream.try_clone().unwrap());
                    while let Some((first, authorization, body)) = read_request(&mut reader) {
                        if let Some(answer) =
                            accounts_answer(&first, authorization.as_deref(), &body)
                        {
                            json(&mut stream, answer.as_bytes());
                            continue;
                        }
                        let path = first.split(' ').nth(1).unwrap_or("").to_owned();
                        if !path.contains("sparql_api::update") {
                            if path.contains("triples_held") {
                                json(&mut stream, none_held(&body).as_bytes());
                            } else {
                                empty(&path, &mut stream);
                            }
                            continue;
                        }
                        let most = serde_json::from_slice::<serde_json::Value>(&body)
                            .ok()
                            .and_then(|args| {
                                args.as_array()
                                    .and_then(|list| list.last())
                                    .and_then(serde_json::Value::as_u64)
                            })
                            .expect("the allowance, as last argument");
                        mosts.lock().unwrap().push(most);
                        if most < NEEDS {
                            let refused = format!(
                                "{{\"message\":\"execution: write quota exceeded: this update needs {NEEDS} bytes of triples, more than the {most} the bridge reserved for it. Nothing was written.\"}}"
                            );
                            let _ = stream.write_all(format!("HTTP/1.1 400 Bad Request\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{refused}", refused.len()).as_bytes());
                            continue;
                        }
                        let started = Instant::now();
                        while !gate.load(Ordering::SeqCst) && started.elapsed() < patience() * 2 {
                            std::thread::sleep(Duration::from_millis(5));
                        }
                        json(&mut stream, NEEDS.to_string().as_bytes());
                    }
                });
            }
        });
    }
    let bridge = start(&settings(&greycat, &[("BRIDGE_WRITE_MIB_PER_MINUTE", "2")]));
    let long = {
        let url = bridge.url.clone();
        std::thread::spawn(move || write(&url, "/greycat/sparql", "urn:g:long", "10.0.0.1"))
    };
    until("the second run reaches GreyCat", || {
        mosts.lock().unwrap().len() == 2
    });
    // first the counted body and the slice, then exactly what the update needs
    assert_eq!(*mosts.lock().unwrap(), [FLOOR + (128 << 10), NEEDS]);
    // what is left: 2 MiB minus the 1.5 MiB reserved, 64 KiB per upload, eight uploads
    for upload in 0..8 {
        let answer = write(&bridge.url, "/store", "urn:g:other", "10.0.0.1");
        assert!(
            answer.ok(),
            "upload {upload}: {} {}",
            answer.status,
            answer.text
        );
    }
    let refused = write(&bridge.url, "/store", "urn:g:other", "10.0.0.1");
    assert!(
        refused.status == 429
            && refused.text.contains("BRIDGE_WRITE_MIB_PER_MINUTE")
            && refused.retry.as_deref() == Some("60"),
        "{} {:?} {}",
        refused.status,
        refused.retry,
        refused.text
    );
    // another client is not hindered
    assert!(write(&bridge.url, "/store", "urn:g:other", "10.0.0.2").ok());
    gate.store(true, Ordering::SeqCst);
    let long = long.join().unwrap();
    assert!(long.ok(), "{} {}", long.status, long.text);
    // two runs sent, never a third
    assert_eq!(mosts.lock().unwrap().len(), 2);
    let counters = client::get(&format!("{}/metrics", bridge.url))
        .call()
        .unwrap()
        .into_string()
        .unwrap();
    // the update's 1.5 MiB (its body included) and the eight uploads: exactly the quota of client 10.0.0.1, and the
    // 64 KiB of client 10.0.0.2
    assert!(
        counters.contains(&format!(
            "bridge_write_bytes_total{{kind=\"anonymous\"}} {}\n",
            (2 << 20) + FLOOR
        )),
        "{counters}"
    );
}

const CONFLICTING: &str =
    "{\"message\":\"fusion error, concurrent modification of the same key in core::nodeIndex\"}";

/// A fake GreyCat that refuses the first `refusals` writes with `body` (HTTP 400), then applies. Also returns the
/// number of applied writes.
fn refusing(refusals: usize, body: &'static str) -> (String, Calls, Arc<AtomicUsize>) {
    let (seen, applied) = (AtomicUsize::new(0), Arc::new(AtomicUsize::new(0)));
    let counted = Arc::clone(&applied);
    let (url, calls) = fake_greycat(move |path, stream| {
        if !writes(path) {
            return empty(path, stream);
        }
        if seen.fetch_add(1, Ordering::SeqCst) < refusals {
            let _ = stream.write_all(format!("HTTP/1.1 400 X\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{body}", body.len()).as_bytes());
        } else {
            counted.fetch_add(1, Ordering::SeqCst);
            empty(path, stream);
        }
    });
    (url, calls, applied)
}

/// (c) A write that GreyCat refuses as a conflicting write is replayed by the bridge and ends accepted: the client
/// receives its success without seeing anything, and the write is applied only once.
#[test]
fn a_conflicting_write_is_replayed_until_accepted_and_applied_once() {
    for by in WAYS {
        let (greycat, calls, applied) = refusing(2, CONFLICTING);
        let bridge = start(&settings(&greycat, &[]));
        let answer = write(&bridge.url, by, "urn:g:a", "10.0.0.1");
        assert!(answer.ok(), "{by}: {} {}", answer.status, answer.text);
        // two refusals, then a single applied write: nothing is sent again after the success
        assert_eq!(
            (
                written(&calls),
                applied.load(Ordering::SeqCst),
                gauge(&bridge, "bridge_writes_replayed_total")
            ),
            (3, 1, 2),
            "{by}"
        );
        // the next write is not replayed
        assert!(write(&bridge.url, by, "urn:g:a", "10.0.0.1").ok());
        assert_eq!(
            (
                written(&calls),
                applied.load(Ordering::SeqCst),
                gauge(&bridge, "bridge_writes_replayed_total")
            ),
            (4, 2, 2),
            "{by}"
        );
    }
}

/// (d) A write that always conflicts: four replays, then the client receives a 409 that says nothing was written and
/// that the write must be replayed, with `Retry-After`. A graph held by a loader is a 503, without replay. A deadline
/// too close stops the replays.
#[test]
fn after_four_replays_the_client_gets_a_clear_409_with_retry_after() {
    for by in WAYS {
        let (greycat, calls, applied) = refusing(1000, CONFLICTING);
        let bridge = start(&settings(&greycat, &[]));
        let answer = write(&bridge.url, by, "urn:g:a", "10.0.0.1");
        assert_eq!(
            (answer.status, answer.retry.as_deref()),
            (409, Some("1")),
            "{by}: {}",
            answer.text
        );
        assert!(
            answer.text.contains("nothing was written") && answer.text.contains("Replay"),
            "{by}: {}",
            answer.text
        );
        assert_eq!(
            (
                written(&calls),
                applied.load(Ordering::SeqCst),
                gauge(&bridge, "bridge_writes_replayed_total")
            ),
            (5, 0, 4),
            "{by}"
        );
        assert!(
            answer.took < Duration::from_secs(10),
            "{by}: {:?}",
            answer.took
        );
    }
    // a graph held for a reload stays held for a long time: no replay
    let (greycat, calls, _) = refusing(
        1000,
        "{\"message\":\"graph <urn:g:a> is held by a bulk load (sorted set 7): it is closed to writes until the load ends\"}",
    );
    let bridge = start(&settings(&greycat, &[]));
    let answer = write(&bridge.url, "/greycat/sparql", "urn:g:a", "10.0.0.1");
    assert_eq!(
        (answer.status, written(&calls)),
        (503, 1),
        "{}",
        answer.text
    );
    assert!(
        answer.retry.is_some() && answer.text.contains("reload"),
        "{:?} {}",
        answer.retry,
        answer.text
    );
    // a deadline too close: the refusal is returned without waiting any longer
    let (greycat, calls, _) = refusing(1000, CONFLICTING);
    let bridge = start(&settings(
        &greycat,
        &[("BRIDGE_REQUEST_TIMEOUT_SECONDS", "1")],
    ));
    let answer = write(&bridge.url, "/greycat/sparql", "urn:g:a", "10.0.0.1");
    assert!(
        answer.status == 409 && written(&calls) < 5 && answer.took < Duration::from_secs(3),
        "{}, {} calls, {:?}",
        answer.status,
        written(&calls),
        answer.took
    );
}

/// (e) The single connection thread never reads the graphs of a write. A computation whose cost is the product of the
/// graphs of the request, the pending writes and the graphs of each would block it: with 8 clients sending
/// `INSERT DATA` into 1,900 graphs, the health check would wait for seconds. It answers meanwhile. Through the embedded
/// Oxigraph architecture too, where these updates wait for the write lock: the lock does not read the request.
///
/// The embedded Oxigraph architecture receives `DELETE DATA` into 1,900 graphs. On the connection thread, a deletion
/// follows the same path as an insertion: body read, quota counted on its size, per-client throttle, client's turn,
/// lock. Under the lock, an insertion asks GreyCat, triple by triple, whether it already holds it: 1,901 calls per
/// update, 182,496 for the test, one after the other. This chain of round trips would make up most of the duration of
/// the test, and follow the load of the machine. A deletion does not query
/// GreyCat: the queueing of the 96 updates, the only subject of the test, stays whole. On a 16-core Linux machine,
/// optimised build: 6 s alone, 8 s with processors saturated (16 `yes` loops), 9 s with 32 loops; debug build: 11 s,
/// 19 s, 23 s.
#[test]
fn a_write_into_very_many_graphs_does_not_slow_the_health_check() {
    for (by, operation) in [
        ("/greycat/sparql", "INSERT DATA"),
        ("/sparql", "DELETE DATA"),
    ] {
        health_check_under_writes_into_very_many_graphs(by, operation);
    }
}

fn health_check_under_writes_into_very_many_graphs(by: &'static str, operation: &'static str) {
    // GreyCat takes 50 ms to apply a write
    let (greycat, calls) = fake_greycat(|path, stream| {
        if writes(path) {
            std::thread::sleep(Duration::from_millis(50));
        }
        empty(path, stream);
    });
    let bridge = start(&settings(
        &greycat,
        &[("BRIDGE_WRITE_LOCK_WAIT_SECONDS", "240")],
    ));
    // 8 clients, 3 connections each, 4 updates per connection: each names the graph of its client and 1,900 others
    let writers: Vec<_> = (0..24)
        .map(|writer| {
            let url = bridge.url.clone();
            std::thread::spawn(move || {
                let client = writer / 3;
                (0..4)
                    .map(|round| {
                        let others: String = (0..1900)
                            .map(|graph| {
                                format!("GRAPH<a:{writer}.{round}.{graph}>{{<a:s><a:p>1}}")
                            })
                            .collect();
                        let text =
                            format!("{operation}{{GRAPH<urn:G:h{client}>{{<a:s><a:p>1}}{others}}}");
                        status_and_text(
                            client::post(&format!("{url}{by}"))
                                .set("X-Forwarded-For", &format!("10.20.0.{client}"))
                                .set("Content-Type", "application/sparql-update")
                                .send_string(&text),
                        )
                        .0
                    })
                    .collect::<Vec<u16>>()
            })
        })
        .collect();
    // the health check, every 20 ms, one connection each like the platform's probe: the bridge closes the connection
    // after its response
    let mut times = Vec::new();
    let mut part = [0u8; 1024];
    while writers.iter().any(|writer| !writer.is_finished()) {
        let asked = Instant::now();
        let mut health = std::net::TcpStream::connect(&bridge.address).unwrap();
        health.set_read_timeout(Some(patience())).unwrap();
        health
            .write_all(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
            .unwrap();
        let mut read = Vec::new();
        while !String::from_utf8_lossy(&read).ends_with("SPARQL bridge: /sparql\n") {
            let got = health.read(&mut part).unwrap();
            assert!(
                got > 0,
                "the bridge closed the connection of the health check"
            );
            read.extend_from_slice(&part[..got]);
        }
        assert!(read.starts_with(b"HTTP/1.1 200"));
        times.push(asked.elapsed());
        std::thread::sleep(Duration::from_millis(20));
    }
    let statuses: Vec<u16> = writers
        .into_iter()
        .flat_map(|writer| writer.join().unwrap())
        .collect();
    assert!(
        statuses.len() == 96 && statuses.iter().all(|status| *status == 200),
        "{statuses:?}"
    );
    assert_eq!(written(&calls), 96);
    // the set-up stays light: no deletion reads GreyCat under the lock (see above)
    let scans = calls
        .lock()
        .unwrap()
        .iter()
        .filter(|(path, _)| path.contains("scan"))
        .count();
    assert!(
        operation != "DELETE DATA" || scans == 0,
        "{by}: {scans} reads in GreyCat under the lock, the test becomes long again"
    );
    times.sort();
    let (median, slowest) = (times[times.len() / 2], times[times.len() - 1]);
    println!(
        "{by}: {} health checks, median {median:?}, slowest {slowest:?}",
        times.len()
    );
    // A computation on this thread holds a health check for as long as it runs, past the threshold of the slowest. On
    // a quiet machine, both stay far under their thresholds, which leave room for a loaded machine.
    assert!(
        times.len() >= 10
            && median < Duration::from_millis(50)
            && slowest < Duration::from_millis(500),
        "{by}: {} health checks, median {median:?}, slowest {slowest:?}",
        times.len()
    );
}

/// The fake GreyCat answers without waiting: a hundred calls on a kept connection in less than 2 s. A response sent in
/// two writes would make each call wait 40 ms under Linux (delayed acknowledgement of the header): an `INSERT DATA`
/// into 1,900 graphs through `/sparql` (1,901 calls) would take 76 s, and the pending writes would receive 503.
#[test]
fn the_fake_greycat_answers_a_kept_connection_without_waiting() {
    let (greycat, _) = fake_greycat(empty);
    let mut stream = std::net::TcpStream::connect(greycat.trim_start_matches("http://")).unwrap();
    stream.set_nodelay(true).unwrap();
    stream.set_read_timeout(Some(patience())).unwrap();
    let started = Instant::now();
    let mut part = [0u8; 1024];
    for _ in 0..100 {
        // (a write by `apply`, to which the fake GreyCat answers `null`; an update receives a number)
        stream
            .write_all(
                b"POST /load_api::apply_within HTTP/1.1\r\nHost: x\r\nContent-Length: 2\r\n\r\n[]",
            )
            .unwrap();
        let mut read = Vec::new();
        while !read.ends_with(b"null") {
            let got = stream.read(&mut part).unwrap();
            assert!(got > 0, "the fake GreyCat closed the connection");
            read.extend_from_slice(&part[..got]);
        }
    }
    let took = started.elapsed();
    assert!(took < Duration::from_secs(2), "a hundred calls in {took:?}");
}

/// A call that GreyCat refuses with 401 (GreyCat restarted, session expired) is replayed only once, after a new login
/// of the account, and the replay is written to the bridge's log, without the session. GreyCat refuses a call with 401
/// before processing it: a replayed write is therefore written only once. Refused a second time, the call is not
/// replayed again.
#[test]
fn a_call_refused_401_is_replayed_once_and_said() {
    for (refusals, wanted) in [(1, 200), (usize::MAX, 502)] {
        let left = std::sync::Mutex::new(refusals);
        let (greycat, calls) = fake_greycat(move |path, stream| {
            let mut left = left.lock().unwrap();
            if path.contains("sparql_api::update") && *left > 0 {
                *left -= 1;
                let _ = stream.write_all(b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\n\r\n");
            } else {
                empty(path, stream);
            }
        });
        let mut bridge = start_with(&settings(&greycat, &[]), Stdio::piped);
        let answer = write(&bridge.url, "/greycat/sparql", "urn:g:session", "10.0.0.1");
        assert_eq!(answer.status, wanted, "{}", answer.text);
        assert_eq!(
            written(&calls),
            2,
            "{refusals} refusals: {:?}",
            calls.lock().unwrap()
        );
        Command::new("kill")
            .args(["-TERM", &bridge.child.id().to_string()])
            .status()
            .unwrap();
        let mut said = String::new();
        bridge
            .child
            .stderr
            .take()
            .unwrap()
            .read_to_string(&mut said)
            .unwrap();
        bridge.child.wait().unwrap();
        let line = "GreyCat refuses the session of the account w (401): new login, sparql_api::update_counted replayed once";
        assert_eq!(said.matches(line).count(), 1, "{refusals} refusals: {said}");
        assert!(
            !said.contains("session:w"),
            "the session is in the log: {said}"
        );
    }
}

/// A read that receives GreyCat's answer to the leftover of an earlier refused call (400, no body, the connection
/// closed) is replayed once on a new connection, the client receives its 200, and the replay is written to the
/// bridge's log, naming the function only.
#[test]
fn a_read_answered_400_without_a_body_is_replayed_once_and_said() {
    let first = AtomicBool::new(true);
    let (greycat, calls) = fake_greycat(move |path, stream| {
        if !writes(path) && !path.contains("taken_back") && first.swap(false, Ordering::SeqCst) {
            let _ = stream.write_all(
                b"HTTP/1.0 400 Bad Request\r\nConnection: close\r\nContent-Length: 0\r\n\r\n",
            );
            let _ = stream.shutdown(std::net::Shutdown::Both);
        } else {
            empty(path, stream);
        }
    });
    let mut bridge = start_with(&settings(&greycat, &[]), Stdio::piped);
    let answer = client::post(&format!("{}/sparql", bridge.url))
        .set("X-Forwarded-For", "10.0.0.1")
        .set("Content-Type", "application/sparql-query")
        .send_string("SELECT * WHERE { ?s ?p ?o }");
    let (status, text) = status_and_text(answer);
    assert_eq!(status, 200, "{text}");
    let refused: Vec<String> = calls
        .lock()
        .unwrap()
        .iter()
        .map(|(path, _)| path.clone())
        .filter(|path| !writes(path) && !path.contains("taken_back"))
        .collect();
    assert!(
        refused.len() >= 2 && refused[0] == refused[1],
        "the refused read was not sent again: {refused:?}"
    );
    Command::new("kill")
        .args(["-TERM", &bridge.child.id().to_string()])
        .status()
        .unwrap();
    let mut said = String::new();
    bridge
        .child
        .stderr
        .take()
        .unwrap()
        .read_to_string(&mut said)
        .unwrap();
    bridge.child.wait().unwrap();
    let function = refused[0].trim_start_matches('/');
    let line = format!(
        "GreyCat answered a read 400 with no body (the leftover of an earlier refused call), replayed once on a new \
         connection: {function}"
    );
    assert_eq!(said.matches(&line).count(), 1, "{said}");
}
