//! Integration tests of the bridge's send recovery and worker threads: the real bridge program runs in front of a
//! fake GreyCat. They check that:
//! - the recovery of idle sends is not defused by another client's smaller takes;
//! - a client that cancels a large response it was reading is not set aside, while a client that held it without
//!   reading it still is;
//! - a write without a response from GreyCat says that it may have gone through;
//! - an upload refused for lack of room receives its 503, even if it sends before reading;
//! - the counters can be read while every worker thread is busy, and write replays are counted;
//! - shutdown does not wait for a silent GreyCat, and an abandoned read frees its worker thread.
//!
//! The budget rules, without clock or network, have their unit tests in `ops.rs`.

mod client;
mod common;

use common::*;
use std::io::{Read, Write};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicU32, Ordering};
use std::time::{Duration, Instant};

const TEXT: &str = "SELECT * { ?s ?p ?o }";
const MIB: usize = 1 << 20;

/// A fake GreyCat whose engine returns a text of `size` bytes, and which applies every write.
fn engine_of(size: usize) -> impl Fn(&str, &mut std::net::TcpStream) + Send + Sync + 'static {
    move |path, stream| {
        if !path.contains("query_as") {
            return empty(path, stream);
        }
        let _ = stream.write_all(format!("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n\"text/csv\\n", size + 12).as_bytes());
        let block = vec![b'a'; 64 << 10];
        let mut left = size;
        while left > 0 {
            let part = &block[..left.min(block.len())];
            if stream.write_all(part).is_err() {
                return;
            }
            left -= part.len();
        }
        let _ = stream.write_all(b"\"");
    }
}

fn engine_post(address: &str) -> Vec<u8> {
    format!("POST /greycat/sparql HTTP/1.1\r\nHost: x\r\nX-Forwarded-For: {address}\r\nContent-Type: application/sparql-query\r\nAccept: text/csv\r\nContent-Length: {}\r\n\r\n{TEXT}", TEXT.len()).into_bytes()
}

/// Asks for the engine's large response from this address and reads it in full. Returns the status, and true if it
/// arrived whole.
fn asked_from(bridge: &Bridge, address: &str, size: usize) -> (u16, bool) {
    match client::post(&format!("{}/greycat/sparql", bridge.url))
        .set("X-Forwarded-For", address)
        .set("Accept", "text/csv")
        .set("Content-Type", "application/sparql-query")
        .send_string(TEXT)
    {
        // (read byte by byte: the tests' HTTP client does not return a text larger than 10 MiB)
        Ok(response) => (
            200,
            std::io::copy(&mut response.into_reader(), &mut std::io::sink()).unwrap_or(0) as usize
                == size,
        ),
        Err(client::Error::Status(status, _)) => (status, false),
        Err(e) => panic!("no response: {e}"),
    }
}

fn filled(bridge: &Bridge, bytes: usize) {
    let started = Instant::now();
    while gauge(bridge, "bridge_pending_memory_bytes") < bytes as u64 {
        assert!(
            started.elapsed() < patience(),
            "the budget does not fill up"
        );
        std::thread::sleep(Duration::from_millis(50));
    }
}

/// Waits until `done` is true, for at most `most`, and fails saying what did not happen.
fn until(what: &str, most: Duration, done: impl Fn() -> bool) {
    let started = Instant::now();
    while !done() {
        assert!(
            started.elapsed() < most,
            "never happened within {most:?}: {what}"
        );
        std::thread::sleep(Duration::from_millis(20));
    }
}

const SETTINGS: [(&str, &str); 6] = [
    ("BRIDGE_TRUSTED_PROXIES", "1"),
    ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
    ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
    ("BRIDGE_PENDING_MEMORY_MAX_MIB", "64"),
    ("BRIDGE_CLIENT_CONCURRENCY_LIMIT", "0"),
    ("BRIDGE_METRICS_OPEN", "1"),
];

