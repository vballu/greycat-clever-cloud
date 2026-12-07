//! Integration tests of the write lock: the real bridge program is started, in front of a fake GreyCat that keeps
//! its triples.
//!
//! In the embedded Oxigraph architecture (`/sparql`, `/store`), the bridge reads from GreyCat, computes, then sends the
//! changes: two separate steps. Without a lock, two simultaneous updates that read then write the same data would
//! overwrite each other. A single lock holds for the whole bridge: writes of the embedded Oxigraph architecture pass
//! one at a time, in order of arrival. What the bridge must do, each point with its test:
//! - a counter raised by several clients equals exactly the number of acknowledged updates;
//! - two writes of the embedded Oxigraph architecture are never in progress at the same time in GreyCat;
//! - reads, counters, the health check and writes of the GreyCat-native architecture wait neither for a long write
//!   of the embedded Oxigraph architecture, nor for those waiting behind it;
//! - the lock is released whatever happens: client gone during the wait or during the write, compute process killed,
//!   deadline, 4xx or 5xx response;
//! - a wait that is too long ends in 503 with `Retry-After`, a full queue in an immediate 503;
//! - a request that has no right to write does not take the lock and makes nobody wait;
//! - at shutdown, the waiting writes are refused cleanly and the bridge exits within its timeout;
//! - an update that GreyCat refuses as a conflicting write is computed again in full, under the lock;
//! - a client has only one write at a time: its next ones wait for its turn, and do not make the others wait;
//! - a bridge that is not the first instance of its application refuses to start.

mod client;
mod common;

use common::*;
use std::io::{BufReader, Write};
use std::net::TcpListener;
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

const CONFLICTING: &str =
    "{\"message\":\"fusion error, concurrent modification of the same key in core::nodeIndex\"}";
const INTEGER: &str = "^^<http://www.w3.org/2001/XMLSchema#integer>";

/// A fake GreyCat that keeps its triples: it answers `scan` and applies `apply`, like the real one.
#[derive(Default)]
struct Fake {
    /// (graph, subject, predicate, object), written as GreyCat returns them.
    triples: Mutex<Vec<[String; 4]>>,
    /// The writes through `load_api::apply` (embedded Oxigraph architecture and uploads) in progress, and the largest
    /// number seen at the same time.
    applying: AtomicUsize,
    most: AtomicUsize,
    /// The writes through `apply` and through `sparql_api::update` (GreyCat-native architecture) that succeeded.
    applied: AtomicUsize,
    updated: AtomicUsize,
    /// While this is true, a write through `apply` stays in progress.
    held: AtomicBool,
    /// This number of next `apply` calls is refused as a conflicting write: a write of the GreyCat-native architecture
    /// has just added 10 to the counter.
    conflicts: AtomicUsize,
    /// The next `apply` calls fail (HTTP 500).
    failing: AtomicBool,
    /// The duration of each `apply`.
    apply_time: Mutex<Duration>,
    /// The deadline received by each `apply` (`load_api::apply_within`), in milliseconds, 0 for none.
    deadlines: Mutex<Vec<u64>>,
    /// Like the real GreyCat, an `apply` longer than its deadline stops at it and writes nothing.
    keeps_deadline: AtomicBool,
}

impl Fake {
    /// The value of the counter `<urn:c> <urn:n>` of the default graph: all the values found.
    fn counter(&self) -> Vec<u64> {
        let triples = self.triples.lock().unwrap();
        triples
            .iter()
            .filter(|t| t[1] == "<urn:c>" && t[2] == "<urn:n>")
            .map(|t| {
                t[3].trim_start_matches('"')
                    .split('"')
                    .next()
                    .unwrap()
                    .parse()
                    .unwrap()
            })
            .collect()
    }

    fn set_counter(&self, value: u64) {
        let mut triples = self.triples.lock().unwrap();
        triples.retain(|t| !(t[1] == "<urn:c>" && t[2] == "<urn:n>"));
        triples.push([
            "default".into(),
            "<urn:c>".into(),
            "<urn:n>".into(),
            format!("\"{value}\"{INTEGER}"),
        ]);
    }

    fn scan(&self, arguments: &serde_json::Value) -> Vec<u8> {
        let wanted: Vec<Option<&str>> = (0..4).map(|i| arguments[i].as_str()).collect();
        let triples = self.triples.lock().unwrap();
        let rows: Vec<serde_json::Value> = triples
            .iter()
            .filter(|t| {
                wanted
                    .iter()
                    .zip(t.iter())
                    .all(|(wanted, got)| wanted.is_none_or(|wanted| wanted == got))
            })
            .map(|t| serde_json::json!({"g": t[0], "s": t[1], "p": t[2], "o": t[3]}))
            .collect();
        serde_json::json!({"rows": rows, "next": null})
            .to_string()
            .into_bytes()
    }

    /// `sparql_api::triples_held`: for each triple of the four lists, true if it is kept, as `scan` would say.
    fn triples_held(&self, arguments: &serde_json::Value) -> Vec<u8> {
        let triples = self.triples.lock().unwrap();
        let column = |i: usize| arguments[i].as_array().cloned().unwrap_or_default();
        let (graphs, s, p, o) = (column(0), column(1), column(2), column(3));
        let held: Vec<bool> = (0..graphs.len())
            .map(|i| {
                triples.iter().any(|t| {
                    [&graphs[i], &s[i], &p[i], &o[i]]
                        .iter()
                        .zip(t.iter())
                        .all(|(asked, got)| asked.as_str() == Some(got.as_str()))
                })
            })
            .collect();
        serde_json::json!(held).to_string().into_bytes()
    }

    fn apply(&self, arguments: &serde_json::Value) {
        let mut triples = self.triples.lock().unwrap();
        let list = |i: usize| arguments[i].as_array().cloned().unwrap_or_default();
        for ((kind, graph), text) in list(0).iter().zip(list(1)).zip(list(2)) {
            let (graph, text) = (
                graph.as_str().unwrap().to_owned(),
                text.as_str().unwrap().to_owned(),
            );
            let rows = text.lines().filter_map(|line| {
                let mut parts = line.strip_suffix(" .")?.splitn(3, ' ');
                Some([
                    graph.clone(),
                    parts.next()?.to_owned(),
                    parts.next()?.to_owned(),
                    parts.next()?.to_owned(),
                ])
            });
            match kind.as_str().unwrap() {
                "clear" | "drop" => triples.retain(|t| t[0] != graph),
                "remove" => {
                    let gone: Vec<_> = rows.collect();
                    triples.retain(|t| !gone.contains(t));
                }
                "add" => {
                    for row in rows {
                        if !triples.contains(&row) {
                            triples.push(row);
                        }
                    }
                }
                _ => {}
            }
        }
    }

    fn answer(&self, path: &str, body: &[u8]) -> (u16, Vec<u8>) {
        let arguments: serde_json::Value = serde_json::from_slice(body).unwrap_or_default();
        if path.contains("login") {
            (200, b"\"session\"".to_vec())
        } else if path.contains("scan") {
            (200, self.scan(&arguments))
        } else if path.contains("triples_held") {
            (200, self.triples_held(&arguments))
        } else if path.contains("graphs") || path.contains("taken_back") {
            (200, b"[]".to_vec())
        } else if path.contains("load_api::apply") {
            let now = self.applying.fetch_add(1, Ordering::SeqCst) + 1;
            self.most.fetch_max(now, Ordering::SeqCst);
            let started = Instant::now();
            while self.held.load(Ordering::SeqCst) && started.elapsed() < patience() * 2 {
                std::thread::sleep(Duration::from_millis(5));
            }
            let within = arguments[3].as_u64().unwrap_or(u64::MAX);
            self.deadlines.lock().unwrap().push(within);
            let apply_time = *self.apply_time.lock().unwrap();
            let late = self.keeps_deadline.load(Ordering::SeqCst)
                && within > 0
                && apply_time > Duration::from_millis(within);
            std::thread::sleep(if late {
                Duration::from_millis(within)
            } else {
                apply_time
            });
            let answer = if late {
                // what the real GreyCat returns (`Loader::LATE`, read on GreyCat 8.4.666)
                (400, b"{\"message\":\"write deadline passed: the write ran past the time left under the write lock of the bridge, and nothing of it was written\",\"stack\":[]}".to_vec())
            } else if self.failing.load(Ordering::SeqCst) {
                (500, b"{\"message\":\"failure\",\"stack\":[]}".to_vec())
            } else if self.conflicts.load(Ordering::SeqCst) > 0 {
                self.conflicts.fetch_sub(1, Ordering::SeqCst);
                // a write of the GreyCat-native architecture passed between the read and the write of this one:
                // GreyCat refuses
                let value = self.counter()[0];
                self.set_counter(value + 10);
                (400, CONFLICTING.as_bytes().to_vec())
            } else {
                self.apply(&arguments);
                self.applied.fetch_add(1, Ordering::SeqCst);
                (200, b"null".to_vec())
            };
            self.applying.fetch_sub(1, Ordering::SeqCst);
            answer
        } else if path.contains("query_as") {
            // the GreyCat engine returns the content type, then the response
            (200, b"\"text/csv\\nyes\"".to_vec())
        } else {
            if path.contains("sparql_api::update") {
                self.updated.fetch_add(1, Ordering::SeqCst);
                // an update of the GreyCat-native architecture returns the bytes of triples written
                return (200, b"0".to_vec());
            }
            (200, b"null".to_vec())
        }
    }
}

fn fake() -> (String, Arc<Fake>) {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let url = format!("http://{}", listener.local_addr().unwrap());
    let fake = Arc::new(Fake::default());
    let serving = Arc::clone(&fake);
    std::thread::spawn(move || {
        for stream in listener.incoming() {
            let Ok(mut stream) = stream else { continue };
            let fake = Arc::clone(&serving);
            std::thread::spawn(move || {
                let mut reader = BufReader::new(stream.try_clone().unwrap());
                loop {
                    let Some((first, authorization, body)) = read_request(&mut reader) else {
                        return;
                    };
                    // the accounts' login and their permissions
                    let (status, answer) =
                        match accounts_answer(&first, authorization.as_deref(), &body) {
                            Some(accounts) => (200, accounts.into_bytes()),
                            None => fake.answer(first.split(' ').nth(1).unwrap_or(""), &body),
                        };
                    let head = format!(
                        "HTTP/1.1 {status} X\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n",
                        answer.len()
                    );
                    if stream
                        .write_all(head.as_bytes())
                        .and_then(|()| stream.write_all(&answer))
                        .is_err()
                    {
                        return;
                    }
                }
            });
        }
    });
    (url, fake)
}

fn until(what: &str, done: impl Fn() -> bool) {
    let started = Instant::now();
    while !done() {
        assert!(started.elapsed() < patience(), "never happened: {what}");
        std::thread::sleep(Duration::from_millis(10));
    }
}

/// The bridge's settings: writing open, a wait for the lock longer than anything a test waits for.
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
        ("BRIDGE_WRITE_LOCK_WAIT_SECONDS", "240"),
    ];
    all.extend(more);
    all
}

const INCREMENT: &str = "DELETE { <urn:c> <urn:n> ?v } INSERT { <urn:c> <urn:n> ?w } WHERE { <urn:c> <urn:n> ?v BIND(?v + 1 AS ?w) }";

/// Sends a request and returns its status, its `Retry-After`, its text and its duration.
fn send(request: client::Request, body: &str) -> (u16, Option<String>, String, Duration) {
    let asked = Instant::now();
    match request.send_string(body) {
        Ok(response) | Err(client::Error::Status(_, response)) => {
            let (status, retry) = (
                response.status(),
                response.header("Retry-After").map(str::to_owned),
            );
            (
                status,
                retry,
                response.into_string().unwrap_or_default(),
                asked.elapsed(),
            )
        }
        Err(e) => panic!("no response: {e}"),
    }
}

/// An update through `/sparql` (embedded Oxigraph architecture) or `/greycat/sparql` (GreyCat-native architecture).
/// The bridge account of the token tests, "tester" and its test password: a token bridge always has an account.
/// On a bridge without accounts, the presented name is not checked: the header changes nothing.
const ACCOUNT: &str = "Basic dGVzdGVyOnRlc3QtcGFzc3dvcmQtYWFhYWFhYWFhYWFhYWFhYWFhYWFhYQ==";

fn update(url: &str, by: &str, text: &str) -> (u16, Option<String>, String, Duration) {
    send(
        client::post(&format!("{url}{by}"))
            .set("Content-Type", "application/sparql-update")
            .set("Authorization", ACCOUNT),
        text,
    )
}

/// An update that puts a new triple in `graph`: it always has something to write.
fn insert(url: &str, by: &str, graph: &str) -> u16 {
    static NEXT: AtomicUsize = AtomicUsize::new(0);
    update(
        url,
        by,
        &format!(
            "INSERT DATA {{ GRAPH <{graph}> {{ <urn:s> <urn:p> \"v{}\" }} }}",
            NEXT.fetch_add(1, Ordering::SeqCst)
        ),
    )
    .0
}

/// Starts a write of the embedded Oxigraph architecture that stays in progress in GreyCat, and waits for it to get
/// there.
fn long_write(url: &str, fake: &Arc<Fake>) -> std::thread::JoinHandle<u16> {
    fake.held.store(true, Ordering::SeqCst);
    let url = url.to_owned();
    let long = std::thread::spawn(move || insert(&url, "/sparql", "urn:g:long"));
    until("the long write reaches GreyCat", || {
        fake.applying.load(Ordering::SeqCst) == 1
    });
    long
}

