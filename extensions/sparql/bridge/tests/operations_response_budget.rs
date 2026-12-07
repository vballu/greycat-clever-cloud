//! Integration tests of the bridge's response budget: the real bridge program runs in front of a fake GreyCat.
//! They check that:
//! - a client is served while others drop their large responses and ask again;
//! - the memory of a response is counted without a gap, compression included;
//! - on shutdown, a write whose client has left finishes and has its line, or the bridge says that it cuts it;
//! - an applied write is not logged as 499 because its client has left;
//! - in the embedded Oxigraph architecture, a response larger than a client's share is refused for good;
//! - a computation stopped by its watchdog thread, or whose client leaves, keeps its counters;
//! - with GreyCat down, a write returns 502 like a read;
//! - the `send_cut` line carries the client's address;
//! - a client that would exceed its share is refused at once.
//!
//! The budget rules, without clock or network, have their unit tests (`ops.rs`, `isolate.rs`, `config.rs`); the
//! message of an upload refused for lack of memory is checked in `operations_limits.rs`.

mod client;
mod common;

use common::*;
use std::io::{Read, Write};
use std::process::{Command, Stdio};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::time::{Duration, Instant};

/// A fake GreyCat whose engine returns a text of `size` bytes, made of the bytes of `block` repeated.
fn engine_of(
    size: usize,
    block: Vec<u8>,
) -> impl Fn(&str, &mut std::net::TcpStream) + Send + Sync + 'static {
    move |path, stream| {
        if !path.contains("query_as") {
            return empty(path, stream);
        }
        let _ = stream.write_all(format!("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n\"text/csv\\n", size + 12).as_bytes());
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

/// The number of requests finished with this status, all architectures together, according to `/metrics`.
fn finished_with(bridge: &Bridge, status: u16) -> u64 {
    let counters = client::get(&format!("{}/metrics", bridge.url))
        .call()
        .unwrap()
        .into_string()
        .unwrap();
    let label = format!("status=\"{status}\"}}");
    counters
        .lines()
        .filter(|line| line.starts_with("bridge_requests_total{") && line.contains(&label))
        .filter_map(|line| line.rsplit_once(' ')?.1.parse::<u64>().ok())
        .sum()
}

fn engine_post(address: &str) -> Vec<u8> {
    let text = "SELECT * { ?s ?p ?o }";
    format!("POST /greycat/sparql HTTP/1.1\r\nHost: x\r\nX-Forwarded-For: {address}\r\nContent-Type: application/sparql-query\r\nAccept: text/csv\r\nContent-Length: {}\r\n\r\n{text}", text.len()).into_bytes()
}

/// Several addresses each hold a large response without reading it, drop it after a second and a half (well before
/// the bridge reclaims it) and ask for another at once, twenty times a second while they are refused. Another
/// client, which comes back twice a second, is served all the same. An address that leaves its response unread is
/// set aside: its large responses do not exceed a quarter of the room, and the rest goes to whoever asks for it.
/// Without this, the freed room would always go back to them.
///
/// Nothing waits in the worker threads: the victim is served at once, or refused at once and served when it comes
/// back.
#[test]
fn a_client_is_served_while_others_drop_their_big_answers_and_ask_again() {
    let size = 12 << 20;
    let (greycat, _) = fake_greycat(engine_of(size, vec![b'a'; 64 << 10]));
    // a budget of 64 MiB: 56 for large takes, 16 per client. Four responses of 12 MiB fill it, and six addresses
    // compete for them.
    let bridge = start(&[
        ("GREYCAT_URL", &greycat),
        ("BRIDGE_TRUSTED_PROXIES", "1"),
        ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
        ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
        ("BRIDGE_PENDING_MEMORY_MAX_MIB", "64"),
        ("BRIDGE_CLIENT_CONCURRENCY_LIMIT", "0"),
        ("BRIDGE_METRICS_OPEN", "1"),
    ]);
    let stop = Arc::new(AtomicBool::new(false));
    let attackers: Vec<_> = (1..=6)
        .map(|number| {
            let (address, stop) = (bridge.address.clone(), Arc::clone(&stop));
            std::thread::spawn(move || {
                while !stop.load(Ordering::Relaxed) {
                    let Ok(mut stream) = std::net::TcpStream::connect(&address) else {
                        continue;
                    };
                    let _ = stream.write_all(&engine_post(&format!("10.0.0.{number}")));
                    let mut head = [0u8; 12];
                    let _ = stream.set_read_timeout(Some(Duration::from_secs(10)));
                    if stream.read_exact(&mut head).is_ok() && &head == b"HTTP/1.1 200" {
                        // served: holds it without reading the rest, then drops it and starts again
                        std::thread::sleep(Duration::from_millis(1500));
                    } else {
                        std::thread::sleep(Duration::from_millis(50));
                    }
                }
            })
        })
        .collect();
    // the budget fills up
    let started = Instant::now();
    while gauge(&bridge, "bridge_pending_memory_bytes") < 40 << 20 {
        assert!(
            started.elapsed() < patience(),
            "the budget does not fill up"
        );
        std::thread::sleep(Duration::from_millis(50));
    }
    // the victim asks for the same response five times, and comes back twice a second while it is refused
    let mut waits = Vec::new();
    for _ in 0..5 {
        let asked = Instant::now();
        let served = loop {
            // (read byte by byte: the tests' HTTP client does not return a text larger than 10 MiB)
            match client::post(&format!("{}/greycat/sparql", bridge.url))
                .set("X-Forwarded-For", "10.9.9.9")
                .set("Accept", "text/csv")
                .set("Content-Type", "application/sparql-query")
                .send_string("SELECT * { ?s ?p ?o }")
            {
                Ok(response) => {
                    break std::io::copy(&mut response.into_reader(), &mut std::io::sink())
                        .unwrap_or(0) as usize
                        == size;
                }
                Err(client::Error::Status(503, _)) => {}
                Err(e) => panic!("no response: {e}"),
            }
            if asked.elapsed() > Duration::from_secs(12) {
                break false;
            }
            std::thread::sleep(Duration::from_millis(500));
        };
        waits.push((served, asked.elapsed().as_millis()));
    }
    stop.store(true, Ordering::Relaxed);
    for attacker in attackers {
        attacker.join().unwrap();
    }
    assert!(
        waits.iter().all(|(served, _)| *served),
        "the victim is not served on every request within twelve seconds: {waits:?}"
    );
    // and the bridge cut no send for that: the room came from those who dropped it
    assert_eq!(gauge(&bridge, "bridge_sends_cut_total"), 0);
}

/// Bytes that gzip hardly reduces: base64 drawn from a pseudo-random sequence.
fn incompressible(size: usize) -> Vec<u8> {
    let alphabet = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut state = 0x2545_f491_4f6c_dd1du64;
    (0..size)
        .map(|_| {
            state ^= state << 13;
            state ^= state >> 7;
            state ^= state << 17;
            alphabet[(state >> 32) as usize % 64]
        })
        .collect()
}

fn resident_mib(bridge: &Bridge) -> u64 {
    let printed = Command::new("ps")
        .args(["-o", "rss=", "-p", &bridge.child.id().to_string()])
        .output()
        .unwrap();
    String::from_utf8_lossy(&printed.stdout)
        .trim()
        .parse::<u64>()
        .unwrap_or(0)
        >> 10
}

/// In the GreyCat-native architecture, the room of a response follows it from reading to sending, compression
/// included. A response that gave back its room at the end of reading, was compressed outside any count (the original
/// and its copy), then took room again for its copy, would let eight requests compressed at once hold far more than
/// the budget.
#[test]
fn the_memory_of_an_answer_is_counted_from_its_reading_to_its_sending_compression_included() {
    let size = 14 << 20;
    let (greycat, _) = fake_greycat(engine_of(size, incompressible(1 << 20)));
    // a budget of 64 MiB: eight worker threads, sixteen compressed requests of 14 MiB from sixteen addresses
    let bridge = start(&[
        ("GREYCAT_URL", &greycat),
        ("BRIDGE_TRUSTED_PROXIES", "1"),
        ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
        ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
        ("BRIDGE_PENDING_MEMORY_MAX_MIB", "64"),
        ("BRIDGE_CLIENT_CONCURRENCY_LIMIT", "0"),
        ("BRIDGE_METRICS_OPEN", "1"),
    ]);
    let before = resident_mib(&bridge);
    let (most_held, most_resident, done) = (
        Arc::new(AtomicUsize::new(0)),
        Arc::new(AtomicUsize::new(0)),
        Arc::new(AtomicBool::new(false)),
    );
    let watching = {
        let (most_held, most_resident, done) = (
            Arc::clone(&most_held),
            Arc::clone(&most_resident),
            Arc::clone(&done),
        );
        let (url, pid) = (bridge.url.clone(), bridge.child.id().to_string());
        std::thread::spawn(move || {
            while !done.load(Ordering::Relaxed) {
                if let Ok(counters) = client::get(&format!("{url}/metrics"))
                    .call()
                    .map(|response| response.into_string().unwrap_or_default())
                {
                    let held: usize = counters
                        .lines()
                        .find_map(|line| line.strip_prefix("bridge_pending_memory_bytes "))
                        .and_then(|value| value.trim().parse().ok())
                        .unwrap_or(0);
                    most_held.fetch_max(held, Ordering::Relaxed);
                }
                let printed = Command::new("ps")
                    .args(["-o", "rss=", "-p", &pid])
                    .output()
                    .unwrap();
                most_resident.fetch_max(
                    String::from_utf8_lossy(&printed.stdout)
                        .trim()
                        .parse::<usize>()
                        .unwrap_or(0)
                        >> 10,
                    Ordering::Relaxed,
                );
                std::thread::sleep(Duration::from_millis(10));
            }
        })
    };
    let asking: Vec<_> = (1..=16)
        .map(|number| {
            let address = bridge.address.clone();
            std::thread::spawn(move || {
                // the request is written by hand: the tests' HTTP client would decompress silently. Refused
                // for lack of room, it comes back, as the refusal advises.
                let text = "SELECT * { ?s ?p ?o }";
                let asked = Instant::now();
                loop {
                    let mut stream = std::net::TcpStream::connect(&address).unwrap();
                    stream.write_all(format!("POST /greycat/sparql HTTP/1.1\r\nHost: x\r\nX-Forwarded-For: 10.0.1.{number}\r\nContent-Type: application/sparql-query\r\nAccept: text/csv\r\nAccept-Encoding: gzip\r\nConnection: close\r\nContent-Length: {}\r\n\r\n{text}", text.len()).as_bytes()).unwrap();
                    stream.set_read_timeout(Some(patience())).unwrap();
                    let mut raw = Vec::new();
                    let _ = stream.read_to_end(&mut raw);
                    let head = String::from_utf8_lossy(&raw[..raw.len().min(12)]).into_owned();
                    if head != "HTTP/1.1 503" || asked.elapsed() > patience() {
                        break (head, raw.len());
                    }
                    std::thread::sleep(Duration::from_millis(300));
                }
            })
        })
        .collect();
    let answers: Vec<(String, usize)> = asking
        .into_iter()
        .map(|asked| asked.join().unwrap())
        .collect();
    done.store(true, Ordering::Relaxed);
    watching.join().unwrap();
    // all end up served: those without room are refused, and come back
    let served = answers
        .iter()
        .filter(|(head, length)| head == "HTTP/1.1 200" && *length > 8 << 20)
        .count();
    assert_eq!(served, 16, "{answers:?}");
    // the gauge never exceeds the budget, and the bridge holds hardly more than what it says
    let (held, resident) = (
        most_held.load(Ordering::Relaxed) >> 20,
        most_resident.load(Ordering::Relaxed) as u64,
    );
    assert!(held <= 64, "gauge at {held} MiB for a budget of 64");
    assert!(
        resident < before + 64 + 60,
        "bridge at {resident} MiB (at rest: {before}) for a budget of 64 MiB, gauge peaking at {held} MiB"
    );
}

/// A fake GreyCat that takes `seconds` to apply a write.
fn slow_writes(seconds: f32) -> impl Fn(&str, &mut std::net::TcpStream) + Send + Sync + 'static {
    move |path, stream| {
        if path.contains("update") || path.contains("apply") {
            std::thread::sleep(Duration::from_secs_f32(seconds));
        }
        empty(path, stream);
    }
}