/// Four addresses hold 13 MiB each without reading anything (52 MiB out of 56). Another client uploads a 2 MiB body
/// twice a second. Its takes do not reset the count of the five seconds of refusals: an idle send is reclaimed, and
/// the victim is served. Without this, it would never be.
#[test]
fn idle_sends_are_reclaimed_even_while_another_client_takes_smaller_answers() {
    let size = 13 * MIB;
    let (greycat, _) = fake_greycat(engine_of(size));
    let mut settings = SETTINGS.to_vec();
    settings.extend([
        ("GREYCAT_URL", greycat.as_str()),
        ("GREYCAT_WRITE_USER", "w"),
        ("GREYCAT_WRITE_PASSWORD", "x"),
    ]);
    let bridge = start(&settings);
    // four addresses hold their response without reading it
    let _holders: Vec<_> = (1..=4)
        .map(|number| open(&bridge, &engine_post(&format!("10.1.0.{number}"))))
        .collect();
    filled(&bridge, 4 * size);
    // Another client uploads 2 MiB, which take their room on the budget while they are read, and starts again. (The
    // document is unreadable: the bridge refuses it, 400, as soon as it is read. Only the room its body took counts here.)
    let (stop, others) = (
        Arc::new(AtomicBool::new(false)),
        Arc::new(AtomicU32::new(0)),
    );
    let other = {
        let (url, stop, others) = (bridge.url.clone(), Arc::clone(&stop), Arc::clone(&others));
        std::thread::spawn(move || {
            let garbage = "x".repeat(2 * MIB);
            while !stop.load(Ordering::Relaxed) {
                let asked = Instant::now();
                let result = client::put(&format!("{url}/store?graph=http://example.org/g"))
                    .set("X-Forwarded-For", "10.3.0.1")
                    .set("Content-Type", "application/n-triples")
                    .send_string(&garbage);
                if matches!(result, Err(client::Error::Status(400, _))) {
                    others.fetch_add(1, Ordering::Relaxed);
                }
                std::thread::sleep(Duration::from_millis(500).saturating_sub(asked.elapsed()));
            }
        })
    };
    // the victim asks for 13 MiB every two seconds
    let asked = Instant::now();
    let mut answers = Vec::new();
    let served = loop {
        let (status, whole) = asked_from(&bridge, "10.9.9.9", size);
        answers.push((
            asked.elapsed().as_millis(),
            status,
            others.load(Ordering::Relaxed),
        ));
        if status == 200 || asked.elapsed() > Duration::from_secs(20) {
            break whole;
        }
        std::thread::sleep(Duration::from_secs(2));
    };
    stop.store(true, Ordering::Relaxed);
    other.join().unwrap();
    // (without the recovery, it is served only after thirty seconds, when the bridge cuts sends for slowness)
    assert!(
        served,
        "the victim is not served within twenty seconds: {answers:?}"
    );
    // it was indeed refused first, and the other client was indeed served between its refusals
    assert!(answers.len() >= 3 && answers[0].1 == 503, "{answers:?}");
    assert!(
        answers.last().unwrap().2 >= 4,
        "the other client's uploads did not go through during the refusals: {answers:?}"
    );
    // the bridge reclaimed only what it had to: one send of 13 MiB
    assert_eq!(gauge(&bridge, "bridge_sends_cut_total"), 1);
}