/// Several clients raise the same counter with `DELETE … INSERT … WHERE`, through the embedded Oxigraph architecture.
/// Without the lock, two updates would read the same value and overwrite each other: the counter would end below the
/// number of acknowledged updates. With it, it equals exactly this number, and GreyCat never sees two writes at a
/// time.
#[test]
fn a_counter_raised_by_several_clients_counts_every_acknowledged_update() {
    let (greycat, fake) = fake();
    fake.set_counter(0);
    *fake.apply_time.lock().unwrap() = Duration::from_millis(5);
    let bridge = start(&settings(&greycat, &[]));
    let clients: Vec<_> = (0..6)
        .map(|client| {
            let url = bridge.url.clone();
            std::thread::spawn(move || {
                (0..5)
                    .filter(|round| {
                        // one update in four by form, one in the address, one under an encoded parameter name
                        let sent = match (client + round) % 4 {
                            0 => update(&url, "/sparql", INCREMENT),
                            3 => send(
                                client::post(&format!("{url}/sparql")).set(
                                    "Content-Type",
                                    "application/x-www-form-urlencoded; charset=utf-8",
                                ),
                                &format!(
                                    "x=query=1&%75pd%61te={}",
                                    form_urlencoded::byte_serialize(INCREMENT.as_bytes())
                                        .collect::<String>()
                                ),
                            ),
                            1 => send(
                                client::post(&format!("{url}/sparql"))
                                    .set("Content-Type", "application/x-www-form-urlencoded"),
                                &format!(
                                    "update={}",
                                    form_urlencoded::byte_serialize(INCREMENT.as_bytes())
                                        .collect::<String>()
                                ),
                            ),
                            _ => send(
                                client::post(&format!(
                                    "{url}/sparql?update={}",
                                    form_urlencoded::byte_serialize(INCREMENT.as_bytes())
                                        .collect::<String>()
                                ))
                                .set("Content-Type", "application/x-www-form-urlencoded"),
                                "",
                            ),
                        };
                        assert!(sent.0 == 200 || sent.0 == 503, "{} {}", sent.0, sent.2);
                        sent.0 == 200
                    })
                    .count() as u64
            })
        })
        .collect();
    let acknowledged: u64 = clients
        .into_iter()
        .map(|client| client.join().unwrap())
        .sum();
    assert_eq!(acknowledged, 30);
    assert_eq!(fake.counter(), vec![acknowledged]);
    assert_eq!(
        (
            fake.most.load(Ordering::SeqCst),
            fake.applied.load(Ordering::SeqCst)
        ),
        (1, 30)
    );
    assert_eq!(
        (
            gauge(&bridge, "bridge_writes_waiting"),
            gauge(&bridge, "bridge_writes_refused_total")
        ),
        (0, 0)
    );
}

/// Two writes of the embedded Oxigraph architecture are never in progress at the same time in GreyCat, whatever their
/// form: update, upload, replacement or deletion of a graph, in the same graph or not.
#[test]
fn two_writes_of_the_embedded_architecture_are_never_under_way_together() {
    let (greycat, fake) = fake();
    *fake.apply_time.lock().unwrap() = Duration::from_millis(20);
    let bridge = start(&settings(&greycat, &[]));
    let writers: Vec<_> = (0..8)
        .map(|writer| {
            let url = bridge.url.clone();
            std::thread::spawn(move || {
                for round in 0..3 {
                    let graph = format!("urn:g:{}", (writer + round) % 3);
                    let document = client::request(
                        ["POST", "PUT"][round % 2],
                        &format!("{url}/store?graph={graph}"),
                    )
                    .set("Content-Type", "application/n-triples");
                    let status = match writer % 3 {
                        0 => insert(&url, "/sparql", &graph),
                        1 => {
                            send(
                                document,
                                &format!("<urn:s{writer}> <urn:p> \"{round}\" .\n"),
                            )
                            .0
                        }
                        _ => {
                            send(
                                client::post(&format!("{url}/store"))
                                    .set("Content-Type", "application/n-quads"),
                                &format!("<urn:s{writer}> <urn:p> \"{round}\" <{graph}> .\n"),
                            )
                            .0
                        }
                    };
                    assert!(matches!(status, 200 | 201 | 204), "{status}");
                }
            })
        })
        .collect();
    writers
        .into_iter()
        .for_each(|writer| writer.join().unwrap());
    assert_eq!(
        (
            fake.most.load(Ordering::SeqCst),
            fake.applied.load(Ordering::SeqCst)
        ),
        (1, 24)
    );
}

/// Writes of the GreyCat-native architecture and all reads pass while a write of the embedded Oxigraph architecture
/// lasts and others wait behind it, with only two worker threads: a waiting write holds no worker thread.
#[test]
fn reads_and_writes_of_the_greycat_native_architecture_do_not_wait_for_the_lock() {
    let (greycat, fake) = fake();
    let bridge = start(&settings(&greycat, &[("BRIDGE_CONCURRENT_REQUESTS", "2")]));
    let long = long_write(&bridge.url, &fake);
    let waiting: Vec<_> = (0..3)
        .map(|number| {
            let url = bridge.url.clone();
            // (three clients: the writes of the same client wait for its turn, outside the lock's queue)
            let address = format!("10.30.0.{number}");
            std::thread::spawn(move || if number == 0 { send(client::delete(&format!("{url}/store?default")).set("X-Forwarded-For", &address), "").0 } else { send(client::post(&format!("{url}/sparql")).set("Content-Type", "application/sparql-update").set("X-Forwarded-For", &address), &format!("INSERT DATA {{ GRAPH <urn:g:long> {{ <urn:s> <urn:p> \"a{number}\" }} }}")).0 })
        })
        .collect();
    until("three writes wait for the lock", || {
        gauge(&bridge, "bridge_writes_waiting") == 3
    });
    for _ in 0..3 {
        // the health check, the counters, a read by each architecture, a read by form
        assert_eq!(
            client::get(&format!("{}/", bridge.url))
                .call()
                .unwrap()
                .status(),
            200
        );
        for by in ["/sparql", "/greycat/sparql"] {
            let asked = send(
                client::post(&format!("{}{by}", bridge.url))
                    .set("Content-Type", "application/sparql-query"),
                "ASK { ?s ?p ?o }",
            );
            assert_eq!(asked.0, 200, "{by}: {}", asked.2);
            assert_eq!(
                send(
                    client::get(&format!("{}{by}?query=ASK%20%7B%7D", bridge.url)),
                    ""
                )
                .0,
                200,
                "{by}"
            );
        }
        assert_eq!(
            send(
                client::post(&format!("{}/sparql", bridge.url))
                    .set("Content-Type", "application/x-www-form-urlencoded"),
                "query=ASK%20%7B%20%3Fupdate%20%3Fp%20%3Fo%20%7D"
            )
            .0,
            200
        );
        assert_eq!(
            send(
                client::get(&format!("{}/store?graph=urn:g:absent", bridge.url)),
                ""
            )
            .0,
            404
        );
        // a write of the GreyCat-native architecture, into the very graph of the long write
        assert_eq!(insert(&bridge.url, "/greycat/sparql", "urn:g:long"), 200);
    }
    // nothing moved: the long write is alone in GreyCat, the other three still wait
    assert_eq!(
        (
            fake.applying.load(Ordering::SeqCst),
            fake.applied.load(Ordering::SeqCst),
            fake.updated.load(Ordering::SeqCst)
        ),
        (1, 0, 3)
    );
    assert_eq!(
        (
            gauge(&bridge, "bridge_writes_waiting"),
            gauge(&bridge, "bridge_requests_processing")
        ),
        (3, 1)
    );
    fake.held.store(false, Ordering::SeqCst);
    assert_eq!(long.join().unwrap(), 200);
    for waiter in waiting {
        assert!(matches!(waiter.join().unwrap(), 200 | 204));
    }
    assert_eq!(
        (
            fake.most.load(Ordering::SeqCst),
            fake.applied.load(Ordering::SeqCst),
            gauge(&bridge, "bridge_writes_waiting")
        ),
        (1, 4, 0)
    );
}

fn raw_update(graph: &str) -> Vec<u8> {
    let text = format!("INSERT DATA {{ GRAPH <{graph}> {{ <urn:s> <urn:p> \"abandoned\" }} }}");
    // (from a client other than the long write's: it waits for the lock, not for its client's turn)
    format!("POST /sparql HTTP/1.1\r\nHost: x\r\nX-Forwarded-For: 10.31.0.1\r\nContent-Type: application/sparql-update\r\nContent-Length: {}\r\n\r\n{text}", text.len()).into_bytes()
}

/// The lock is released whatever happens to the request that holds it or waits for it: the next write passes.
/// If a case kept it, the next write would receive 503 at the end of its wait.
#[test]
fn the_lock_is_given_back_whatever_happens_to_the_request() {
    let (greycat, fake) = fake();
    let bridge = start(&settings(&greycat, &[]));
    let applied = || fake.applied.load(Ordering::SeqCst);
    let next = |expected: usize| {
        assert_eq!(insert(&bridge.url, "/sparql", "urn:g:next"), 200);
        assert_eq!(
            (applied(), gauge(&bridge, "bridge_writes_waiting")),
            (expected, 0)
        );
    };
    // 1. a client leaves while waiting for the lock: its write does not happen, its place is given back
    let long = long_write(&bridge.url, &fake);
    let leaving = open(&bridge, &raw_update("urn:g:abandoned"));
    until("the write waits for the lock", || {
        gauge(&bridge, "bridge_writes_waiting") == 1
    });
    drop(leaving);
    until("the abandoned wait is no longer counted", || {
        gauge(&bridge, "bridge_writes_waiting") == 0
    });
    fake.held.store(false, Ordering::SeqCst);
    assert_eq!((long.join().unwrap(), applied()), (200, 1));
    next(2);
    // 2. a client leaves during its write: the write runs to its end, and keeps the lock until then
    fake.held.store(true, Ordering::SeqCst);
    let leaving = open(&bridge, &raw_update("urn:g:abandoned"));
    until("the write reaches GreyCat", || {
        fake.applying.load(Ordering::SeqCst) == 1
    });
    drop(leaving);
    let behind = {
        let url = bridge.url.clone();
        std::thread::spawn(move || {
            send(
                client::post(&format!("{url}/sparql"))
                    .set("Content-Type", "application/sparql-update")
                    .set("X-Forwarded-For", "10.31.0.2"),
                "INSERT DATA { GRAPH <urn:g:behind> { <urn:s> <urn:p> \"d\" } }",
            )
            .0
        })
    };
    until(
        "the next write waits for the end of the abandoned write",
        || gauge(&bridge, "bridge_writes_waiting") == 1,
    );
    assert_eq!((fake.applying.load(Ordering::SeqCst), applied()), (1, 2));
    fake.held.store(false, Ordering::SeqCst);
    assert_eq!(
        (behind.join().unwrap(), fake.most.load(Ordering::SeqCst)),
        (200, 1)
    );
    next(5);
    // 3. the compute process of the write is killed
    let long = long_write(&bridge.url, &fake);
    let children = Command::new("pgrep")
        .args(["-P", &bridge.child.id().to_string()])
        .output()
        .unwrap();
    let children: Vec<String> = String::from_utf8_lossy(&children.stdout)
        .split_whitespace()
        .map(str::to_owned)
        .collect();
    assert_eq!(children.len(), 1, "{children:?}");
    Command::new("kill")
        .args(["-KILL", &children[0]])
        .status()
        .unwrap();
    assert!(long.join().unwrap() >= 500);
    fake.held.store(false, Ordering::SeqCst);
    until(
        "the fake GreyCat finishes the write of the killed process",
        || fake.applying.load(Ordering::SeqCst) == 0,
    );
    next(applied() + 1);
    // 4. a 4xx response (unreadable update) and a 5xx response (GreyCat down)
    assert_eq!(
        update(&bridge.url, "/sparql", "INSERT DATA { unreadable").0,
        400
    );
    fake.failing.store(true, Ordering::SeqCst);
    assert!(insert(&bridge.url, "/sparql", "urn:g:failure") >= 500);
    fake.failing.store(false, Ordering::SeqCst);
    next(applied() + 1);
    // the write abandoned during the wait has its log line, like the other abandoned requests
    let (written, _) = log_of(bridge);
    // (the write abandoned during its handling ran to its end: its line says 200)
    let left: Vec<&str> = written
        .lines()
        .filter(|line| line.contains("\"status\":499"))
        .collect();
    assert!(
        left.len() == 1
            && left[0].contains("\"kind\":\"update\"")
            && left[0].contains("\"architecture\":\"oxigraph\""),
        "{left:?}"
    );
}

/// At the deadline of the request, the write is stopped and the lock released.
#[test]
fn the_lock_is_given_back_at_the_deadline_of_the_request() {
    let (greycat, fake) = fake();
    let bridge = start(&settings(
        &greycat,
        &[("BRIDGE_REQUEST_TIMEOUT_SECONDS", "2")],
    ));
    let long = long_write(&bridge.url, &fake);
    assert_eq!(long.join().unwrap(), 504);
    fake.held.store(false, Ordering::SeqCst);
    until("the fake GreyCat finishes the stopped write", || {
        fake.applying.load(Ordering::SeqCst) == 0
    });
    let before = fake.applied.load(Ordering::SeqCst);
    assert_eq!(insert(&bridge.url, "/sparql", "urn:g:next"), 200);
    assert_eq!(fake.applied.load(Ordering::SeqCst), before + 1);
}