fn written(calls: &Calls) -> usize {
    calls
        .lock()
        .unwrap()
        .iter()
        .filter(|(path, _)| path.contains("update") || path.contains("apply"))
        .count()
}

/// An update whose client has left no longer has a connection. On shutdown, the bridge waits for what its worker
/// threads hold, or says what it cuts. If it looked only at its connections, it would say "all requests in progress
/// have finished" and exit with code 0 while the update is still running, without a log line.
#[test]
fn stopping_waits_for_a_write_whose_client_is_gone_or_says_it_cuts_it() {
    let update = |bridge: &Bridge| {
        let gone = client::post(&format!("{}/greycat/sparql", bridge.url))
            .timeout(Duration::from_millis(500))
            .set("Content-Type", "application/sparql-update")
            .send_string("INSERT DATA { <http://example.org/s> <http://example.org/p> \"c\" }");
        assert!(
            gone.is_err(),
            "the client was meant to leave before the response"
        );
    };
    // GreyCat applies in two seconds, the bridge has thirty seconds to shut down: it waits, and the request has its line
    let (greycat, calls) = fake_greycat(slow_writes(2.0));
    let bridge = start(&[
        ("GREYCAT_URL", &greycat),
        ("GREYCAT_WRITE_USER", "w"),
        ("GREYCAT_WRITE_PASSWORD", "x"),
        ("BRIDGE_LOG_FORMAT", "json"),
    ]);
    update(&bridge);
    let stopped = Instant::now();
    let (written_log, code) = log_of(bridge);
    assert!(
        stopped.elapsed() > Duration::from_secs(1),
        "the bridge exited in {:?}, before the end of the write",
        stopped.elapsed()
    );
    assert_eq!(written(&calls), 1);
    let line = written_log
        .lines()
        .find(|line| line.contains("\"kind\":\"update\""))
        .unwrap_or_else(|| panic!("the write in progress at shutdown has no line: {written_log}"));
    assert!(
        line.contains("\"status\":200") || line.contains("\"status\":204"),
        "{line}"
    );
    assert!(
        written_log.contains("all requests in progress have finished") && code == Some(0),
        "{code:?} {written_log}"
    );
    // GreyCat applies in six seconds, the bridge has only one: it says what it cuts, and exits with code 1
    let (greycat, _) = fake_greycat(slow_writes(6.0));
    let mut bridge = start_with(
        &[
            ("GREYCAT_URL", &greycat),
            ("GREYCAT_WRITE_USER", "w"),
            ("GREYCAT_WRITE_PASSWORD", "x"),
            ("BRIDGE_SHUTDOWN_GRACE_SECONDS", "1"),
        ],
        Stdio::piped,
    );
    update(&bridge);
    Command::new("kill")
        .args(["-TERM", &bridge.child.id().to_string()])
        .status()
        .unwrap();
    let (mut said, mut errors) = (String::new(), String::new());
    bridge
        .child
        .stdout
        .take()
        .unwrap()
        .read_to_string(&mut said)
        .unwrap();
    bridge
        .child
        .stderr
        .take()
        .unwrap()
        .read_to_string(&mut errors)
        .unwrap();
    assert_eq!(
        bridge.child.wait().unwrap().code(),
        Some(1),
        "{said} {errors}"
    );
    assert!(
        !said.contains("all requests in progress have finished"),
        "{said}"
    );
    assert!(
        errors.contains("cut while being handled (POST /sparql)"),
        "{errors}"
    );
}