/// A client that leaves while its response is moving is not set aside. One that held it without reading it still is.
/// Without this difference, a client that reads a large response and cancels it would be set aside for ten seconds,
/// twenty at the second cancellation, and every user of its address with it.
#[test]
fn a_client_that_cancels_an_answer_it_was_reading_is_not_set_aside() {
    let size = 13 * MIB;
    let (greycat, _) = fake_greycat(engine_of(size));
    let mut settings = SETTINGS.to_vec();
    settings.push(("GREYCAT_URL", &greycat));
    let bridge = start(&settings);
    let stop = Arc::new(AtomicBool::new(false));
    // two honest clients each read 13 MiB, at 430 KiB per second: 26 MiB held, more than a quarter of the room
    // (14 MiB), for the whole test
    let readers: Vec<_> = (1..=2)
        .map(|number| {
            let (mut stream, stop) = (
                open(&bridge, &engine_post(&format!("10.1.0.{number}"))),
                Arc::clone(&stop),
            );
            std::thread::spawn(move || {
                let mut part = vec![0u8; 64 << 10];
                while !stop.load(Ordering::Relaxed)
                    && stream.read(&mut part).is_ok_and(|read| read > 0)
                {
                    std::thread::sleep(Duration::from_millis(150));
                }
            })
        })
        .collect();
    filled(&bridge, 2 * size);
    // an address holds its response for nine seconds without reading it, then lets it go
    let idle = {
        let mut stream = open(&bridge, &engine_post("10.9.9.7"));
        std::thread::spawn(move || {
            let mut head = [0u8; 12];
            stream.read_exact(&mut head).unwrap();
            assert_eq!(&head, b"HTTP/1.1 200");
            std::thread::sleep(Duration::from_secs(9));
        })
    };
    // the victim cancels a download twice in a row after reading 6 MiB of it, and asks again at once for the same
    // response: it is served every time
    let mut answers = Vec::new();
    for _ in 0..2 {
        let mut stream = open(&bridge, &engine_post("10.9.9.9"));
        let mut read = vec![0u8; 6 * MIB];
        stream.read_exact(&mut read).unwrap();
        assert!(read.starts_with(b"HTTP/1.1 200"));
        // A response holds its whole room on the budget until the end of its send: the gauge drops by its whole size
        // when the bridge has seen the victim leave. The slow readers give nothing back before the end of the test.
        let before = gauge(&bridge, "bridge_pending_memory_bytes");
        drop(stream);
        until(
            "the room of the cancelled response given back",
            Duration::from_secs(20),
            || gauge(&bridge, "bridge_pending_memory_bytes") + size as u64 <= before,
        );
        answers.push(asked_from(&bridge, "10.9.9.9", size));
    }
    // The address that held its response without reading it, for its part, is set aside: its next request is refused.
    // The bridge sets it aside at the end of the connection, just after giving back the room of its response: when the
    // gauge holds only the two readers (a response holds a little more than `size`), it is done, well before the next request is read and computed.
    idle.join().unwrap();
    until(
        "the room of the unread response given back",
        Duration::from_secs(20),
        || gauge(&bridge, "bridge_pending_memory_bytes") < 3 * size as u64,
    );
    let aside = asked_from(&bridge, "10.9.9.7", size);
    // the two readers were still reading: it is indeed their room that gets the address set aside refused
    let still = gauge(&bridge, "bridge_pending_memory_bytes");
    stop.store(true, Ordering::Relaxed);
    for reader in readers {
        reader.join().unwrap();
    }
    assert_eq!(
        answers,
        [(200, true), (200, true)],
        "a client that cancels a response it was reading is refused"
    );
    assert!(
        still >= 2 * size as u64,
        "the two readers did not hold their response for the whole test: {still}"
    );
    assert_eq!(
        aside.0, 503,
        "an address that holds a response without reading it is not set aside"
    );
}