/// A wait longer than `BRIDGE_WRITE_LOCK_WAIT_SECONDS` ends in 503 with `Retry-After`, and nothing is written. The same goes
/// for the wait for its client's turn, when its own previous write lasts.
#[test]
fn a_write_that_waits_too_long_gets_a_503_with_retry_after() {
    let (greycat, fake) = fake();
    let bridge = start(&settings(
        &greycat,
        &[
            ("BRIDGE_WRITE_LOCK_WAIT_SECONDS", "2"),
            ("BRIDGE_WRITE_LOCK_HOLD_MAX_SECONDS", "1"),
        ],
    ));
    let long = long_write(&bridge.url, &fake);
    let (status, retry, text, took) = send(
        client::post(&format!("{}/sparql", bridge.url))
            .set("Content-Type", "application/sparql-update")
            .set("X-Forwarded-For", "10.32.0.1"),
        INCREMENT,
    );
    assert_eq!((status, retry.as_deref()), (503, Some("1")), "{text}");
    assert!(
        text.contains("another write has been running for more than 2 s")
            && text.contains("BRIDGE_WRITE_LOCK_WAIT_SECONDS")
            && text.contains("Nothing was written")
            && took >= Duration::from_secs(2),
        "{text} {took:?}"
    );
    assert_eq!(
        (
            gauge(&bridge, "bridge_writes_refused_total"),
            gauge(&bridge, "bridge_writes_waiting"),
            fake.applied.load(Ordering::SeqCst)
        ),
        (1, 0, 0)
    );
    // the same client as the long write: it waits for its turn, then 503
    let (status, retry, text, took) = update(&bridge.url, "/sparql", INCREMENT);
    assert_eq!((status, retry.as_deref()), (503, Some("1")), "{text}");
    assert!(
        text.contains("another write from this client has been running for more than 2 s")
            && text.contains("Nothing was written")
            && took >= Duration::from_secs(2),
        "{text} {took:?}"
    );
    assert_eq!(
        (
            gauge(&bridge, "bridge_writes_refused_total"),
            gauge(&bridge, "bridge_writes_waiting"),
            fake.applied.load(Ordering::SeqCst)
        ),
        (2, 0, 0)
    );
    fake.held.store(false, Ordering::SeqCst);
    assert_eq!(long.join().unwrap(), 200);
    assert_eq!(insert(&bridge.url, "/sparql", "urn:g:next"), 200);
}

/// When `BRIDGE_QUEUE_MAX` writes are already waiting, the next one receives 503 at once. Large bodies waiting take no
/// more than half of the large-body places: beyond that, 503 at once as well.
#[test]
fn a_full_queue_refuses_at_once() {
    let (greycat, fake) = fake();
    let bridge = start(&settings(
        &greycat,
        &[
            ("BRIDGE_QUEUE_MAX", "3"),
            ("BRIDGE_CONCURRENT_REQUESTS", "2"),
        ],
    ));
    let long = long_write(&bridge.url, &fake);
    let big: String = (0..2000)
        .map(|n| format!("<urn:s{n}> <urn:p> \"a value long enough to make a large body\" .\n"))
        .collect();
    assert!(big.len() > 64 << 10);
    let deposit = |address: &str| {
        send(
            client::post(&format!("{}/store?graph=urn:g:large", bridge.url))
                .set("X-Forwarded-For", address)
                .set("Content-Type", "application/n-triples"),
            &big,
        )
    };
    let waiting = std::thread::scope(|scope| {
        // Two large uploads: the only waiting place for large bodies goes to the upload whose reading ends first
        // (src/listen.rs: the place is taken after the reading, on purpose), which is not always the first one sent.
        // The other one is refused at once.
        let mut uploads = vec![
            scope.spawn(|| deposit("10.0.0.1")),
            scope.spawn(|| deposit("10.0.0.2")),
        ];
        until("one of the two large uploads is answered", || {
            uploads.iter().any(|upload| upload.is_finished())
        });
        let answered = uploads
            .iter()
            .position(|upload| upload.is_finished())
            .unwrap();
        let (status, retry, text, _) = uploads.remove(answered).join().unwrap();
        let first = uploads.pop().unwrap();
        until("the other large upload waits for the lock", || {
            gauge(&bridge, "bridge_writes_waiting") == 1
        });
        assert_eq!((status, retry.as_deref()), (503, Some("1")), "{text}");
        assert!(
            text.contains("already waiting")
                && text.contains("BRIDGE_CONCURRENT_REQUESTS")
                && !text.contains("BRIDGE_QUEUE_MAX"),
            "{text}"
        );
        let url = &bridge.url;
        let small: Vec<_> = (0..2).map(|number| scope.spawn(move || send(client::post(&format!("{url}/sparql")).set("Content-Type", "application/sparql-update").set("X-Forwarded-For", &format!("10.0.1.{number}")), &format!("INSERT DATA {{ GRAPH <urn:g:small> {{ <urn:s> <urn:p> \"p{number}\" }} }}")).0)).collect();
        until("three writes wait for the lock", || {
            gauge(&bridge, "bridge_writes_waiting") == 3
        });
        // the queue is full: immediate refusal, while everyone is still waiting
        let (status, retry, text, _) = send(
            client::post(&format!("{}/sparql", bridge.url))
                .set("Content-Type", "application/sparql-update")
                .set("X-Forwarded-For", "10.0.2.1"),
            INCREMENT,
        );
        assert_eq!((status, retry.as_deref()), (503, Some("1")), "{text}");
        assert!(text.contains("BRIDGE_QUEUE_MAX"), "{text}");
        assert_eq!(
            (
                gauge(&bridge, "bridge_writes_waiting"),
                gauge(&bridge, "bridge_writes_refused_total"),
                fake.applying.load(Ordering::SeqCst)
            ),
            (3, 2, 1)
        );
        fake.held.store(false, Ordering::SeqCst);
        let mut statuses = vec![first.join().unwrap().0];
        statuses.extend(small.into_iter().map(|write| write.join().unwrap()));
        statuses
    });
    assert_eq!(long.join().unwrap(), 200);
    assert!(
        waiting
            .iter()
            .all(|status| matches!(status, 200 | 201 | 204)),
        "{waiting:?}"
    );
    assert_eq!(
        (
            fake.applied.load(Ordering::SeqCst),
            fake.most.load(Ordering::SeqCst)
        ),
        (4, 1)
    );
}

/// A request that has no right to write according to its headers does not take the lock: it receives its 401 or its
/// 403 while a write lasts, and a stream of these requests makes nobody wait. The per-client throttle also comes
/// before the wait.
#[test]
fn a_request_without_the_right_to_write_never_takes_the_lock() {
    let (greycat, fake) = fake();
    let basic = |user: &str| {
        format!(
            "Basic {}",
            base64_of(&format!("{user}:test-password-aaaaaaaaaaaaaaaaaaaaaa"))
        )
    };
    let bridge = start(&settings(
        &greycat,
        &[
            ("SPARQL_USER", "reader"),
            ("SPARQL_PASSWORD", "test-password-aaaaaaaaaaaaaaaaaaaaaa"),
            ("SPARQL_WRITE_USER", "writer"),
            (
                "SPARQL_WRITE_PASSWORD",
                "test-password-aaaaaaaaaaaaaaaaaaaaaa",
            ),
            ("BRIDGE_CLIENT_CONCURRENCY_LIMIT", "3"),
            ("BRIDGE_REFUSED_CREDENTIALS_PER_MINUTE", "0"),
        ],
    ));
    let write_as = |user: Option<&str>, address: &str| {
        let request = client::post(&format!("{}/sparql", bridge.url))
            .set("Content-Type", "application/sparql-update")
            .set("X-Forwarded-For", address);
        let request = match user {
            Some(user) => request.set("Authorization", &basic(user)),
            None => request,
        };
        send(request, INCREMENT).0
    };
    fake.set_counter(0);
    fake.held.store(true, Ordering::SeqCst);
    std::thread::scope(|scope| {
        let long = scope.spawn(|| write_as(Some("writer"), "10.0.0.1"));
        until("the long write reaches GreyCat", || {
            fake.applying.load(Ordering::SeqCst) == 1
        });
        // a stream of requests without the right: each gets its response while the write lasts, none waits
        for number in 0..40 {
            assert_eq!(write_as(Some("reader"), "10.0.0.2"), 403);
            assert_eq!(
                send(
                    client::put(&format!("{}/store?graph=urn:g:{number}", bridge.url))
                        .set("Authorization", &basic("reader"))
                        .set("Content-Type", "application/n-triples"),
                    "<urn:s> <urn:p> 1 .\n"
                )
                .0,
                403
            );
            assert_eq!(write_as(None, "10.0.0.3"), 401);
        }
        assert_eq!(
            (
                gauge(&bridge, "bridge_writes_waiting"),
                fake.applying.load(Ordering::SeqCst)
            ),
            (0, 1)
        );
        // the same account writes next: it waits only for the long write, its turn (an account has only one write at
        // a time), outside the lock's queue
        let victim = scope.spawn(|| write_as(Some("writer"), "10.0.0.4"));
        // the per-client throttle comes before the wait: the writing account is entitled to three requests in
        // progress, waiting included. It has one in GreyCat and two waiting for its turn: the next one receives 429
        // without waiting.
        let second = scope.spawn(|| write_as(Some("writer"), "10.0.0.4"));
        // (the long write, the two of the same account, and this request for the counters, counted among those received)
        until("the two writes of the same account are received", || {
            gauge(&bridge, "bridge_requests_open") == 4
        });
        // measured silence: for half a second, neither of the two enters the lock's queue
        std::thread::sleep(Duration::from_millis(500));
        assert_eq!(gauge(&bridge, "bridge_writes_waiting"), 0);
        assert_eq!(write_as(Some("writer"), "10.0.0.4"), 429);
        fake.held.store(false, Ordering::SeqCst);
        assert_eq!(
            (
                long.join().unwrap(),
                victim.join().unwrap(),
                second.join().unwrap()
            ),
            (200, 200, 200)
        );
    });
    assert_eq!(
        (
            fake.counter(),
            fake.applied.load(Ordering::SeqCst),
            fake.most.load(Ordering::SeqCst)
        ),
        (vec![3], 3, 1)
    );
    // the places under the throttle are given back: the victim writes again
    assert_eq!(write_as(Some("writer"), "10.0.0.4"), 200);
}

fn base64_of(text: &str) -> String {
    use base64::Engine;
    base64::engine::general_purpose::STANDARD.encode(text)
}

/// At shutdown, with a write in progress and writes waiting: the waits are refused cleanly (503, "the bridge is
/// shutting down"), nothing of them is written, and the bridge exits within its shutdown timeout.
#[test]
fn stopping_refuses_the_waiting_writes_and_leaves_within_its_delay() {
    let (greycat, fake) = fake();
    let bridge = start(&settings(
        &greycat,
        &[("BRIDGE_SHUTDOWN_GRACE_SECONDS", "2")],
    ));
    let long = long_write(&bridge.url, &fake);
    // (three clients: the writes of the same client wait for its turn, outside the lock's queue)
    let waiting: Vec<_> = (0..3)
        .map(|number| {
            let url = bridge.url.clone();
            std::thread::spawn(move || {
                send(
                    client::post(&format!("{url}/sparql"))
                        .set("Content-Type", "application/sparql-update")
                        .set("X-Forwarded-For", &format!("10.34.0.{number}")),
                    INCREMENT,
                )
            })
        })
        .collect();
    until("three writes wait for the lock", || {
        gauge(&bridge, "bridge_writes_waiting") == 3
    });
    let asked = Instant::now();
    let (written, code) = log_of(bridge);
    let took = asked.elapsed();
    for waiter in waiting {
        let (status, retry, text, _) = waiter.join().unwrap();
        assert_eq!(
            (status, retry.as_deref(), text.trim()),
            (503, Some("5"), "the bridge is shutting down")
        );
    }
    // the write in progress, which GreyCat does not finish, is cut at the shutdown timeout: the bridge logs it and exits
    assert!(took < Duration::from_secs(30), "{took:?}");
    assert_eq!(code, Some(1), "{written}");
    assert!(
        written.contains("shutdown requested: 4 requests in progress")
            && written.contains("request_cut"),
        "{written}"
    );
    assert_eq!(
        written
            .lines()
            .filter(|line| line.contains("\"status\":503"))
            .count(),
        3,
        "{written}"
    );
    assert_eq!(fake.applied.load(Ordering::SeqCst), 0);
    fake.held.store(false, Ordering::SeqCst);
    // (its client got no response: the bridge exited)
    assert!(long.join().is_err());
}

/// The replay: GreyCat refuses the write of an update of the embedded Oxigraph architecture because a write of the
/// GreyCat-native architecture conflicted with it, and changed what the update had read. The bridge redoes the whole
/// update, read included: the counter equals the value written by the GreyCat-native architecture plus one. Sending
/// the already computed changes again (remove 0, put 1) would leave the counter with two values, 10 and 1.
#[test]
fn an_update_in_conflict_with_a_greycat_native_write_is_computed_again() {
    let (greycat, fake) = fake();
    fake.set_counter(0);
    fake.conflicts.store(2, Ordering::SeqCst);
    let bridge = start(&settings(&greycat, &[]));
    let (status, _, text, _) = update(&bridge.url, "/sparql", INCREMENT);
    assert_eq!(status, 200, "{text}");
    assert_eq!(
        (
            fake.counter(),
            fake.applied.load(Ordering::SeqCst),
            gauge(&bridge, "bridge_writes_replayed_total")
        ),
        (vec![21], 1, 2)
    );
    // an update that no longer finds anything to write after a conflict ends without writing
    fake.conflicts.store(1, Ordering::SeqCst);
    let moved = "DELETE { <urn:c> <urn:n> ?v } INSERT { <urn:c> <urn:n> 0 } WHERE { <urn:c> <urn:n> ?v FILTER(?v = 21) }";
    assert_eq!(update(&bridge.url, "/sparql", moved).0, 200);
    assert_eq!(
        (fake.counter(), fake.applied.load(Ordering::SeqCst)),
        (vec![31], 1)
    );
}