/// In the embedded Oxigraph architecture, a request that may write runs to its end when its client leaves, and the
/// log says what happened. Killing its compute process during the call to GreyCat would get it logged as 499 although
/// GreyCat applies it all the same.
#[test]
fn a_write_whose_client_leaves_is_told_as_what_greycat_did() {
    let (greycat, calls) = fake_greycat(slow_writes(1.5));
    let bridge = start(&[
        ("GREYCAT_URL", &greycat),
        ("GREYCAT_WRITE_USER", "w"),
        ("GREYCAT_WRITE_PASSWORD", "x"),
        ("BRIDGE_LOG_FORMAT", "json"),
        ("BRIDGE_METRICS_OPEN", "1"),
    ]);
    let leave = |request: client::Request, kind: &str, body: &str| {
        assert!(
            request
                .timeout(Duration::from_millis(500))
                .set("Content-Type", kind)
                .send_string(body)
                .is_err()
        )
    };
    leave(
        client::put(&format!("{}/store?graph=http://example.org/ga", bridge.url)),
        "application/n-triples",
        "<http://example.org/s> <http://example.org/p> \"a\" .",
    );
    // The writes of the embedded Oxigraph architecture go through one at a time (write lock): the second is sent when
    // the first has finished. Sent earlier, it would wait for the lock, and its client would leave during the wait:
    // nothing would be written (see `tests/write_lock.rs`).
    let asked = Instant::now();
    while gauge(&bridge, "bridge_requests_processing") > 0 {
        assert!(
            asked.elapsed() < patience(),
            "the first write does not finish"
        );
        std::thread::sleep(Duration::from_millis(20));
    }
    leave(
        client::post(&format!("{}/sparql", bridge.url)),
        "application/sparql-update",
        "INSERT DATA { <http://example.org/s> <http://example.org/p> \"b\" }",
    );
    // a read, for its part, is always interrupted when its client leaves
    let (mute, _) = fake_greycat(|path, stream| {
        if path.contains("scan") {
            std::thread::sleep(Duration::from_secs(20))
        } else {
            empty(path, stream)
        }
    });
    let reading = start(&[
        ("GREYCAT_URL", &mute),
        ("BRIDGE_METRICS_OPEN", "1"),
        ("BRIDGE_LOG_FORMAT", "json"),
    ]);
    assert!(
        client::post(&format!("{}/sparql", reading.url))
            .timeout(Duration::from_millis(500))
            .set("Content-Type", "application/sparql-query")
            .send_string("SELECT * { ?s ?p ?o }")
            .is_err()
    );
    until(
        "the abandoned read finished with 499",
        Duration::from_secs(20),
        || finished_with(&reading, 499) >= 1,
    );
    let (read_log, _) = log_of(reading);
    assert!(
        read_log
            .lines()
            .any(|line| line.contains("\"kind\":\"query\"") && line.contains("\"status\":499")),
        "{read_log}"
    );
    // both writes finish, and the log gives their real status
    let (written_log, code) = log_of(bridge);
    assert_eq!((written(&calls), code), (2, Some(0)));
    let lines: Vec<&str> = written_log
        .lines()
        .filter(|line| {
            line.contains("\"kind\":\"graph_write\"") || line.contains("\"kind\":\"update\"")
        })
        .collect();
    assert_eq!(lines.len(), 2, "{written_log}");
    assert!(
        lines
            .iter()
            .all(|line| !line.contains("\"status\":499") && (line.contains("\"status\":20"))),
        "{lines:?}"
    );
}