/// GreyCat applies a write then cuts the connection, answers something other than JSON, or exceeds the timeout of a
/// call. The 502 of a write says that the write may have gone through, like its 504: the 4 writes are applied. That of
/// a read does not mention writing.
#[test]
fn a_write_greycat_does_not_answer_says_it_may_have_gone() {
    const GONE: &str = "The write may have gone through: GreyCat may still apply it. Read it back before replaying it.";
    // what GreyCat does with a call that writes, or with the query of a read: it cuts, answers HTML, or is slow
    type Fault = fn(&mut std::net::TcpStream);
    let faults: [(&str, Fault); 3] = [
        ("cut", |stream| {
            let _ = stream.shutdown(std::net::Shutdown::Both);
        }),
        ("html", |stream| {
            let _ = stream.write_all(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: 15\r\n\r\n<html>ok</html>");
        }),
        ("slow", |stream| {
            std::thread::sleep(Duration::from_secs(3));
            json(stream, b"null");
        }),
    ];
    for (name, fault) in faults {
        let (greycat, calls) = fake_greycat(move |path, stream| {
            if path.contains("apply") || path.contains("update") || path.contains("query_as") {
                fault(stream)
            } else {
                empty(path, stream)
            }
        });
        let bridge = start(&[
            ("GREYCAT_URL", &greycat),
            ("GREYCAT_WRITE_USER", "w"),
            ("GREYCAT_WRITE_PASSWORD", "x"),
            ("BRIDGE_GREYCAT_CALL_TIMEOUT_SECONDS", "1"),
            ("BRIDGE_METRICS_OPEN", "1"),
        ]);
        let update = |path: &str| {
            status_and_text(
                client::post(&format!("{}{path}", bridge.url))
                    .set("Content-Type", "application/sparql-update")
                    .send_string("INSERT DATA { <http://example.org/s> <http://example.org/p> 1 }"),
            )
        };
        // (the GreyCat-native architecture last: gone without a response, it counts its whole slice of the quota, see below)
        let written = [
            update("/sparql"),
            status_and_text(
                client::post(&format!("{}/sparql", bridge.url)).send_form(&[(
                    "update",
                    "INSERT DATA { <http://example.org/s> <http://example.org/p> 1 }",
                )]),
            ),
            status_and_text(
                client::put(&format!("{}/store?graph=http://example.org/g", bridge.url))
                    .set("Content-Type", "application/n-triples")
                    .send_string("<http://example.org/s> <http://example.org/p> \"a\" .\n"),
            ),
            update("/greycat/sparql"),
        ];
        for (status, text) in &written {
            assert!(
                *status == 502 && text.contains(GONE),
                "{name}: {status} {text}"
            );
        }
        // GreyCat did receive the four writes
        assert_eq!(
            calls
                .lock()
                .unwrap()
                .iter()
                .filter(|(path, _)| path.contains("apply") || path.contains("update"))
                .count(),
            4,
            "{name}"
        );
        // GreyCat may still apply the update of the GreyCat-native architecture under the slice of the quota it
        // received (a sixteenth, 4 MiB at the default): that slice counts in full, beside the 64 KiB of each body
        assert_eq!(
            gauge(&bridge, "bridge_write_bytes_total{kind=\"anonymous\"}"),
            4 * (64 << 10) + (4 << 20),
            "{name}"
        );
        // a failed read does not mention writing
        let (status, text) = status_and_text(
            client::post(&format!("{}/greycat/sparql", bridge.url))
                .set("Content-Type", "application/sparql-query")
                .send_string(TEXT),
        );
        assert!(
            status == 502 && !text.contains("may have gone"),
            "{name}: {status} {text}"
        );
    }
}

/// The headers of an upload of `length` bytes into the graph `g`, without its body.
fn upload_head(address: &str, length: usize) -> Vec<u8> {
    format!("PUT /store?graph=http://example.org/g HTTP/1.1\r\nHost: x\r\nX-Forwarded-For: {address}\r\nContent-Type: application/n-triples\r\nContent-Length: {length}\r\n\r\n").into_bytes()
}

/// An N-Triples document of at least `size` bytes.
fn document(size: usize) -> Vec<u8> {
    let line = format!(
        "<http://example.org/s> <http://example.org/p> \"{}\" .\n",
        "x".repeat(100)
    );
    line.repeat(size / line.len() + 1).into_bytes()
}

/// The budget is full. An upload of 3 MiB whose client sends the whole body before reading its response receives its
/// 503, not a cut connection. The bridge reads the rest of the refused body, as for a 413: the client receives its
/// refusal and the delay before coming back, whether the body length is announced (refusal before reading) or not
/// (refusal on the way).
#[test]
fn a_deposit_refused_for_lack_of_room_gets_its_503_even_if_it_sends_before_it_reads() {
    let size = 13 * MIB + (900 << 10);
    let (greycat, calls) = fake_greycat(engine_of(size));
    let mut settings = SETTINGS.to_vec();
    settings.extend([
        ("GREYCAT_URL", greycat.as_str()),
        ("GREYCAT_WRITE_USER", "w"),
        ("GREYCAT_WRITE_PASSWORD", "x"),
    ]);
    let bridge = start(&settings);
    // four addresses hold 55.5 MiB out of 56 by reading slowly
    let stop = Arc::new(AtomicBool::new(false));
    let readers: Vec<_> = (1..=4)
        .map(|number| {
            let (mut stream, stop) = (
                open(&bridge, &engine_post(&format!("10.1.0.{number}"))),
                Arc::clone(&stop),
            );
            std::thread::spawn(move || {
                let mut part = vec![0u8; 64 << 10];
                while !stop.load(Ordering::Relaxed)
                    && stream.read(&mut part).is_ok_and(|read| read > 0)
                {
                    std::thread::sleep(Duration::from_millis(150));
                }
            })
        })
        .collect();
    filled(&bridge, 4 * size);
    let body = document(3 * MIB);
    let mut answers = Vec::new();
    for announced in [true, false] {
        // the client sends everything, then reads: like Python's HTTP client
        let mut stream = std::net::TcpStream::connect(&bridge.address).unwrap();
        let sent = if announced {
            stream
                .write_all(&upload_head("10.9.9.9", body.len()))
                .and_then(|()| stream.write_all(&body))
        } else {
            let head = "PUT /store?graph=http://example.org/g HTTP/1.1\r\nHost: x\r\nX-Forwarded-For: 10.9.9.9\r\nContent-Type: application/n-triples\r\nTransfer-Encoding: chunked\r\n\r\n";
            stream
                .write_all(head.as_bytes())
                .and_then(|()| stream.write_all(format!("{:x}\r\n", body.len()).as_bytes()))
                .and_then(|()| stream.write_all(&body))
                .and_then(|()| stream.write_all(b"\r\n0\r\n\r\n"))
        };
        let answer = answer_of(&mut stream, Duration::from_secs(10));
        answers.push((
            announced,
            sent.is_ok(),
            answer.starts_with("HTTP/1.1 503"),
            answer.to_ascii_lowercase().contains("retry-after: 2"),
        ));
    }
    stop.store(true, Ordering::Relaxed);
    for reader in readers {
        reader.join().unwrap();
    }
    assert_eq!(
        answers,
        [(true, true, true, true), (false, true, true, true)],
        "(length announced, body sent in full, 503 received, delay before coming back)"
    );
    assert_eq!(applied(&calls), 0);
}

/// `/metrics` is returned without waiting for a worker thread: when every worker thread is busy, the counters can
/// still be read.
#[test]
fn the_counters_are_read_while_every_worker_is_busy() {
    // GreyCat takes six seconds to answer a read
    let (greycat, calls) = fake_greycat(|path, stream| {
        if path.contains("query_as") {
            std::thread::sleep(Duration::from_secs(6));
        }
        empty(path, stream);
    });
    let bridge = start(&[
        ("GREYCAT_URL", &greycat),
        ("BRIDGE_CONCURRENT_REQUESTS", "1"),
        ("BRIDGE_TRUSTED_PROXIES", "1"),
        ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
        ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
        ("BRIDGE_CLIENT_CONCURRENCY_LIMIT", "0"),
        ("BRIDGE_METRICS_OPEN", "1"),
    ]);
    // the only worker thread is busy, and a second read waits in the queue
    let _busy: Vec<_> = (1..=2)
        .map(|number| open(&bridge, &engine_post(&format!("10.1.0.{number}"))))
        .collect();
    let started = Instant::now();
    while calls
        .lock()
        .unwrap()
        .iter()
        .filter(|(path, _)| path.contains("query_as"))
        .count()
        < 1
    {
        assert!(
            started.elapsed() < patience(),
            "the read does not reach GreyCat"
        );
        std::thread::sleep(Duration::from_millis(20));
    }
    let asked = Instant::now();
    let running = gauge(&bridge, "bridge_requests_open");
    let waited = asked.elapsed();
    assert!(
        waited < Duration::from_secs(3),
        "the counters waited for a worker thread: {waited:?}"
    );
    // the two reads, and the request that reads the counters
    assert_eq!(running, 3);
}

/// Replays of conflicting writes have their counter, in addition to the error log: frequent replays say that several
/// clients write into the same graph at the same time.
#[test]
fn replayed_writes_are_counted() {
    // GreyCat refuses one write in two as conflicting
    let seen = Arc::new(AtomicU32::new(0));
    let counting = Arc::clone(&seen);
    let (greycat, _) = fake_greycat(move |path, stream| {
        if (path.contains("apply") || path.contains("update"))
            && counting.fetch_add(1, Ordering::SeqCst).is_multiple_of(2)
        {
            let refused =
                b"{\"message\":\"fusion error, concurrent modification of the same key\"}";
            let _ = stream.write_all(format!("HTTP/1.1 400 Bad Request\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n", refused.len()).as_bytes()).and_then(|()| stream.write_all(refused));
            return;
        }
        empty(path, stream);
    });
    let bridge = start(&[
        ("GREYCAT_URL", &greycat),
        ("GREYCAT_WRITE_USER", "w"),
        ("GREYCAT_WRITE_PASSWORD", "x"),
        ("BRIDGE_METRICS_OPEN", "1"),
    ]);
    assert_eq!(gauge(&bridge, "bridge_writes_replayed_total"), 0);
    let update = |path: &str| {
        status_and_text(
            client::post(&format!("{}{path}", bridge.url))
                .set("Content-Type", "application/sparql-update")
                .send_string("INSERT DATA { <http://example.org/s> <http://example.org/p> 1 }"),
        )
        .0
    };
    // through a compute process (the embedded Oxigraph architecture, upload) and through the GreyCat engine (the
    // GreyCat-native architecture): three writes, three replays
    assert_eq!(update("/sparql"), 200);
    assert_eq!(
        status_and_text(
            client::put(&format!("{}/store?graph=http://example.org/g", bridge.url))
                .set("Content-Type", "application/n-triples")
                .send_string("<http://example.org/s> <http://example.org/p> \"a\" .\n")
        )
        .0 / 100,
        2
    );
    assert_eq!(update("/greycat/sparql"), 200);
    assert_eq!(seen.load(Ordering::SeqCst), 6);
    assert_eq!(gauge(&bridge, "bridge_writes_replayed_total"), 3);
}

/// A health check waits for a silent GreyCat when shutdown is requested, with one second to finish. The bridge exits
/// at the shutdown timeout, without waiting for the end of the call to GreyCat, and the cut request has its line.
#[test]
fn stopping_does_not_wait_for_an_admission_that_waits_for_greycat() {
    // GreyCat answers nothing before thirty seconds
    let (mute, calls) = fake_greycat(|path, stream| {
        std::thread::sleep(Duration::from_secs(30));
        empty(path, stream);
    });
    let bridge = start(&[
        ("GREYCAT_URL", &mute),
        ("BRIDGE_SHUTDOWN_GRACE_SECONDS", "1"),
        ("BRIDGE_HEALTH_CHECK_TIMEOUT_SECONDS", "20"),
        ("BRIDGE_LOG_FORMAT", "json"),
    ]);
    let _asking = open(&bridge, b"GET /health HTTP/1.1\r\nHost: x\r\n\r\n");
    // the health check waits for GreyCat: its call has reached the silent fake GreyCat
    until(
        "the health check's call to GreyCat",
        Duration::from_secs(20),
        || !calls.lock().unwrap().is_empty(),
    );
    let asked = Instant::now();
    let (written, code) = log_of(bridge);
    let stopped = asked.elapsed();
    assert!(
        stopped < Duration::from_secs(8),
        "the bridge took {stopped:?} to exit, for a shutdown timeout of one second; its log:\n{written}"
    );
    assert!(
        written.contains("shutdown requested: 1 requests in progress"),
        "{written}"
    );
    let cut = written
        .lines()
        .find(|line| line.contains("\"event\":\"request_cut\""))
        .unwrap_or_else(|| panic!("the cut request has no line: {written}"));
    let cut: serde_json::Value = serde_json::from_str(cut).unwrap();
    assert!(
        cut["id"].as_str().is_some_and(|id| id.starts_with('r'))
            && cut["request"] == "GET /health"
            && cut["reason"].as_str().unwrap().contains("admission"),
        "{cut}"
    );
    assert_eq!(code, Some(1));
}

/// In the GreyCat-native architecture, GreyCat computes and the bridge waits for its response. The worker thread of a
/// read that its client leaves is freed when the client leaves, and the line says 499. Held until GreyCat's response,
/// eight abandoned reads would occupy the eight worker threads for twelve seconds.
#[test]
fn a_read_computed_by_greycat_frees_its_worker_when_its_client_leaves() {
    // GreyCat takes five seconds to answer a read of its engine
    let (greycat, calls) = fake_greycat(|path, stream| {
        if path.contains("query_as") {
            std::thread::sleep(Duration::from_secs(5));
        }
        empty(path, stream);
    });
    let bridge = start(&[
        ("GREYCAT_URL", &greycat),
        ("BRIDGE_CONCURRENT_REQUESTS", "2"),
        ("BRIDGE_TRUSTED_PROXIES", "1"),
        ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
        ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
        ("BRIDGE_METRICS_OPEN", "1"),
        ("BRIDGE_LOG_FORMAT", "json"),
    ]);
    // two reads take both worker threads, then their clients leave
    let reads: Vec<_> = (1..=2)
        .map(|number| open(&bridge, &engine_post(&format!("10.1.0.{number}"))))
        .collect();
    let started = Instant::now();
    while calls
        .lock()
        .unwrap()
        .iter()
        .filter(|(path, _)| path.contains("query_as"))
        .count()
        < 2
    {
        assert!(
            started.elapsed() < patience(),
            "the reads do not reach GreyCat"
        );
        std::thread::sleep(Duration::from_millis(20));
    }
    drop(reads);
    let left = Instant::now();
    // a request from another address, computed by the bridge, finds a worker thread at once
    let asked = Instant::now();
    let (status, _) = status_and_text(
        client::post(&format!("{}/sparql", bridge.url))
            .set("X-Forwarded-For", "10.9.9.9")
            .set("Content-Type", "application/sparql-query")
            .send_string("ASK {}"),
    );
    let waited = asked.elapsed();
    assert_eq!(status, 200);
    assert!(
        waited < Duration::from_secs(3),
        "the request waited {waited:?} for a worker thread"
    );
    // GreyCat is still computing both reads: the bridge logs it, then forgets them once GreyCat has answered
    while gauge(&bridge, "bridge_abandoned_reads") < 2 {
        assert!(
            left.elapsed() < Duration::from_secs(3),
            "the bridge did not see the clients of both reads leave"
        );
        std::thread::sleep(Duration::from_millis(20));
    }
    while gauge(&bridge, "bridge_abandoned_reads") > 0 {
        assert!(
            left.elapsed() < patience(),
            "the abandoned reads do not finish"
        );
        std::thread::sleep(Duration::from_millis(100));
    }
    assert!(
        left.elapsed() > Duration::from_secs(3),
        "GreyCat did not finish its computation"
    );
    // the log says 499 for both reads, through the GreyCat-native architecture, well before GreyCat finishes computing
    let (log, _) = log_of(bridge);
    let lines: Vec<serde_json::Value> = log
        .lines()
        .filter_map(|line| serde_json::from_str::<serde_json::Value>(line).ok())
        .filter(|line| {
            line["event"] == "request"
                && line["client"]
                    .as_str()
                    .is_some_and(|client| client.starts_with("10.1.0."))
        })
        .collect();
    assert_eq!(lines.len(), 2, "{log}");
    for line in &lines {
        assert!(
            line["status"] == 499
                && line["architecture"] == "greycat"
                && line["duration_milliseconds"].as_u64().unwrap() < 3000,
            "{line}"
        );
    }
}