/// A single bridge: on Clever Cloud, `INSTANCE_NUMBER` is 0 for the first instance of a deployment. Any other instance
/// refuses to start, and says why. Without this variable, or at 0, the bridge starts.
///
/// The refusal comes before listening. A probe of the port afterwards would be unreliable: a port drawn then released
/// can be taken by another process on the machine in the meantime, and the probe would find that server and fail
/// without any fault in the bridge. The test holds the port during the whole launch (nobody else can take it), and
/// reads what the bridge said: neither "listening on" nor "cannot listen". A
/// bridge that got past the refusal would try to listen on this held port, and would log the failure.
#[test]
fn a_bridge_that_is_not_the_first_instance_refuses_to_start() {
    for number in ["1", "2", "first"] {
        let held = TcpListener::bind("127.0.0.1:0").unwrap();
        refused_before_listening(number, &held);
    }
    let bridge = start(&[("INSTANCE_NUMBER", "0")]);
    assert_eq!(
        client::get(&format!("{}/", bridge.url))
            .call()
            .unwrap()
            .status(),
        200
    );
}

/// Starts a bridge with instance number `number` on the port that `held` holds, and checks that it refuses before
/// listening.
fn refused_before_listening(number: &str, held: &TcpListener) {
    let port = held.local_addr().unwrap().port();
    let output = Command::new(env!("CARGO_BIN_EXE_oxigraph-bridge"))
        .env_clear()
        .env("GREYCAT_URL", "http://127.0.0.1:9")
        .env("PORT", port.to_string())
        .env("INSTANCE_NUMBER", number)
        .stdin(Stdio::null())
        .output()
        .unwrap();
    let (said, written) = (
        String::from_utf8_lossy(&output.stderr),
        String::from_utf8_lossy(&output.stdout),
    );
    assert_eq!(output.status.code(), Some(2), "{number}: {said}");
    assert!(
        said.contains("INSTANCE_NUMBER") && said.contains("a single instance"),
        "{said}"
    );
    assert!(
        !said.contains("cannot listen") && !written.contains("listening on"),
        "{number}: the bridge tried to listen: {said} {written}"
    );
    // and nobody came to the held port
    held.set_nonblocking(true).unwrap();
    assert!(
        held.accept()
            .is_err_and(|e| e.kind() == std::io::ErrorKind::WouldBlock),
        "{number}: a connection arrived"
    );
}

/// The race that a probe of the port would lose, replayed for certain: another process takes the port at the moment
/// the test releases it (here, a thread that takes it back at once and keeps it). A probe of the port after the
/// launch would find that server and fail. This check probes no shared port: it passes whatever the thief does.
#[test]
fn the_refusal_is_checked_even_when_another_process_takes_the_port() {
    let port = TcpListener::bind("127.0.0.1:0")
        .unwrap()
        .local_addr()
        .unwrap()
        .port();
    let (taken, thief) = std::sync::mpsc::channel();
    std::thread::spawn(move || {
        let stolen = TcpListener::bind(("127.0.0.1", port)).unwrap();
        taken.send(()).unwrap();
        for stream in stolen.incoming() {
            drop(stream);
        }
    });
    thief.recv().unwrap();
    // a probe finds the thief: it would fail the test without any fault in the bridge
    assert!(
        std::net::TcpStream::connect(("127.0.0.1", port)).is_ok(),
        "the race is not replayed"
    );
    let held = TcpListener::bind("127.0.0.1:0").unwrap();
    refused_before_listening("1", &held);
}

/// A raw request on a connection that the bridge closes after its response. `kinds`: the `Content-Type` headers.
fn raw(
    method: &str,
    target: &str,
    kinds: &[&[u8]],
    body: &[u8],
    chunked: bool,
    address: &str,
) -> Vec<u8> {
    let mut sent = format!("{method} {target} HTTP/1.1\r\nHost: x\r\nConnection: close\r\nX-Forwarded-For: {address}\r\n").into_bytes();
    for kind in kinds {
        sent.extend([b"Content-Type: ".as_slice(), kind, b"\r\n"].concat());
    }
    let framed = if chunked {
        format!("Transfer-Encoding: chunked\r\n\r\n{:x}\r\n", body.len())
    } else {
        format!("Content-Length: {}\r\n\r\n", body.len())
    };
    sent.extend(
        [
            framed.as_bytes(),
            body,
            if chunked {
                b"\r\n0\r\n\r\n".as_slice()
            } else {
                b""
            },
        ]
        .concat(),
    );
    sent
}

/// The status of the response to a raw request: 0 if the bridge answered nothing.
fn status_of(bridge: &Bridge, sent: &[u8]) -> u16 {
    answer_of(&mut open(bridge, sent), patience())
        .split(' ')
        .nth(1)
        .and_then(|status| status.parse().ok())
        .unwrap_or(0)
}

/// The lock reads the content type after removing the Unicode whitespace that the protocol removes. Without this,
/// `Content-Type: <C2 A0>application/sparql-update` would pass without the lock, and concurrent updates would lose
/// writes. 62 forms are replayed, each while a write holds the lock: no write of the embedded Oxigraph architecture
/// reaches GreyCat without having waited.
#[test]
fn no_form_of_an_embedded_write_goes_without_the_lock() {
    let (greycat, fake) = fake();
    let bridge = start(&settings(
        &greycat,
        &[("BRIDGE_PUBLIC_URL", "http://bridge.test/sparql")],
    ));
    const UPDATE: &[u8] = b"application/sparql-update";
    const FORM: &[u8] = b"application/x-www-form-urlencoded";
    const TURTLE: &[u8] = b"text/turtle";
    let spaced = |space: &str, kind: &[u8]| [space.as_bytes(), kind].concat();
    let (mut waited, mut together) = (0, Vec::new());
    for number in 0..62 {
        let insert = format!("INSERT DATA {{ <urn:a> <urn:p> {number} }}");
        let encoded: String = form_urlencoded::byte_serialize(insert.as_bytes()).collect();
        let (insert, turtle, quads) = (
            insert.as_bytes(),
            format!("<urn:a> <urn:p> {number} .\n"),
            format!("<urn:a> <urn:p> \"{number}\" <urn:g> .\n"),
        );
        let (turtle, quads) = (turtle.as_bytes(), quads.as_bytes());
        let form = |named: &str| format!("{named}{encoded}").into_bytes();
        let sparql =
            |kinds: &[&[u8]], body: &[u8]| raw("POST", "/sparql", kinds, body, false, "10.11.0.2");
        let store = |method: &str, target: &str, kind: &[u8], body: &[u8]| {
            raw(method, target, &[kind], body, false, "10.11.0.2")
        };
        let sent = match number {
            0 => sparql(&[UPDATE], insert),
            1 => sparql(&[b"application/sparql-update; charset=utf-8"], insert),
            2 => sparql(&[b"APPLICATION/SPARQL-UPDATE"], insert),
            3 => sparql(&[b"\t  application/sparql-update"], insert),
            4 => sparql(&[&spaced("\u{a0}", UPDATE)], insert),
            5 => sparql(&[&spaced("\u{85}", UPDATE)], insert),
            6 => sparql(&[&spaced("\u{2003}", UPDATE)], insert),
            7 => sparql(&[&spaced("\u{3000}", UPDATE)], insert),
            8 => raw("POST", "/sparql", &[UPDATE], insert, true, "10.11.0.2"),
            9 => sparql(&[b"text/plain", UPDATE], insert),
            10 => sparql(&[UPDATE, b"text/plain"], insert),
            11 => sparql(&[b"application/sparql-query", UPDATE], insert),
            12 => sparql(&[FORM], &form("update=")),
            13 => sparql(&[FORM], &form("a=1&b=2&using-graph-uri=urn%3Ag&update=")),
            14 => sparql(&[FORM], &form("%75pdate=")),
            15 => sparql(&[FORM], &form("%75%70%64%61%74%65=")),
            16 => sparql(&[FORM], &form("UPDATE=")),
            17 => sparql(&[FORM], &form("+update=")),
            18 => sparql(&[FORM], &form("x=1;update=")),
            19 => sparql(&[FORM], &form("&&=&update=")),
            20 => sparql(
                &[b"application/x-www-form-urlencoded; charset=UTF-8"],
                &form("update="),
            ),
            21 => sparql(&[b"Application/X-WWW-Form-Urlencoded"], &form("update=")),
            22 => sparql(&[&spaced("\u{a0}", FORM)], &form("update=")),
            23 => raw(
                "POST",
                "/sparql",
                &[FORM],
                &form("update="),
                true,
                "10.11.0.2",
            ),
            24 => sparql(&[FORM], &form("update&update=")),
            25 => store("POST", &format!("/sparql?update={encoded}"), FORM, b""),
            26 => store(
                "POST",
                &format!("/sparql?x=1&%75pdate={encoded}"),
                FORM,
                b"",
            ),
            27 => store(
                "POST",
                &format!("/sparql?update={encoded}"),
                &spaced("\u{a0}", FORM),
                b"",
            ),
            28 => raw(
                "POST",
                &format!("/sparql?update={encoded}"),
                &[],
                b"",
                false,
                "10.11.0.2",
            ),
            29 => raw(
                "GET",
                &format!("/sparql?update={encoded}"),
                &[],
                b"",
                false,
                "10.11.0.2",
            ),
            30 => store("POST", "http://x/sparql", UPDATE, insert),
            31 => store("POST", "/sparql/", UPDATE, insert),
            32 => store("POST", "//sparql", UPDATE, insert),
            33 => store("POST", "/SPARQL", UPDATE, insert),
            34 => store("POST", "/%73parql", UPDATE, insert),
            35 => store("post", "/sparql", UPDATE, insert),
            36 => store("PUT", "/sparql", UPDATE, insert),
            37 => store("PATCH", "/sparql", UPDATE, insert),
            38 => [
                &sparql(&[UPDATE], insert)[..23],
                b"X-HTTP-Method-Override: GET\r\n",
                &sparql(&[UPDATE], insert)[23..],
            ]
            .concat(),
            39 => store("PUT", "/store?graph=urn%3Ag", TURTLE, turtle),
            40 => raw(
                "PUT",
                "/store?graph=urn%3Ag",
                &[TURTLE],
                turtle,
                true,
                "10.11.0.2",
            ),
            41 => store("POST", "/store?graph=urn%3Ag", TURTLE, turtle),
            42 => store("PUT", "/store?default", TURTLE, turtle),
            43 => store("POST", "/store?default", TURTLE, turtle),
            44 => store("PUT", "/store/name", TURTLE, turtle),
            45 => store("POST", "/store", b"application/n-quads", quads),
            46 => store("POST", "/store", TURTLE, turtle),
            47 => store(
                "POST",
                "/store?graph=urn%3Ag",
                b"multipart/form-data; boundary=f",
                &[
                    b"--f\r\nContent-Type: text/turtle\r\n\r\n",
                    turtle,
                    b"\r\n--f--",
                ]
                .concat(),
            ),
            48 => store(
                "POST",
                "/store?graph=urn%3Ag",
                &spaced("\u{a0}", TURTLE),
                turtle,
            ),
            49 => raw(
                "DELETE",
                "/store?graph=urn%3Ag",
                &[],
                b"",
                false,
                "10.11.0.2",
            ),
            50 => raw("DELETE", "/store/name", &[], b"", false, "10.11.0.2"),
            51 => raw("DELETE", "/store?default", &[], b"", false, "10.11.0.2"),
            52 => store("PATCH", "/store?default", TURTLE, turtle),
            53 => store("put", "/store?default", TURTLE, turtle),
            54 => store("PUT", "/store/", TURTLE, turtle),
            55 => store("PUT", "/storex?default", TURTLE, turtle),
            56 => store("PUT", "/store%3Fdefault", TURTLE, turtle),
            57 => store("PUT", "/store;x?default", TURTLE, turtle),
            58 => raw("HEAD", "/store?default", &[], b"", false, "10.11.0.2"),
            // the GreyCat-native architecture is outside the lock, by decision: its uploads through `/greycat/store`
            // go through `apply`
            59 => store("POST", "/greycat/sparql", UPDATE, insert),
            60 => store("PUT", "/greycat/store?graph=urn%3Ag", TURTLE, turtle),
            _ => store("POST", "/greycat/store", b"application/n-quads", quads),
        };
        let long = long_write(&bridge.url, &fake);
        std::thread::scope(|scope| {
            let form = scope.spawn(|| status_of(&bridge, &sent));
            until(
                "the form answered, waits for the lock, or writes without it",
                || {
                    form.is_finished()
                        || gauge(&bridge, "bridge_writes_waiting") == 1
                        || fake.applying.load(Ordering::SeqCst) == 2
                },
            );
            waited += gauge(&bridge, "bridge_writes_waiting");
            if fake.applying.load(Ordering::SeqCst) == 2 {
                together.push(number);
            }
            fake.held.store(false, Ordering::SeqCst);
            assert_ne!(form.join().unwrap(), 0, "form {number} without a response");
        });
        assert_eq!(long.join().unwrap(), 200);
        until("GreyCat has finished", || {
            fake.applying.load(Ordering::SeqCst) == 0
        });
    }
    assert_eq!(
        together,
        [60, 61],
        "forms that reached GreyCat while another write held the lock"
    );
    assert!(waited >= 45, "only {waited} forms waited for the lock");
}