/// In the embedded Oxigraph architecture, a response larger than a client's share is refused for good, as in the
/// GreyCat-native architecture, and not with "503, come back in a moment", on every attempt and endlessly.
#[test]
fn an_answer_bigger_than_the_share_of_a_client_is_refused_for_good_by_the_embedded_architecture() {
    // a budget of 8 MiB: a client's share is 2 MiB, the response is more than 3
    let bridge = start(&[
        ("BRIDGE_PENDING_MEMORY_MAX_MIB", "8"),
        ("BRIDGE_LOG_FORMAT", "json"),
    ]);
    for _ in 0..2 {
        let result = client::post(&format!("{}/sparql", bridge.url))
            .set("Accept", "text/csv")
            .set("Content-Type", "application/sparql-query")
            .send_string(&square(650));
        let retry = match &result {
            Ok(response) | Err(client::Error::Status(_, response)) => {
                response.header("Retry-After").map(str::to_owned)
            }
            Err(e) => panic!("no response: {e}"),
        };
        let (status, text) = status_and_text(result);
        assert_eq!(
            (status, retry),
            (500, None),
            "{}",
            &text[..text.len().min(300)]
        );
        assert!(
            text.contains("BRIDGE_PENDING_MEMORY_MAX_MIB")
                && text.contains("2097152")
                && text.contains("bridge limit exceeded"),
            "{text}"
        );
    }
    // a response under the share goes through
    let (status, text) = status_and_text(
        client::post(&format!("{}/sparql", bridge.url))
            .set("Accept", "text/csv")
            .set("Content-Type", "application/sparql-query")
            .send_string(&square(300)),
    );
    assert!(
        status == 200 && text.len() > 64 << 10,
        "{status} {}",
        text.len()
    );
    let (written_log, _) = log_of(bridge);
    assert_eq!(
        written_log
            .lines()
            .filter(|line| line.contains("\"status\":500")
                && line.contains("\"architecture\":\"oxigraph\""))
            .count(),
        2,
        "{written_log}"
    );
}