/// A random draw without a library: the seed is printed if the test fails, `WRITE_LOCK_SEED` replays it.
struct Dice(u64);

impl Dice {
    fn roll(&mut self, sides: usize) -> usize {
        self.0 ^= self.0 << 13;
        self.0 ^= self.0 >> 7;
        self.0 ^= self.0 << 17;
        (self.0 >> 11) as usize % sides
    }

    fn of<T: Copy>(&mut self, among: &[T]) -> T {
        among[self.roll(among.len())]
    }
}

/// The lock's invariant, at random: four clients send requests of the embedded Oxigraph architecture with randomly
/// drawn headers and bodies (methods, addresses, ASCII and Unicode whitespace around the type, case, two types, a body
/// that does not match its type, chunks). Whatever they send, if GreyCat receives a write, the lock was held: the fake
/// GreyCat, which notes the start and the end of each write, never sees two at a time. One round in five is an
/// ordinary write, so that writes overlap whatever the draw.
#[test]
fn whatever_is_sent_greycat_never_sees_two_embedded_writes_together() {
    let (greycat, fake) = fake();
    *fake.apply_time.lock().unwrap() = Duration::from_millis(10);
    let bridge = start(&settings(
        &greycat,
        &[("BRIDGE_PUBLIC_URL", "http://bridge.test/sparql")],
    ));
    let seed = std::env::var("WRITE_LOCK_SEED")
        .ok()
        .and_then(|seed| seed.parse().ok())
        .unwrap_or_else(|| {
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos() as u64
                | 1
        });
    let answered: usize = std::thread::scope(|scope| {
        let clients: Vec<_> = (0..4u64)
            .map(|client| {
                let bridge = &bridge;
                scope.spawn(move || {
                    let mut dice = Dice(seed.wrapping_mul(client * 2 + 3) | 1);
                    (0..100)
                        .filter(|round| {
                            let number = client * 1000 + round;
                            let insert = format!("INSERT DATA {{ <urn:a> <urn:p> {number} }}");
                            let encoded: String =
                                form_urlencoded::byte_serialize(insert.as_bytes()).collect();
                            let method = dice.of(&[
                                "POST", "POST", "POST", "POST", "POST", "POST", "PUT", "PUT",
                                "DELETE", "PATCH", "GET", "HEAD", "post",
                            ]);
                            let target = match dice.roll(12) {
                                0..=5 => "/sparql".to_owned(),
                                6 => format!("/sparql?update={encoded}"),
                                7 => format!("/sparql?x=1&%75pdate={encoded}"),
                                8 => format!("/store?graph=urn:g:{}", number % 3),
                                9 => dice
                                    .of(&["/store?default", "/store", "/store/name"])
                                    .to_owned(),
                                10 => "/sparql?query=ASK%7B%7D".to_owned(),
                                _ => dice.of(&["/sparql/", "/storex", "//sparql"]).to_owned(),
                            };
                            let kind = dice.of(&[
                                "application/sparql-update",
                                "application/sparql-update",
                                "application/sparql-update",
                                "application/x-www-form-urlencoded",
                                "application/x-www-form-urlencoded",
                                "application/sparql-query",
                                "text/turtle",
                                "application/n-quads",
                                "text/plain",
                            ]);
                            // three times in four the body matches its type, otherwise it is drawn separately
                            let fitting = match kind {
                                "application/sparql-update" => 0,
                                "application/x-www-form-urlencoded" => 1 + dice.roll(2),
                                "text/turtle" => 5,
                                "application/n-quads" => 6,
                                _ => 3,
                            };
                            let body = match if dice.roll(4) > 0 {
                                fitting
                            } else {
                                dice.roll(9)
                            } {
                                0 => insert.clone(),
                                1 => format!("update={encoded}"),
                                2 => format!("x=1&%75pdate={encoded}"),
                                3 => "ASK {}".to_owned(),
                                4 => format!("query=ASK%7B%7D&update={encoded}"),
                                5 => format!("<urn:a> <urn:p> {number} .\n"),
                                6 => format!("<urn:a> <urn:p> \"{number}\" <urn:g> .\n"),
                                7 => "query=ASK%7B%7D".to_owned(),
                                _ => String::new(),
                            };
                            let before = dice.of(&[
                                "",
                                "",
                                "",
                                " ",
                                "\t ",
                                "\u{a0}",
                                "\u{a0}",
                                "\u{85}",
                                "\u{2003}",
                                "\u{3000}",
                                "\u{a0} \u{2003}",
                                "\u{feff}",
                                "\u{200b}",
                            ]);
                            let after = dice.of(&[
                                "",
                                "",
                                "",
                                "; charset=utf-8",
                                " ",
                                "\u{a0}",
                                ";",
                                "\u{2003}; x=y",
                                " ;\u{a0}",
                            ]);
                            let cased = if dice.roll(4) == 0 {
                                kind.to_ascii_uppercase()
                            } else {
                                kind.to_owned()
                            };
                            let first = format!("{before}{cased}{after}");
                            let mut kinds: Vec<&[u8]> = vec![first.as_bytes()];
                            match dice.roll(10) {
                                0 => kinds.push(b"text/plain"),
                                1 => kinds.insert(0, b"application/sparql-query"),
                                2 => kinds.clear(),
                                _ => {}
                            }
                            let chunked = dice.roll(4) == 0;
                            // one round in five, an ordinary write: the number of writes that reach GreyCat does not
                            // depend on the draw (a seed can draw 19 writes, under the bound of 20)
                            let sent = if round % 5 == 0 {
                                raw(
                                    "POST",
                                    "/sparql",
                                    &[b"application/sparql-update"],
                                    insert.as_bytes(),
                                    chunked,
                                    &format!("10.12.0.{client}"),
                                )
                            } else {
                                raw(
                                    method,
                                    &target,
                                    &kinds,
                                    body.as_bytes(),
                                    chunked,
                                    &format!("10.12.0.{client}"),
                                )
                            };
                            status_of(bridge, &sent) != 0
                        })
                        .count()
                })
            })
            .collect();
        clients
            .into_iter()
            .map(|client| client.join().unwrap())
            .sum()
    });
    let (most, applied) = (
        fake.most.load(Ordering::SeqCst),
        fake.applied.load(Ordering::SeqCst),
    );
    assert_eq!(
        most, 1,
        "two writes of the embedded Oxigraph architecture in progress at a time in GreyCat (WRITE_LOCK_SEED={seed})"
    );
    // the 80 ordinary writes (twenty per client) all arrive, plus those of the draw
    assert!(
        answered == 400 && applied >= 80,
        "{answered} responses, {applied} writes (WRITE_LOCK_SEED={seed})"
    );
    assert_eq!(gauge(&bridge, "bridge_writes_waiting"), 0);
}

/// A body without an announced length does not count as a large body if it is small: its size is known once read.
/// Eight chunked updates of 40 bytes all wait for the lock, without 503, and pass.
#[test]
fn small_chunked_writes_wait_for_the_lock_like_the_others() {
    let (greycat, fake) = fake();
    let bridge = start(&settings(&greycat, &[]));
    let long = long_write(&bridge.url, &fake);
    let statuses: Vec<u16> = std::thread::scope(|scope| {
        let writes: Vec<_> = (0..8)
            .map(|number| {
                let bridge = &bridge;
                scope.spawn(move || {
                    status_of(
                        bridge,
                        &raw(
                            "POST",
                            "/sparql",
                            &[b"application/sparql-update"],
                            format!("INSERT DATA {{ <urn:m> <urn:p> {number} }}").as_bytes(),
                            true,
                            &format!("10.13.0.{number}"),
                        ),
                    )
                })
            })
            .collect();
        until("the eight writes have answered or are waiting", || {
            writes.iter().filter(|write| write.is_finished()).count() as u64
                + gauge(&bridge, "bridge_writes_waiting")
                == 8
        });
        assert_eq!(gauge(&bridge, "bridge_writes_waiting"), 8);
        fake.held.store(false, Ordering::SeqCst);
        writes
            .into_iter()
            .map(|write| write.join().unwrap())
            .collect()
    });
    assert_eq!((long.join().unwrap(), statuses), (200, vec![200; 8]));
    assert_eq!(
        (
            fake.most.load(Ordering::SeqCst),
            gauge(&bridge, "bridge_writes_refused_total")
        ),
        (1, 0)
    );
}

/// A write refused by the lock (503) gives back its unit of rate per minute: nothing was processed. A client that
/// retries every second, as `Retry-After` tells it, therefore does not receive 429 because of these refusals, nor
/// once the lock is free.
#[test]
fn a_write_refused_by_the_lock_gives_its_rate_unit_back() {
    let (greycat, fake) = fake();
    let bridge = start(&settings(
        &greycat,
        &[
            ("BRIDGE_CLIENT_REQUESTS_PER_MINUTE", "3"),
            ("BRIDGE_WRITE_LOCK_WAIT_SECONDS", "0"),
        ],
    ));
    let long = long_write(&bridge.url, &fake);
    let victim = || {
        send(
            client::post(&format!("{}/sparql", bridge.url))
                .set("Content-Type", "application/sparql-update")
                .set("X-Forwarded-For", "10.14.0.1"),
            "INSERT DATA { <urn:v> <urn:p> 1 }",
        )
        .0
    };
    assert_eq!((0..8).map(|_| victim()).collect::<Vec<_>>(), vec![503; 8]);
    fake.held.store(false, Ordering::SeqCst);
    assert_eq!((long.join().unwrap(), victim()), (200, 200));
    // the rate still counts what is processed: three per minute
    assert_eq!((victim(), victim(), victim()), (200, 200, 429));
}

/// A client that leaves while its write waits for the lock gets its body back on its write volume quota: nothing
/// was sent to GreyCat. With a quota of 1 MiB, sixteen writes abandoned during the wait (64 KiB each, the floor)
/// would otherwise use the whole minute, and the client's next write would get 429.
#[test]
fn a_write_abandoned_while_waiting_for_the_lock_gives_its_body_back_to_the_quota() {
    let (greycat, fake) = fake();
    let bridge = start(&settings(&greycat, &[("BRIDGE_WRITE_MIB_PER_MINUTE", "1")]));
    let long = long_write(&bridge.url, &fake);
    for abandoned in 0..16 {
        let leaving = open(&bridge, &raw_update("urn:g:abandoned"));
        until("the write waits for the lock", || {
            gauge(&bridge, "bridge_writes_waiting") == 1
        });
        drop(leaving);
        until(
            &format!("abandoned wait {abandoned} is no longer counted"),
            || gauge(&bridge, "bridge_writes_waiting") == 0,
        );
    }
    fake.held.store(false, Ordering::SeqCst);
    assert_eq!(long.join().unwrap(), 200);
    let (status, _, said, _) = send(
        client::post(&format!("{}/sparql", bridge.url))
            .set("Content-Type", "application/sparql-update")
            .set("X-Forwarded-For", "10.31.0.1"),
        "INSERT DATA { GRAPH <urn:g:after> { <urn:s> <urn:p> \"kept\" } }",
    );
    assert_eq!(status, 200, "{said}");
}

/// `PUT` empties the graph even if it did not exist when read. Otherwise, through `/greycat/store`, outside the lock,
/// four simultaneous `PUT` on a new graph would all read "absent", and the four documents would add up. This fake
/// GreyCat always says that no graph exists, like a read made before the other's write: the second document replaces
/// the first, through both architectures.
#[test]
fn a_put_replaces_the_graph_even_if_it_did_not_exist_when_read() {
    let (greycat, fake) = fake();
    let bridge = start(&settings(&greycat, &[]));
    for (by, graph) in [("/greycat/store", "urn:g:new2"), ("/store", "urn:g:new1")] {
        for document in ["first", "second"] {
            let put = client::put(&format!("{}{by}?graph={graph}", bridge.url))
                .set("Content-Type", "application/n-triples");
            assert_eq!(
                send(
                    put,
                    &format!("<urn:s:{document}> <urn:p> \"{document}\" .\n")
                )
                .0,
                201,
                "{by}"
            );
        }
        let kept: Vec<String> = fake
            .triples
            .lock()
            .unwrap()
            .iter()
            .filter(|triple| triple[0] == format!("<{graph}>"))
            .map(|triple| triple[1].clone())
            .collect();
        assert_eq!(kept, ["<urn:s:second>"], "{by}");
    }
}

/// Runs `oxigraph-bridge token …` and returns what it prints. The keys and the tokens live only in memory.
fn token_command(arguments: &[&str], environment: &[(&str, &str)]) -> String {
    let mut command = Command::new(env!("CARGO_BIN_EXE_oxigraph-bridge"));
    command.env_clear().arg("token").args(arguments);
    for (name, value) in environment {
        command.env(name, value);
    }
    let output = command.output().unwrap();
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    String::from_utf8(output.stdout).unwrap()
}

/// A pair of issuer keys (private, public), and the means to issue a token: its right, then its rules.
fn issuer() -> (String, impl Fn(&str, &[&str]) -> String) {
    let printed = token_command(&["keys"], &[]);
    let value = |name: &str| {
        printed
            .lines()
            .find_map(|line| line.strip_prefix(name))
            .unwrap()
            .to_owned()
    };
    let (private, public) = (
        value("BRIDGE_BISCUIT_PRIVATE_KEY="),
        value("BRIDGE_BISCUIT_PUBLIC_KEY="),
    );
    let issue = move |right: &str, rules: &[&str]| {
        let mut arguments = vec!["issue", "--user", "eve", "--right", right];
        for rule in rules {
            arguments.extend(["--rule", rule]);
        }
        format!(
            "Bearer {}",
            token_command(&arguments, &[("BRIDGE_BISCUIT_PRIVATE_KEY", &private)]).trim()
        )
    };
    (public, issue)
}

/// A write request presented with a read-only token is judged before the write lock. It does not take the lock, its
/// document is not read, and its refusal counts against its address. Otherwise, a large document read and parsed
/// under the lock would hold it for minutes. A write token waits for its turn.
#[test]
fn a_token_that_never_writes_does_not_take_the_lock_and_its_document_is_not_read() {
    let (greycat, fake) = fake();
    let (public, issue) = issuer();
    let (reader, writer) = (issue("read", &[]), issue("write", &[]));
    let bridge = start(&settings(
        &greycat,
        &[
            ("BRIDGE_BISCUIT_PUBLIC_KEY", &public),
            ("SPARQL_USER", "tester"),
            ("SPARQL_PASSWORD", "test-password-aaaaaaaaaaaaaaaaaaaaaa"),
            ("BRIDGE_WRITE_LOCK_WAIT_SECONDS", "0"),
            ("BRIDGE_REFUSED_CREDENTIALS_PER_MINUTE", "5"),
        ],
    ));
    let long = long_write(&bridge.url, &fake);
    let update = |token: &str, address: &str| {
        send(
            client::post(&format!("{}/sparql", bridge.url))
                .set("Content-Type", "application/sparql-update")
                .set("Authorization", token)
                .set("X-Forwarded-For", address),
            "INSERT DATA { <urn:s> <urn:p> 1 }",
        )
        .0
    };
    // the lock is taken by the long write: a write token is refused by the lock, a read token by its right
    assert_eq!(
        (update(&writer, "10.20.0.1"), update(&reader, "10.20.0.2")),
        (503, 403)
    );
    assert_eq!(
        send(
            client::delete(&format!("{}/store?graph=urn:g:x", bridge.url))
                .set("Authorization", &reader)
                .set("X-Forwarded-For", "10.20.0.2"),
            ""
        )
        .0,
        403
    );
    // a document of 40 MiB announced, of which nothing is sent: the refusal comes without the body being read
    let announced = |address: &str| {
        let head = format!(
            "PUT /store?graph=urn:g:x HTTP/1.1\r\nHost: x\r\nX-Forwarded-For: {address}\r\nAuthorization: {reader}\r\nContent-Type: application/n-triples\r\nContent-Length: {}\r\n\r\n",
            40 << 20
        );
        answer_of(&mut open(&bridge, head.as_bytes()), Duration::from_secs(10))
    };
    let refused = announced("10.20.0.2");
    assert!(
        refused.starts_with("HTTP/1.1 403")
            && refused.contains("this token does not allow this request"),
        "{refused}"
    );
    assert_eq!(
        (
            gauge(&bridge, "bridge_writes_waiting"),
            fake.applying.load(Ordering::SeqCst)
        ),
        (0, 1)
    );
    // these refusals count against the address: after five within the minute, it receives 429 without anything read
    let statuses: Vec<String> = (0..4)
        .map(|_| announced("10.20.0.2").chars().skip(9).take(3).collect())
        .collect();
    assert_eq!(statuses, ["403", "403", "429", "429"]);
    fake.held.store(false, Ordering::SeqCst);
    assert_eq!(
        (long.join().unwrap(), update(&writer, "10.20.0.1")),
        (200, 200)
    );
}

/// A launch of a compute process refused by the system (too many processes, out of memory, as on a loaded machine) is
/// a passing saturation, not an internal error: 503 with
/// `Retry-After`, nothing is written, and the bridge serves afterwards. The test setting `BRIDGE_TEST_LAUNCH_REFUSALS`
/// makes the first launches fail as the system would (`EAGAIN`): the computation of an update and of an upload
/// (`/sparql`, `/store`), then the process that reads a token. (A write of the GreyCat-native architecture without a
/// token goes to GreyCat without a compute process.)
#[test]
fn a_launch_refused_by_the_system_is_a_503_that_writes_nothing() {
    let (greycat, fake) = fake();
    let (public, issue) = issuer();
    let writer = issue("write", &[]);
    let bridge = start(&settings(
        &greycat,
        &[
            ("BRIDGE_BISCUIT_PUBLIC_KEY", &public),
            ("SPARQL_USER", "tester"),
            ("SPARQL_PASSWORD", "test-password-aaaaaaaaaaaaaaaaaaaaaa"),
            ("BRIDGE_TEST_LAUNCH_REFUSALS", "3"),
        ],
    ));
    let by_token = || {
        send(
            client::post(&format!("{}/sparql", bridge.url))
                .set("Content-Type", "application/sparql-update")
                .set("Authorization", &writer),
            "INSERT DATA { <urn:s:token> <urn:p> 1 }",
        )
    };
    let deposit = || {
        send(
            client::post(&format!("{}/store?graph=urn:g:upload", bridge.url))
                .set("Content-Type", "application/n-triples")
                .set("Authorization", ACCOUNT),
            "<urn:s:two> <urn:p> \"v\" .\n",
        )
    };
    let refused = [
        (
            "account, /sparql",
            update(
                &bridge.url,
                "/sparql",
                "INSERT DATA { <urn:s:one> <urn:p> 1 }",
            ),
        ),
        ("account, /store", deposit()),
        ("token, /sparql", by_token()),
    ];
    for (who, (status, retry, text, _)) in &refused {
        assert_eq!(
            (*status, retry.as_deref()),
            (503, Some("1")),
            "{who}: {text}"
        );
        assert!(
            text.contains("saturated")
                && text.contains("Come back in a moment")
                && text.to_lowercase().contains("nothing was written"),
            "{who}: {text}"
        );
        // the system's reason stays in the log
        assert!(
            !text.contains("launch impossible") && !text.contains("os error"),
            "{who}: {text}"
        );
    }
    // nothing reached GreyCat
    assert_eq!(
        (
            fake.applied.load(Ordering::SeqCst),
            fake.updated.load(Ordering::SeqCst)
        ),
        (0, 0)
    );
    let counters = client::get(&format!("{}/metrics", bridge.url))
        .call()
        .unwrap()
        .into_string()
        .unwrap();
    let saturated: u64 = counters
        .lines()
        .filter(|line| {
            line.starts_with("bridge_requests_total{") && line.contains("status=\"503\"")
        })
        .map(|line| line.rsplit(' ').next().unwrap().parse::<u64>().unwrap())
        .sum();
    assert_eq!(saturated, 3, "{counters}");
    // the bridge serves afterwards, by the same ways
    assert_eq!(
        update(
            &bridge.url,
            "/sparql",
            "INSERT DATA { <urn:s:one> <urn:p> 1 }"
        )
        .0,
        200
    );
    assert!(matches!(deposit().0, 200 | 201 | 204));
    assert_eq!(by_token().0, 200);
    assert_eq!(
        (
            fake.applied.load(Ordering::SeqCst),
            fake.updated.load(Ordering::SeqCst)
        ),
        (3, 0)
    );
}

/// A read-only token does not take the waiting places of large bodies (half of the worker threads, four by default).
/// Six updates of 100 KiB presented with such a token do not wait for the lock: they are refused by their right, and a
/// write with a large body waits for its turn.
#[test]
fn big_bodies_of_a_token_that_never_writes_do_not_take_the_waiting_places() {
    let (greycat, fake) = fake();
    let (public, issue) = issuer();
    let reader = issue("read", &[]);
    let bridge = start(&settings(
        &greycat,
        &[
            ("BRIDGE_BISCUIT_PUBLIC_KEY", &public),
            ("SPARQL_USER", "tester"),
            ("SPARQL_PASSWORD", "test-password-aaaaaaaaaaaaaaaaaaaaaa"),
        ],
    ));
    let long = long_write(&bridge.url, &fake);
    let padded = format!(
        "update=INSERT+DATA+%7B+%3Curn%3As%3E+%3Curn%3Ap%3E+1+%7D&padding={}",
        "x".repeat(100 << 10)
    );
    let document: String = (0..2000).map(|number| format!("<urn:s:{number}> <urn:p> \"a value long enough for the document to exceed 64 KiB\" .\n")).collect();
    let (waiting, statuses, victim) = std::thread::scope(|scope| {
        let (bridge, reader, padded) = (&bridge, &reader, &padded);
        let refused: Vec<_> = (0..6)
            .map(|number| {
                scope.spawn(move || {
                    send(
                        client::post(&format!("{}/sparql", bridge.url))
                            .set("Content-Type", "application/x-www-form-urlencoded")
                            .set("Authorization", reader)
                            .set("X-Forwarded-For", &format!("10.21.0.{number}")),
                        padded,
                    )
                    .0
                })
            })
            .collect();
        until(
            "the six token requests have answered or are waiting",
            || {
                refused
                    .iter()
                    .filter(|request| request.is_finished())
                    .count() as u64
                    + gauge(bridge, "bridge_writes_waiting")
                    >= 6
            },
        );
        let waiting = gauge(bridge, "bridge_writes_waiting");
        let victim = scope.spawn(|| {
            send(
                client::put(&format!("{}/store?graph=urn:g:victim", bridge.url))
                    .set("Content-Type", "application/n-triples")
                    .set("X-Forwarded-For", "10.21.0.9")
                    .set("Authorization", ACCOUNT),
                &document,
            )
            .0
        });
        // (the same account as the long write: the victim waits for its turn, outside the lock's queue; received: the
        // long write, the victim and this request for the counters)
        until(
            "the victim is received, and the six token requests have answered",
            || {
                refused.iter().all(|request| request.is_finished())
                    && gauge(bridge, "bridge_requests_open") == 3
            },
        );
        fake.held.store(false, Ordering::SeqCst);
        (
            waiting,
            refused
                .into_iter()
                .map(|request| request.join().unwrap())
                .collect::<Vec<_>>(),
            victim.join().unwrap(),
        )
    });
    assert_eq!(
        (waiting, statuses, victim, long.join().unwrap()),
        (0, vec![403; 6], 201, 200)
    );
}