/// A computation stopped by the watchdog thread of its process (memory, duration), or whose client leaves, is logged
/// with its real counters, not with 0 calls to GreyCat and 0 triples read: the stopped thread is not the only one
/// that knows them.
#[test]
fn a_computation_stopped_by_its_guard_or_left_by_its_client_keeps_its_counters() {
    // a GreyCat with endless pages: 500 triples per page, and always a next page
    let rows: Vec<String> = (0..500).map(|i| format!("{{\"g\": \"default\", \"s\": \"<http://example.org/s{i}>\", \"p\": \"<http://example.org/p>\", \"o\": \"\\\"value {i} {}\\\"\"}}", "x".repeat(100))).collect();
    let page = format!("{{\"rows\": [{}], \"next\": \"more\"}}", rows.join(",")).into_bytes();
    let (greycat, _) = fake_greycat(move |path, stream| {
        if path.contains("scan") {
            json(stream, &page)
        } else {
            empty(path, stream)
        }
    });
    let counters_of = |written_log: &str, status: u16| -> (u64, u64) {
        let line = written_log
            .lines()
            .find(|line| {
                line.contains("\"kind\":\"query\"")
                    && line.contains(&format!("\"status\":{status}"))
            })
            .unwrap_or_else(|| panic!("no {status} line: {written_log}"));
        let line: serde_json::Value = serde_json::from_str(line).unwrap();
        assert_eq!(line["architecture"], "oxigraph", "{line}");
        (
            line["greycat_calls"].as_u64().unwrap(),
            line["triples_read"].as_u64().unwrap(),
        )
    };
    // a sort that exceeds the memory of a request: stopped by the watchdog thread
    let bridge = start(&[
        ("GREYCAT_URL", &greycat),
        ("BRIDGE_REQUEST_MEMORY_MAX_MIB", "16"),
        ("BRIDGE_LOG_FORMAT", "json"),
    ]);
    let (status, text) = status_and_text(
        client::post(&format!("{}/sparql", bridge.url))
            .set("Content-Type", "application/sparql-query")
            .send_string("SELECT * { ?s ?p ?o } ORDER BY ?o ?s"),
    );
    assert!(
        status == 500 && text.contains("BRIDGE_REQUEST_MEMORY_MAX_MIB"),
        "{status} {text}"
    );
    let (calls, rows) = counters_of(&log_of(bridge).0, 500);
    assert!(calls >= 10 && rows >= 5000, "{calls} calls, {rows} triples");
    // the same endless read, stopped at its maximum duration
    let bridge = start(&[
        ("GREYCAT_URL", &greycat),
        ("BRIDGE_REQUEST_MEMORY_MAX_MIB", "0"),
        ("BRIDGE_REQUEST_TIMEOUT_SECONDS", "1"),
        ("BRIDGE_LOG_FORMAT", "json"),
    ]);
    let (status, _) = status_and_text(
        client::post(&format!("{}/sparql", bridge.url))
            .set("Content-Type", "application/sparql-query")
            .send_string("SELECT (COUNT(*) AS ?n) { ?s ?p ?o }"),
    );
    assert_eq!(status, 504);
    let (calls, rows) = counters_of(&log_of(bridge).0, 504);
    assert!(calls >= 1 && rows >= 500, "{calls} calls, {rows} triples");
    // the same again, which its client leaves after one second
    let bridge = start(&[
        ("GREYCAT_URL", &greycat),
        ("BRIDGE_REQUEST_MEMORY_MAX_MIB", "0"),
        ("BRIDGE_METRICS_OPEN", "1"),
        ("BRIDGE_LOG_FORMAT", "json"),
    ]);
    assert!(
        client::post(&format!("{}/sparql", bridge.url))
            .timeout(Duration::from_secs(1))
            .set("Content-Type", "application/sparql-query")
            .send_string("SELECT (COUNT(*) AS ?n) { ?s ?p ?o }")
            .is_err()
    );
    until(
        "the abandoned computation finished with 499",
        Duration::from_secs(20),
        || finished_with(&bridge, 499) >= 1,
    );
    let (calls, rows) = counters_of(&log_of(bridge).0, 499);
    assert!(calls >= 1 && rows >= 500, "{calls} calls, {rows} triples");
}