/// The update-kind rules of a token also hold on the graph store protocol, through both architectures. A token with
/// `reject if update("delete")`, `update("clear")` and `update("drop")` does not replace a graph with `PUT` and does not delete
/// it with `DELETE`. The bridge says what the request does: `PUT` empties then adds, `DELETE` deletes, `POST` adds.
#[test]
fn the_update_kinds_of_a_token_hold_on_the_graph_store_in_both_architectures() {
    let (greycat, fake) = fake();
    let (public, issue) = issuer();
    let bridge = start(&settings(
        &greycat,
        &[
            ("BRIDGE_BISCUIT_PUBLIC_KEY", &public),
            ("SPARQL_USER", "tester"),
            ("SPARQL_PASSWORD", "test-password-aaaaaaaaaaaaaaaaaaaaaa"),
            ("BRIDGE_TOKENS_GREYCAT_NATIVE", "1"),
            ("BRIDGE_REFUSED_CREDENTIALS_PER_MINUTE", "0"),
            ("BRIDGE_CLIENT_REQUESTS_PER_MINUTE", "0"),
        ],
    ));
    let no_removal = issue(
        "write",
        &[
            r#"reject if update("delete")"#,
            r#"reject if update("clear")"#,
            r#"reject if update("drop")"#,
        ],
    );
    let (no_clear, no_drop, no_insert) = (
        issue("write", &[r#"reject if update("clear")"#]),
        issue("write", &[r#"reject if update("drop")"#]),
        issue("write", &[r#"reject if update("insert")"#]),
    );
    for by in ["/store", "/greycat/store"] {
        let graph = format!("urn:g:kinds{}", by.len());
        let kept = || -> Vec<String> {
            fake.triples
                .lock()
                .unwrap()
                .iter()
                .filter(|triple| triple[0] == format!("<{graph}>"))
                .map(|triple| triple[1].clone())
                .collect()
        };
        let asked = |method: &str, token: &str, subject: &str| {
            send(
                client::request(method, &format!("{}{by}?graph={graph}", bridge.url))
                    .set("Content-Type", "application/n-triples")
                    .set("Authorization", token),
                &format!("<urn:s:{subject}> <urn:p> \"1\" .\n"),
            )
            .0
        };
        // adding stays allowed for the token that removes nothing; replacing and deleting no longer are
        assert_eq!(
            (
                asked("POST", &no_removal, "a"),
                asked("PUT", &no_removal, "b"),
                asked("DELETE", &no_removal, "")
            ),
            (201, 403, 403),
            "{by}"
        );
        assert_eq!(kept(), ["<urn:s:a>"], "{by}");
        // each kind, alone: `PUT` says clear and insert, `DELETE` says drop, `POST` says insert
        assert_eq!(
            (
                asked("PUT", &no_clear, "c"),
                asked("DELETE", &no_drop, ""),
                asked("POST", &no_insert, "d"),
                asked("PUT", &no_insert, "e")
            ),
            (403, 403, 403, 403),
            "{by}"
        );
        assert_eq!(kept(), ["<urn:s:a>"], "{by}");
        // what the token does not forbid passes (this fake GreyCat lists no graph: an allowed `DELETE` returns 404)
        assert_eq!(
            (
                asked("POST", &no_clear, "f"),
                asked("PUT", &no_drop, "g"),
                asked("DELETE", &no_clear, ""),
                asked("DELETE", &no_insert, "")
            ),
            (201, 201, 404, 404),
            "{by}"
        );
        assert_eq!(kept(), ["<urn:s:g>"], "{by}");
    }
}

/// The instant `seconds` (since 1970) written as a token end date: `2026-11-19T12:00:03Z`.
fn iso(seconds: u64) -> String {
    let (days, rest) = ((seconds / 86_400) as i64 + 719_468, seconds % 86_400);
    let (era, day_of_era) = (days.div_euclid(146_097), days.rem_euclid(146_097));
    let year_of_era =
        (day_of_era - day_of_era / 1460 + day_of_era / 36_524 - day_of_era / 146_096) / 365;
    let day_of_year = day_of_era - (365 * year_of_era + year_of_era / 4 - year_of_era / 100);
    let shifted = (5 * day_of_year + 2) / 153;
    let (day, month) = (
        day_of_year - (153 * shifted + 2) / 5 + 1,
        if shifted < 10 {
            shifted + 3
        } else {
            shifted - 9
        },
    );
    let year = year_of_era + era * 400 + i64::from(month <= 2);
    format!(
        "{year:04}-{month:02}-{day:02}T{:02}:{:02}:{:02}Z",
        rest / 3600,
        rest % 3600 / 60,
        rest % 60
    )
}

/// The token is judged again before each replay of a write refused as a conflicting write. After the token's end date,
/// nothing is replayed, and the client receives the conflicting-write refusal (409, nothing was written).
#[test]
fn a_conflicting_write_is_not_replayed_after_the_end_of_its_token() {
    let (greycat, fake) = fake();
    let (public, issue) = issuer();
    let bridge = start(&settings(
        &greycat,
        &[
            ("BRIDGE_BISCUIT_PUBLIC_KEY", &public),
            ("SPARQL_USER", "tester"),
            ("SPARQL_PASSWORD", "test-password-aaaaaaaaaaaaaaaaaaaaaa"),
        ],
    ));
    fake.set_counter(0);
    let insert = |token: &str, value: u8| {
        send(
            client::post(&format!("{}/sparql", bridge.url))
                .set("Content-Type", "application/sparql-update")
                .set("Authorization", token),
            &format!("INSERT DATA {{ <urn:s> <urn:p> {value} }}"),
        )
        .0
    };
    // a token without a near end, conflicting once, is replayed and passes
    fake.conflicts.store(1, Ordering::SeqCst);
    assert_eq!(
        (
            insert(&issue("write", &[]), 1),
            fake.applied.load(Ordering::SeqCst)
        ),
        (200, 1)
    );
    // the token ends in three seconds, the first send lasts four and it is refused as a conflicting write
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_secs();
    let dying = issue(
        "write",
        &[&format!("check if time($t), $t < {}", iso(now + 3))],
    );
    fake.conflicts.store(1, Ordering::SeqCst);
    *fake.apply_time.lock().unwrap() = Duration::from_secs(4);
    assert_eq!(
        (insert(&dying, 2), fake.applied.load(Ordering::SeqCst)),
        (409, 1)
    );
}

/// An N-Quads document of `graphs` distinct graphs, one triple per graph.
fn many_graphs(graphs: usize) -> String {
    (0..graphs)
        .map(|number| format!("<urn:s> <urn:p> \"{number}\" <urn:g:many:{number}> .\n"))
        .collect()
}

/// The graphs named by an upload are read in linear time. A search in a list, line by line, would be quadratic,
/// outside the token's computation limit, and under the write lock. The read is linear, for the token as for the
/// sorting by graph, and an upload with a token names no more than a thousand distinct graphs.
#[test]
fn a_deposit_that_names_many_graphs_is_read_in_linear_time_and_bounded_with_a_token() {
    let (greycat, _) = fake_greycat(empty);
    let (public, issue) = issuer();
    let writer = issue("write", &[]);
    let bridge = start(&settings(
        &greycat,
        &[
            ("BRIDGE_BISCUIT_PUBLIC_KEY", &public),
            ("SPARQL_USER", "tester"),
            ("SPARQL_PASSWORD", "test-password-aaaaaaaaaaaaaaaaaaaaaa"),
            ("BRIDGE_REFUSED_CREDENTIALS_PER_MINUTE", "0"),
        ],
    ));
    let deposit = |token: Option<&str>, graphs: usize| {
        let request = client::post(&format!("{}/store", bridge.url))
            .set("Content-Type", "application/n-quads");
        let (status, _, said, lasted) = send(
            token.into_iter().fold(request, |request, token| {
                request.set("Authorization", token)
            }),
            &many_graphs(graphs),
        );
        (status, said, lasted)
    };
    // a thousand graphs pass with a token, a thousand and one are refused, and the refusal says why
    assert_eq!(deposit(Some(&writer), 1000).0, 204);
    let (status, said, _) = deposit(Some(&writer), 1001);
    assert!(
        status == 413 && said.contains("no more than 1000 distinct graphs"),
        "{status} {said}"
    );
    // 60,000 graphs: a search in a list would need 1.8 billion comparisons, twice (token, sorting)
    let (status, _, lasted) = deposit(Some(&writer), 60_000);
    assert!(
        status == 413 && lasted < Duration::from_secs(10),
        "{status} in {lasted:?}"
    );
    // (without a token, through the bridge account: a token bridge always has an account)
    let (status, _, lasted) = deposit(Some(ACCOUNT), 60_000);
    assert!(
        status == 204 && lasted < Duration::from_secs(10),
        "{status} in {lasted:?}"
    );
}

/// A costly update (180 values): a product of four `VALUES`, 2.6 KB, that no parse guard sees, and that computes 10^9
/// solutions under the lock.
fn values_product(values: usize) -> String {
    let list: String = (0..values).map(|value| format!("{value} ")).collect();
    format!(
        "INSERT {{ <urn:x> <urn:p> ?a }} WHERE {{ VALUES ?a {{ {list}}} VALUES ?b {{ {list}}} VALUES ?c {{ {list}}} VALUES ?d {{ {list}}} FILTER(?a + ?b + ?c + ?d < 0) }}"
    )
}

/// The computation time of an update under the write lock has its bound, `BRIDGE_WRITE_LOCK_HOLD_MAX_SECONDS`, 10 s by default.
/// Without it, an update would hold the lock until the deadline (300 s), and every other write would receive 503
/// after 30 s. Beyond it: 413, nothing is written, the lock is released. With the default settings (except the wait,
/// longer here than anything the test waits for).
#[test]
fn a_costly_update_is_stopped_at_its_bound_under_the_lock_and_writes_nothing() {
    let (greycat, fake) = fake();
    let bridge = start(&settings(&greycat, &[]));
    let text = values_product(180);
    assert!((2500..2700).contains(&text.len()), "{}", text.len());
    let costly = {
        let (url, text) = (bridge.url.clone(), text.clone());
        std::thread::spawn(move || update(&url, "/sparql", &text))
    };
    // an honest write from another client sent during the computation waits for its turn, and passes as soon as the
    // lock comes back (a write is counted as being handled only once the lock is taken)
    until("the costly update computes under the lock", || {
        gauge(&bridge, "bridge_requests_processing") == 1
    });
    let honest = {
        let url = bridge.url.clone();
        std::thread::spawn(move || {
            let asked = Instant::now();
            (
                send(
                    client::post(&format!("{url}/sparql"))
                        .set("Content-Type", "application/sparql-update")
                        .set("X-Forwarded-For", "10.33.0.1"),
                    "INSERT DATA { GRAPH <urn:g:honest> { <urn:s> <urn:p> \"h\" } }",
                )
                .0,
                asked.elapsed(),
            )
        })
    };
    until("the honest write waits for the lock", || {
        gauge(&bridge, "bridge_writes_waiting") == 1
    });
    let (status, retry, said, took) = costly.join().unwrap();
    assert_eq!((status, retry), (413, None), "{said}");
    assert!(
        said.contains("too costly to compute under the write lock")
            && said.contains("its computation exceeded 10 s (BRIDGE_WRITE_LOCK_HOLD_MAX_SECONDS)")
            && said.contains("Nothing was written")
            && said.contains("loading tools"),
        "{said}"
    );
    assert!(
        took >= Duration::from_secs(10) && took < Duration::from_secs(16),
        "{took:?}"
    );
    let (honest, waited) = honest.join().unwrap();
    assert_eq!(honest, 200);
    assert!(waited < Duration::from_secs(11), "{waited:?}");
    // a write sent just afterwards passes without waiting
    let asked = Instant::now();
    assert_eq!(insert(&bridge.url, "/sparql", "urn:g:after"), 200);
    assert!(
        asked.elapsed() < Duration::from_secs(2),
        "{:?}",
        asked.elapsed()
    );
    // nothing of the costly update: only the two honest writes
    assert_eq!(fake.applied.load(Ordering::SeqCst), 2);
    assert!(
        !fake
            .triples
            .lock()
            .unwrap()
            .iter()
            .any(|triple| triple[1] == "<urn:x>")
    );
    println!(
        "update of {} bytes -> {status} in {:.2} s; honest write sent meanwhile -> {honest} in {:.2} s",
        text.len(),
        took.as_secs_f64(),
        waited.as_secs_f64()
    );
}

/// The lock's bound stops the computation; the bridge never cuts a send that has left by itself: in front of a GreyCat
/// that does not read the deadline of the send (this fake GreyCat), a write whose send lasts longer than the bound
/// runs to its end (200). The real GreyCat stops it at that deadline and writes nothing of it: see
/// `greycat_stops_a_write_past_the_bound_and_the_lock_is_given_back`. An upload through `/store` has the same bound.
#[test]
fn the_bound_under_the_lock_never_cuts_a_write_already_sent() {
    let (greycat, fake) = fake();
    let bridge = start(&settings(
        &greycat,
        &[("BRIDGE_WRITE_LOCK_HOLD_MAX_SECONDS", "1")],
    ));
    *fake.apply_time.lock().unwrap() = Duration::from_secs(3);
    let (status, _, said, took) =
        update(&bridge.url, "/sparql", "INSERT DATA { <urn:s> <urn:p> 1 }");
    assert_eq!(status, 200, "{said}");
    assert!(took >= Duration::from_secs(3), "{took:?}");
    let (status, _, said, _) = send(
        client::put(&format!("{}/store?graph=urn:g:long", bridge.url))
            .set("Content-Type", "application/n-triples")
            .set("Authorization", ACCOUNT),
        "<urn:s> <urn:p> \"1\" .\n",
    );
    assert_eq!(status, 201, "{said}");
    assert_eq!(
        (
            fake.applied.load(Ordering::SeqCst),
            fake.most.load(Ordering::SeqCst)
        ),
        (2, 1)
    );
    // the same bound stops a computation: 413 in a little more than one second
    *fake.apply_time.lock().unwrap() = Duration::ZERO;
    let (status, _, said, took) = update(&bridge.url, "/sparql", &values_product(180));
    assert!(
        status == 413 && took < Duration::from_secs(4),
        "{status} {took:?} {said}"
    );
    assert_eq!(fake.applied.load(Ordering::SeqCst), 2);
}

/// A JSON-LD document of `n` repeated contexts (2.8 MB for 30,000), refused in 2 s by the parse timer.
fn context_bomb(n: usize) -> String {
    let terms: Vec<String> = (0..n)
        .map(|i| format!("\"t{i}\":\"http://example.org/t{i}\""))
        .collect();
    let graph: Vec<String> = (0..n)
        .map(|j| {
            format!(
                "{{\"@id\":\"http://example.org/s{j}\",\"p\":{{\"@id\":\"http://example.org/o\"}}}}"
            )
        })
        .collect();
    format!(
        "{{\"@context\":{{{},\"p\":{{\"@id\":\"http://example.org/p\",\"@context\":{{}}}}}},\"@graph\":[{}]}}",
        terms.join(","),
        graph.join(",")
    )
}

/// A waiting place for large bodies is taken only after a successful parse, and a client holds only one. Otherwise, a
/// single client would take the four places with documents refused in 2 s, sent again in a loop, and every large
/// upload of the others would receive 503.
#[test]
fn one_client_never_takes_every_waiting_place_of_big_bodies() {
    let (greycat, fake) = fake();
    let bridge = start(&settings(
        &greycat,
        &[("BRIDGE_REFUSED_CREDENTIALS_PER_MINUTE", "0")],
    ));
    let bomb = context_bomb(30_000);
    let honest: String = (0..2000).map(|number| format!("<urn:s:{number}> <urn:p> \"a value long enough for the document to exceed 64 KiB\" .\n")).collect();
    assert!(honest.len() > 64 << 10 && honest.len() < 200 << 10);
    let deposit = |address: &str, graph: &str, kind: &str, body: &str| {
        send(
            client::post(&format!("{}/store?graph={graph}", bridge.url))
                .set("Content-Type", kind)
                .set("X-Forwarded-For", address),
            body,
        )
    };
    let attacking = AtomicBool::new(true);
    let (statuses, attacks) = std::thread::scope(|scope| {
        // the attacker: four sends at a time, in a loop, from the same address
        let attackers: Vec<_> = (0..4)
            .map(|_| {
                scope.spawn(|| {
                    let mut refused = Vec::new();
                    while attacking.load(Ordering::SeqCst) {
                        refused.push(
                            deposit("10.19.0.1", "urn:g:trap", "application/ld+json", &bomb).0,
                        );
                    }
                    refused
                })
            })
            .collect();
        // (the attacker's four sends, and this request for the counters)
        until("the attacker's four sends are received", || {
            gauge(&bridge, "bridge_requests_open") >= 5
        });
        // ten large honest uploads from another client meanwhile
        let statuses: Vec<u16> = (0..10)
            .map(|number| {
                deposit(
                    "10.19.0.2",
                    &format!("urn:g:honest{number}"),
                    "application/n-triples",
                    &honest,
                )
                .0
            })
            .collect();
        attacking.store(false, Ordering::SeqCst);
        (
            statuses,
            attackers
                .into_iter()
                .flat_map(|attacker| attacker.join().unwrap())
                .collect::<Vec<_>>(),
        )
    });
    assert_eq!(statuses, vec![201; 10]);
    assert!(
        !attacks.is_empty() && attacks.iter().all(|status| *status == 400),
        "{attacks:?}"
    );
    // a client holds one waiting place for large bodies, not two: its second large upload waits for its turn, outside
    // the lock's queue (a client has only one write at a time); that of another client waits for the lock, and passes
    // before it
    let long = long_write(&bridge.url, &fake);
    std::thread::scope(|scope| {
        let first =
            scope.spawn(|| deposit("10.19.0.3", "urn:g:first", "application/n-triples", &honest).0);
        until("the first large upload waits for the lock", || {
            gauge(&bridge, "bridge_writes_waiting") == 1
        });
        let second = scope.spawn(|| {
            deposit(
                "10.19.0.3",
                "urn:g:second",
                "application/n-triples",
                &honest,
            )
            .0
        });
        // (the long write, the two uploads, and this request for the counters)
        until("the second large upload is received", || {
            gauge(&bridge, "bridge_requests_open") == 4
        });
        // measured silence: for half a second, the second upload does not enter the lock's queue
        std::thread::sleep(Duration::from_millis(500));
        assert_eq!(gauge(&bridge, "bridge_writes_waiting"), 1);
        let other =
            scope.spawn(|| deposit("10.19.0.4", "urn:g:other", "application/n-triples", &honest).0);
        until(
            "the large upload of another client waits for the lock",
            || gauge(&bridge, "bridge_writes_waiting") == 2,
        );
        fake.held.store(false, Ordering::SeqCst);
        assert_eq!(
            (
                first.join().unwrap(),
                other.join().unwrap(),
                second.join().unwrap()
            ),
            (201, 201, 201)
        );
    });
    assert_eq!(long.join().unwrap(), 200);
}

/// A client has only one write at a time. A write account that sends costly updates in a loop holds the lock up to
/// its bound (`BRIDGE_WRITE_LOCK_HOLD_MAX_SECONDS`) then receives 413. If its other updates waited in the queue, they would take the
/// lock back at once, and every write of the others would wait beyond `BRIDGE_WRITE_LOCK_WAIT_SECONDS` then receive 503.
/// Here, a write from another client waits only for the one in progress, at most one lock bound (1 s) and its own
/// parse. Without the rule, it would also wait for the attacker's ones that arrived before it (up to 1.95 s). The
/// start-up refuses settings where a single one of these updates would be enough to get a write refused.
#[test]
fn one_client_never_keeps_the_lock_with_costly_updates_in_a_row() {
    let (greycat, fake) = fake();
    let bridge = start(&settings(
        &greycat,
        &[
            ("BRIDGE_WRITE_LOCK_HOLD_MAX_SECONDS", "1"),
            ("BRIDGE_WRITE_LOCK_WAIT_SECONDS", "2"),
        ],
    ));
    let costly = values_product(180);
    let write = |address: &str, text: &str| {
        send(
            client::post(&format!("{}/sparql", bridge.url))
                .set("Content-Type", "application/sparql-update")
                .set("X-Forwarded-For", address),
            text,
        )
    };
    let attacking = AtomicBool::new(true);
    let (honest, attacks) = std::thread::scope(|scope| {
        // the attacker: six sends at a time, in a loop, from the same client
        let attackers: Vec<_> = (0..6)
            .map(|_| {
                scope.spawn(|| {
                    let mut seen = Vec::new();
                    while attacking.load(Ordering::SeqCst) {
                        seen.push(write("10.20.1.1", &costly).0);
                    }
                    seen
                })
            })
            .collect();
        // one update of the attacker computes under the lock, the other five are received (with this request for the
        // counters)
        until("the attacker holds the lock", || {
            gauge(&bridge, "bridge_requests_processing") == 1
                && gauge(&bridge, "bridge_requests_open") >= 7
        });
        // another client writes after each response, at moments that do not follow the rhythm of the lock
        let honest: Vec<(u16, Duration, String)> = (0..12)
            .map(|number| {
                let (status, _, said, took) = write(
                    "10.20.1.2",
                    &format!("INSERT DATA {{ <urn:h> <urn:p> {number} }}"),
                );
                std::thread::sleep(Duration::from_millis(100 + 230 * (number % 4)));
                (status, took, said)
            })
            .collect();
        attacking.store(false, Ordering::SeqCst);
        (
            honest,
            attackers
                .into_iter()
                .flat_map(|attacker| attacker.join().unwrap())
                .collect::<Vec<_>>(),
        )
    });
    for (number, (status, took, said)) in honest.iter().enumerate() {
        println!(
            "honest write {number} -> {status} in {:.2} s",
            took.as_secs_f64()
        );
        assert!(
            *status == 200 && *took < Duration::from_millis(1500),
            "honest write {number}: {status} in {took:?}: {said}"
        );
    }
    // the attacker got only refusals: 413 under the lock, 503 when its turn did not come
    assert!(
        attacks.contains(&413) && attacks.iter().all(|status| matches!(status, 413 | 503)),
        "{attacks:?}"
    );
    assert_eq!(fake.applied.load(Ordering::SeqCst), 12);
    assert!(
        !fake
            .triples
            .lock()
            .unwrap()
            .iter()
            .any(|triple| triple[1] == "<urn:x>")
    );
}

/// The lock's bound (`BRIDGE_WRITE_LOCK_HOLD_MAX_SECONDS`) counts the computation and the send of the changes to GreyCat. Without this,
/// a large upload would hold the lock for more than a minute, and the write of another account would receive 503 at
/// 30 s. The send is estimated before it leaves and counts within the bound: beyond it, 413, nothing leaves, the lock
/// is released. The bridge never cuts a send that has left. Here the fake GreyCat takes 3 s for any send, the bound is
/// 1 s and the wait 2 s: an upload of 10,000 triples of 1,000 bytes (estimated at 2.5 s) is refused before it leaves,
/// and the write of another client, sent while the first uploads in a loop, passes every time.
#[test]
fn the_bound_under_the_lock_counts_the_estimated_send_to_greycat() {
    let (greycat, fake) = fake();
    // (the write volume quota raised: the attacker uploads 10 MB in a loop, and the test proves the lock's bound, not
    // the quota, which would refuse it with 429 at the seventh upload of the minute: see tests/safety_net.rs)
    let bridge = start(&settings(
        &greycat,
        &[
            ("BRIDGE_WRITE_LOCK_HOLD_MAX_SECONDS", "1"),
            ("BRIDGE_WRITE_LOCK_WAIT_SECONDS", "2"),
            ("BRIDGE_WRITE_MIB_PER_MINUTE", "65536"),
        ],
    ));
    *fake.apply_time.lock().unwrap() = Duration::from_secs(3);
    let value = "v".repeat(1000);
    let big: String = (0..10_000)
        .map(|number| format!("<urn:s:{number}> <urn:p> \"{value}\" .\n"))
        .collect();
    let deposit = |address: &str| {
        send(
            client::put(&format!("{}/store?graph=urn:g:large", bridge.url))
                .set("Content-Type", "application/n-triples")
                .set("X-Forwarded-For", address),
            &big,
        )
    };
    let (status, retry, said, took) = deposit("10.21.2.1");
    assert_eq!((status, retry), (413, None), "{said}");
    assert!(
        said.contains("too large to be sent to GreyCat")
            && said.contains("BRIDGE_WRITE_LOCK_HOLD_MAX_SECONDS")
            && said.contains("Nothing was written")
            && said.contains("several parts"),
        "{said}"
    );
    assert!(took < Duration::from_secs(3), "{took:?}");
    let attacking = AtomicBool::new(true);
    let (honest, attacks) = std::thread::scope(|scope| {
        let attacker = scope.spawn(|| {
            let mut seen = Vec::new();
            while attacking.load(Ordering::SeqCst) {
                seen.push(deposit("10.21.2.1").0);
            }
            seen
        });
        // (the attacker's upload, and this request for the counters)
        until("an upload of the attacker is received", || {
            gauge(&bridge, "bridge_requests_open") >= 2
        });
        let honest: Vec<_> = (0..3)
            .map(|number| {
                update(
                    &bridge.url,
                    "/sparql",
                    &format!("INSERT DATA {{ <urn:h> <urn:p> {number} }}"),
                )
            })
            .collect();
        attacking.store(false, Ordering::SeqCst);
        (honest, attacker.join().unwrap())
    });
    for (status, _, said, took) in &honest {
        println!(
            "honest write during the uploads that are too large -> {status} in {:.2} s",
            took.as_secs_f64()
        );
        assert_eq!(*status, 200, "{said}");
    }
    // (503: its upload waited for the lock, held by the 3 s send of an honest write, longer than the 2 s allowed)
    assert!(
        attacks.contains(&413) && attacks.iter().all(|status| matches!(status, 413 | 503)),
        "{attacks:?}"
    );
    // only the three honest writes left; a small upload still passes, even if its send lasts 3 s
    assert_eq!(fake.applied.load(Ordering::SeqCst), 3);
    let (status, _, said, _) = send(
        client::put(&format!("{}/store?graph=urn:g:small", bridge.url))
            .set("Content-Type", "application/n-triples")
            .set("X-Forwarded-For", "10.21.2.2"),
        "<urn:s> <urn:p> \"1\" .\n",
    );
    assert_eq!(status, 201, "{said}");
}

/// Some GreyCat loops, at a cost of "triples times the size of a list", escape the estimate of the send: a small
/// update could hold the lock for more than a minute. The send therefore carries the time left under the bound
/// (`load_api::apply_within`); GreyCat stops at that deadline and writes nothing, and the bridge returns 413 and the
/// lock. Here the fake GreyCat, like the real one, stops at the deadline it receives: a send estimated as short but
/// that lasts 3 s, under a bound of 1 s, receives 413 in about one second, and the write of another client passes
/// right after. Outside the lock (reads, GreyCat-native architecture), nothing changes.
#[test]
fn greycat_stops_a_write_past_the_bound_and_the_lock_is_given_back() {
    let (greycat, fake) = fake();
    fake.keeps_deadline.store(true, Ordering::SeqCst);
    let bridge = start(&settings(
        &greycat,
        &[
            ("BRIDGE_WRITE_LOCK_HOLD_MAX_SECONDS", "1"),
            ("BRIDGE_WRITE_LOCK_WAIT_SECONDS", "2"),
        ],
    ));
    *fake.apply_time.lock().unwrap() = Duration::from_secs(3);
    let (status, retry, said, took) =
        update(&bridge.url, "/sparql", "INSERT DATA { <urn:s> <urn:p> 1 }");
    println!(
        "write stopped by GreyCat at the deadline -> {status} in {:.2} s",
        took.as_secs_f64()
    );
    assert_eq!((status, retry), (413, None), "{said}");
    assert!(
        said.contains("too long to apply in GreyCat")
            && said.contains("1 s (BRIDGE_WRITE_LOCK_HOLD_MAX_SECONDS)")
            && said.contains("Nothing was written")
            && said.contains("the lock is released"),
        "{said}"
    );
    assert!(took < Duration::from_secs(3), "{took:?}");
    // the deadline sent is the time that was left under the one-second bound
    let within = fake.deadlines.lock().unwrap()[0];
    assert!(within > 0 && within <= 1000, "{within}");
    // an upload through `/store` too
    let (status, _, said, _) = send(
        client::put(&format!("{}/store?graph=urn:g:long", bridge.url))
            .set("Content-Type", "application/n-triples")
            .set("X-Forwarded-For", "10.23.1.1"),
        "<urn:s> <urn:p> \"1\" .\n",
    );
    assert_eq!(status, 413, "{said}");
    assert_eq!(fake.applied.load(Ordering::SeqCst), 0);
    // the lock is released: the next write, from another client, passes
    *fake.apply_time.lock().unwrap() = Duration::ZERO;
    let (status, _, said, took) = send(
        client::post(&format!("{}/sparql", bridge.url))
            .set("Content-Type", "application/sparql-update")
            .set("X-Forwarded-For", "10.23.1.2"),
        "INSERT DATA { <urn:h> <urn:p> 1 }",
    );
    assert_eq!(status, 200, "{said}");
    assert!(took < Duration::from_secs(2), "{took:?}");
    assert_eq!(fake.applied.load(Ordering::SeqCst), 1);
    assert!(
        fake.triples
            .lock()
            .unwrap()
            .iter()
            .any(|triple| triple[1] == "<urn:h>")
            && !fake
                .triples
                .lock()
                .unwrap()
                .iter()
                .any(|triple| triple[1] == "<urn:s>")
    );
}