/// With GreyCat down, a write returns 502 like a read, and not 500, as if the bridge were at fault.
#[test]
fn a_greycat_that_is_down_is_a_502_for_a_write_as_for_a_read() {
    // (no GreyCat: its address points to a closed port)
    let bridge = start(&[
        ("GREYCAT_WRITE_USER", "w"),
        ("GREYCAT_WRITE_PASSWORD", "x"),
        ("BRIDGE_METRICS_OPEN", "1"),
    ]);
    let turtle = "<http://example.org/s> <http://example.org/p> \"a\" .";
    let asked = [
        (
            "read through /sparql",
            client::post(&format!("{}/sparql", bridge.url))
                .set("Content-Type", "application/sparql-query")
                .send_string("SELECT * { ?s ?p ?o }"),
        ),
        (
            "read of a graph",
            client::get(&format!("{}/store?default", bridge.url)).call(),
        ),
        (
            "update",
            client::post(&format!("{}/sparql", bridge.url))
                .set("Content-Type", "application/sparql-update")
                .send_string("INSERT DATA { <http://example.org/s> <http://example.org/p> 1 }"),
        ),
        (
            "upload into the default graph",
            client::put(&format!("{}/store?default", bridge.url))
                .set("Content-Type", "application/n-triples")
                .send_string(turtle),
        ),
        (
            "upload into a named graph",
            client::put(&format!("{}/store?graph=http://example.org/g", bridge.url))
                .set("Content-Type", "application/n-triples")
                .send_string(turtle),
        ),
        (
            "upload, GreyCat-native architecture",
            client::post(&format!("{}/greycat/store?default", bridge.url))
                .set("Content-Type", "application/n-triples")
                .send_string(turtle),
        ),
        (
            "deletion of a graph",
            client::delete(&format!("{}/store?default", bridge.url)).call(),
        ),
    ];
    for (what, result) in asked {
        let (status, text) = status_and_text(result);
        assert_eq!(status, 502, "{what}: {text}");
    }
    // An update of the GreyCat-native architecture too. It may have gone through without a response: GreyCat may still
    // apply it, under the slice of the quota reserved for it (a sixteenth, 4 MiB at the default). That slice therefore
    // counts in full, with the body (64 KiB at least).
    let counted = || gauge(&bridge, "bridge_write_bytes_total{kind=\"anonymous\"}");
    let before = counted();
    let (status, text) = status_and_text(
        client::post(&format!("{}/greycat/sparql", bridge.url))
            .set("Content-Type", "application/sparql-update")
            .send_string("INSERT DATA { <http://example.org/s> <http://example.org/p> 1 }"),
    );
    assert_eq!(status, 502, "update, GreyCat-native architecture: {text}");
    assert_eq!(counted() - before, (64 << 10) + (4 << 20));
}

/// The `send_cut` line carries the client's address, which the line of its request carries, and not that of the
/// connection (the proxy's).
#[test]
fn a_cut_send_is_told_with_the_address_of_the_client() {
    let (greycat, _) = fake_greycat(engine_of(12 << 20, vec![b'a'; 64 << 10]));
    let bridge = start(&[
        ("GREYCAT_URL", &greycat),
        ("BRIDGE_TRUSTED_PROXIES", "1"),
        ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
        ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
        ("BRIDGE_SEND_RATE_GRACE_SECONDS", "1"),
        ("BRIDGE_METRICS_OPEN", "1"),
        ("BRIDGE_LOG_FORMAT", "json"),
    ]);
    let mut deaf = open(&bridge, &engine_post("203.0.113.7"));
    // Two states awaited one after the other: the response held for the deaf client, then its send cut. On a
    // saturated machine, a single wait for both may not be enough, and would not say which one is missing.
    // The first depends on the speed of the machine (fake GreyCat, 12 MiB to read); the second only on the
    // bridge's timeouts (write timeout of one second, a margin of three timeouts).
    let started = Instant::now();
    while gauge(&bridge, "bridge_pending_memory_bytes") == 0
        && gauge(&bridge, "bridge_sends_cut_total") == 0
    {
        if started.elapsed() > patience() {
            deaf.set_nonblocking(true).unwrap();
            let mut head = [0u8; 64];
            let read = deaf
                .read(&mut head)
                .map(|length| String::from_utf8_lossy(&head[..length]).into_owned());
            panic!(
                "no response held for the deaf client after {:?}: {read:?}",
                started.elapsed()
            );
        }
        std::thread::sleep(Duration::from_millis(100));
    }
    let held = Instant::now();
    while gauge(&bridge, "bridge_sends_cut_total") == 0 {
        assert!(
            held.elapsed() < patience(),
            "the send that does not move is not cut, {:?} after its response was held",
            held.elapsed()
        );
        std::thread::sleep(Duration::from_millis(100));
    }
    drop(deaf);
    let (written_log, _) = log_of(bridge);
    let cut = written_log
        .lines()
        .find(|line| line.contains("\"event\":\"send_cut\""))
        .expect("no send_cut line");
    let cut: serde_json::Value = serde_json::from_str(cut).unwrap();
    assert_eq!(cut["client"], "203.0.113.7", "{cut}");
    let request = written_log
        .lines()
        .find(|line| {
            line.contains(&format!("\"id\":\"{}\"", cut["id"].as_str().unwrap()))
                && line.contains("\"event\":\"request\"")
        })
        .unwrap();
    assert!(request.contains("\"client\":\"203.0.113.7\""), "{request}");
}

/// What the bridge keeps for a client stays its share: a take that would exceed it is refused at once, and the
/// refusal says when to come back.
#[test]
fn a_client_over_its_share_is_refused_at_once_and_told_when_to_come_back() {
    let (greycat, _) = fake_greycat(engine_of(12 << 20, vec![b'a'; 64 << 10]));
    let bridge = start(&[
        ("GREYCAT_URL", &greycat),
        ("BRIDGE_TRUSTED_PROXIES", "1"),
        ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
        ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
        ("BRIDGE_PENDING_MEMORY_MAX_MIB", "64"),
        ("BRIDGE_CLIENT_CONCURRENCY_LIMIT", "0"),
        ("BRIDGE_METRICS_OPEN", "1"),
    ]);
    let _deaf = open(&bridge, &engine_post("10.0.0.1"));
    let started = Instant::now();
    while gauge(&bridge, "bridge_pending_memory_bytes") < 12 << 20 {
        assert!(
            started.elapsed() < patience(),
            "the budget does not fill up"
        );
        std::thread::sleep(Duration::from_millis(50));
    }
    let asked = Instant::now();
    let result = client::post(&format!("{}/greycat/sparql", bridge.url))
        .set("X-Forwarded-For", "10.0.0.1")
        .set("Accept", "text/csv")
        .set("Content-Type", "application/sparql-query")
        .send_string("SELECT * { ?s ?p ?o }");
    let retry = match &result {
        Ok(response) | Err(client::Error::Status(_, response)) => {
            response.header("Retry-After").map(str::to_owned)
        }
        Err(e) => panic!("no response: {e}"),
    };
    let (status, text) = status_and_text(result);
    assert_eq!((status, retry.as_deref()), (503, Some("2")), "{text}");
    assert!(
        asked.elapsed() < Duration::from_secs(4),
        "{:?}",
        asked.elapsed()
    );
}
