//! Integration tests of the bridge's refusals and shutdown: the real bridge program runs in front of a fake GreyCat.
//! They check that:
//! - a refusal for lack of memory never holds a worker thread, and a large body is not refused because another
//!   request lacks room;
//! - a read never receives the status of a refused write;
//! - a read sent as a form is stopped when its client leaves;
//! - on shutdown, the bridge counts and names what it cuts, whether a request being handled or a response not yet sent;
//! - a GreyCat that answers nonsense is a 502, and a slow GreyCat is not a malformed request;
//! - a body larger than a client's share is refused for good;
//! - the bridge ignores the signal it sends to its compute processes.
//!
//! The budget rules, without clock or network, have their unit tests in `ops.rs`.

mod client;
mod common;

use common::*;
use std::io::{Read, Write};
use std::process::{Command, Stdio};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};

const TEXT: &str = "SELECT * { ?s ?p ?o }";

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

fn engine_post(address: &str) -> Vec<u8> {
    format!("POST /greycat/sparql HTTP/1.1\r\nHost: x\r\nX-Forwarded-For: {address}\r\nContent-Type: application/sparql-query\r\nAccept: text/csv\r\nContent-Length: {}\r\n\r\n{TEXT}", TEXT.len()).into_bytes()
}

/// A refusal for lack of room is immediate, and shuts out nothing else. A large response without room that waited in
/// a worker thread before being refused would let four addresses holding the budget by reading slowly, and others
/// asking again for large responses, occupy every worker: a small request would then wait five to ten seconds, and
/// every large upload would be refused.
#[test]
fn a_refusal_for_lack_of_memory_holds_no_worker_and_refuses_no_one_else() {
    let size = 13 << 20;
    let (greycat, calls) = fake_greycat(engine_of(size));
    // only two worker threads, a budget of 64 MiB: four responses of 13 MiB fill it
    let bridge = start(&[
        ("GREYCAT_URL", &greycat),
        ("GREYCAT_WRITE_USER", "w"),
        ("GREYCAT_WRITE_PASSWORD", "x"),
        ("BRIDGE_CONCURRENT_REQUESTS", "2"),
        ("BRIDGE_TRUSTED_PROXIES", "1"),
        ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
        ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
        ("BRIDGE_PENDING_MEMORY_MAX_MIB", "64"),
        ("BRIDGE_CLIENT_CONCURRENCY_LIMIT", "0"),
        ("BRIDGE_METRICS_OPEN", "1"),
    ]);
    let stop = Arc::new(AtomicBool::new(false));
    // four addresses hold their response by reading it at 256 KiB per second, well above the minimum rate
    let holders: Vec<_> = (1..=4)
        .map(|number| {
            let (address, stop) = (bridge.address.clone(), Arc::clone(&stop));
            std::thread::spawn(move || {
                let mut stream = std::net::TcpStream::connect(&address).unwrap();
                stream
                    .write_all(&engine_post(&format!("10.1.0.{number}")))
                    .unwrap();
                let mut part = vec![0u8; 64 << 10];
                while !stop.load(Ordering::Relaxed)
                    && stream.read(&mut part).is_ok_and(|read| read > 0)
                {
                    std::thread::sleep(Duration::from_millis(250));
                }
            })
        })
        .collect();
    let started = Instant::now();
    while gauge(&bridge, "bridge_pending_memory_bytes") < (4 * 13) << 20 {
        assert!(
            started.elapsed() < patience(),
            "the budget does not fill up"
        );
        std::thread::sleep(Duration::from_millis(50));
    }
    // four other addresses keep asking for the same large response: there is no room for it
    let all_refused = Arc::new(std::sync::atomic::AtomicU32::new(0));
    let asking: Vec<_> = (1..=4)
        .map(|number| {
            let (url, stop, all_refused) = (
                bridge.url.clone(),
                Arc::clone(&stop),
                Arc::clone(&all_refused),
            );
            std::thread::spawn(move || {
                let (mut refused, mut longest) = (0u32, Duration::ZERO);
                while !stop.load(Ordering::Relaxed) {
                    let asked = Instant::now();
                    let result = client::post(&format!("{url}/greycat/sparql"))
                        .set("X-Forwarded-For", &format!("10.2.0.{number}"))
                        .set("Accept", "text/csv")
                        .set("Content-Type", "application/sparql-query")
                        .send_string(TEXT);
                    if matches!(result, Err(client::Error::Status(503, _))) {
                        refused += 1;
                        longest = longest.max(asked.elapsed());
                        all_refused.fetch_add(1, Ordering::Relaxed);
                    }
                    std::thread::sleep(Duration::from_millis(100));
                }
                (refused, longest)
            })
        })
        .collect();
    // the large requests are already refused when the victim starts
    until(
        "four refusals of the large requests",
        Duration::from_secs(20),
        || all_refused.load(Ordering::Relaxed) >= 4,
    );
    // meanwhile, the victim is served as if nothing were happening: small requests, and uploads of 3 MiB
    let document: String = (0..23_000)
        .map(|i| {
            format!(
                "<http://example.org/s{i}> <http://example.org/p> \"{}\" .\n",
                "x".repeat(100)
            )
        })
        .collect();
    let (mut slowest, mut stored) = (Duration::ZERO, Vec::new());
    for round in 0..12 {
        let asked = Instant::now();
        let (status, _) = status_and_text(
            client::post(&format!("{}/sparql", bridge.url))
                .set("X-Forwarded-For", "10.9.9.9")
                .set("Content-Type", "application/sparql-query")
                .send_string("ASK {}"),
        );
        assert_eq!(status, 200);
        slowest = slowest.max(asked.elapsed());
        if round % 4 == 0 {
            stored.push(
                status_and_text(
                    client::put(&format!("{}/store?default", bridge.url))
                        .set("X-Forwarded-For", "10.9.9.8")
                        .set("Content-Type", "application/n-triples")
                        .send_string(&document),
                )
                .0,
            );
        }
        std::thread::sleep(Duration::from_millis(200));
    }
    stop.store(true, Ordering::Relaxed);
    let refusals: Vec<(u32, Duration)> = asking
        .into_iter()
        .map(|asked| asked.join().unwrap())
        .collect();
    for holder in holders {
        holder.join().unwrap();
    }
    // the large requests are indeed refused, and at once
    assert!(
        refusals
            .iter()
            .all(|(refused, longest)| *refused >= 3 && *longest < Duration::from_secs(4)),
        "{refusals:?}"
    );
    // no small request waited for a worker thread, no upload was refused
    assert!(
        slowest < Duration::from_secs(4),
        "slowest small request: {slowest:?}"
    );
    assert_eq!(stored, [204, 204, 204]);
    assert_eq!(applied(&calls), 3);
}

/// A fake GreyCat that answers every read or write call with `status` and `body`.
fn answering(
    status: u16,
    body: &'static str,
) -> impl Fn(&str, &mut std::net::TcpStream) + Send + Sync + 'static {
    move |path, stream| {
        if path.contains("query_as")
            || path.contains("scan")
            || path.contains("update")
            || path.contains("apply")
        {
            let _ = stream.write_all(format!("HTTP/1.1 {status} X\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{body}", body.len()).as_bytes());
        } else {
            empty(path, stream);
        }
    }
}

/// A read that GreyCat refuses to parse, or that fails, with the words of a refused write, receives neither 503 nor
/// 409 nor "nothing was written". These refusals are recognised only for a call that writes.
#[test]
fn a_read_never_gets_the_status_of_a_refused_write() {
    let held = "{\"message\":\"graph <urn:g> is held by a bulk load (sorted set 7): it is closed to writes until the load ends\"}";
    for (status, body, read, written) in [
        (400, held, 400, 503),
        (
            400,
            // a native write conflict of GreyCat, which it answers 400 with its message
            "{\"message\":\"fusion error, concurrent modification of the same key\",\"stack\":[]}",
            400,
            409,
        ),
    ] {
        let (greycat, _) = fake_greycat(answering(status, body));
        let bridge = start(&[
            ("GREYCAT_URL", &greycat),
            ("GREYCAT_WRITE_USER", "w"),
            ("GREYCAT_WRITE_PASSWORD", "x"),
        ]);
        // the reads, through both architectures and through the Graph Store protocol
        for path in ["/greycat/sparql", "/sparql", "/store?default"] {
            let result = if path.starts_with("/store") {
                client::get(&format!("{}{path}", bridge.url)).call()
            } else {
                client::post(&format!("{}{path}", bridge.url))
                    .set("Content-Type", "application/sparql-query")
                    .send_string(TEXT)
            };
            let retry = match &result {
                Ok(response) | Err(client::Error::Status(_, response)) => {
                    response.header("Retry-After").map(str::to_owned)
                }
                Err(e) => panic!("no response: {e}"),
            };
            let (got, text) = status_and_text(result);
            assert!(
                got != 503 && got != 409 && retry.is_none(),
                "read through {path}, GreyCat {status}: {got} {text}"
            );
            assert!(
                !text.contains("nothing was written"),
                "read through {path}: {text}"
            );
            if path == "/greycat/sparql" {
                assert_eq!(got, read, "{text}");
            }
        }
        // the write, for its part, always receives its refusal
        let (got, text) = status_and_text(
            client::post(&format!("{}/greycat/sparql", bridge.url))
                .set("Content-Type", "application/sparql-update")
                .send_string("INSERT DATA { <http://example.org/s> <http://example.org/p> 1 }"),
        );
        assert!(
            got == written && text.contains("nothing was written"),
            "write, GreyCat {status}: {got} {text}"
        );
    }
}

/// GreyCat's own deadline (`GREYCAT_REQUEST_TTL`) stops a read of an update in the embedded Oxigraph architecture:
/// GreyCat answers `scan` with 503 and its own body. Nothing of the update has left, and the client receives
/// 504, without being told that the write may have gone through.
#[test]
fn greycat_s_own_deadline_during_a_read_of_an_embedded_update_gives_504() {
    let timeout = concat!(
        r#"{"message":"timeout","stack":"#,
        r#"[{"module":"sparql_api","function":"scan","line":5,"column":56}]}"#
    );
    let (greycat, _) = fake_greycat(move |path, stream| {
        if path.contains("scan") {
            let _ = stream.write_all(
                format!(
                    "HTTP/1.1 503 Service Unavailable\r\nContent-Type: application/json\r\n\
                     Content-Length: {}\r\n\r\n{timeout}",
                    timeout.len()
                )
                .as_bytes(),
            );
        } else {
            empty(path, stream);
        }
    });
    let bridge = start(&[
        ("GREYCAT_URL", &greycat),
        ("GREYCAT_WRITE_USER", "w"),
        ("GREYCAT_WRITE_PASSWORD", "x"),
    ]);
    let (got, text) = status_and_text(
        client::post(&format!("{}/sparql", bridge.url))
            .set("Content-Type", "application/sparql-update")
            .send_string("DELETE { ?s ?p ?o } WHERE { ?s ?p ?o }"),
    );
    assert_eq!(got, 504, "{text}");
    assert!(!text.contains("may have gone through"), "{text}");
}

/// A read sent as a form (`query=…`) is stopped when its client leaves. What the request does decides, not its
/// content type: taken for a write, its computation would run to the end, client gone.
#[test]
fn a_read_sent_as_a_form_is_stopped_when_its_client_leaves() {
    // a GreyCat with endless pages, one page every 100 ms
    let rows: Vec<String> = (0..500).map(|i| format!("{{\"g\": \"default\", \"s\": \"<http://example.org/s{i}>\", \"p\": \"<http://example.org/p>\", \"o\": \"<http://example.org/o{i}>\"}}")).collect();
    let page = format!("{{\"rows\": [{}], \"next\": \"more\"}}", rows.join(",")).into_bytes();
    let (greycat, calls) = fake_greycat(move |path, stream| {
        if path.contains("scan") {
            std::thread::sleep(Duration::from_millis(100));
            json(stream, &page);
        } else {
            empty(path, stream);
        }
    });
    let bridge = start(&[
        ("GREYCAT_URL", &greycat),
        ("GREYCAT_WRITE_USER", "w"),
        ("GREYCAT_WRITE_PASSWORD", "x"),
        ("BRIDGE_REQUEST_MEMORY_MAX_MIB", "0"),
        ("BRIDGE_METRICS_OPEN", "1"),
        ("BRIDGE_LOG_FORMAT", "json"),
    ]);
    let form = "query=SELECT%20(COUNT(*)%20AS%20%3Fn)%20%7B%20%3Fs%20%3Fp%20%3Fo%20%7D";
    assert!(
        client::post(&format!("{}/sparql", bridge.url))
            .timeout(Duration::from_secs(1))
            .set("Content-Type", "application/x-www-form-urlencoded")
            .send_string(form)
            .is_err()
    );
    // the request has finished, with 499; then the computation stops: GreyCat receives no more calls
    let left = || {
        client::get(&format!("{}/metrics", bridge.url))
            .call()
            .unwrap()
            .into_string()
            .unwrap()
            .lines()
            .any(|line| {
                line.starts_with("bridge_requests_total{") && line.contains("status=\"499\"}")
            })
    };
    until(
        "the abandoned read finished with 499",
        Duration::from_secs(20),
        left,
    );
    let scans = || {
        calls
            .lock()
            .unwrap()
            .iter()
            .filter(|(path, _)| path.contains("scan"))
            .count()
    };
    let before = scans();
    std::thread::sleep(Duration::from_millis(1500));
    assert_eq!(
        scans(),
        before,
        "the computation goes on after the client has left"
    );
    let (written, _) = log_of(bridge);
    let line = written
        .lines()
        .find(|line| line.contains("\"kind\":\"query\""))
        .unwrap_or_else(|| panic!("no line: {written}"));
    assert!(
        line.contains("\"status\":499") && line.contains("\"method\":\"POST\""),
        "{line}"
    );
}

/// A GreyCat that answers 200 with something other than a text gives 502, not 400, the client's fault. An update
/// stopped at its deadline on a slow GreyCat is not called "malformed or impossible": the response says that it may
/// have gone through.
#[test]
fn a_greycat_that_answers_nonsense_or_too_late_is_not_a_fault_of_the_request() {
    let (greycat, _) = fake_greycat(answering(200, "<html>oops</html>"));
    let bridge = start(&[("GREYCAT_URL", &greycat)]);
    let (status, text) = status_and_text(
        client::post(&format!("{}/greycat/sparql", bridge.url))
            .set("Content-Type", "application/sparql-query")
            .send_string(TEXT),
    );
    assert_eq!(status, 502, "{text}");
    assert!(text.contains("GreyCat does not answer"), "{text}");
    // a GreyCat that applies a write in five seconds, under a maximum duration of one second
    let (slow, _) = fake_greycat(|path, stream| {
        if path.contains("update") {
            std::thread::sleep(Duration::from_secs(5));
        }
        empty(path, stream);
    });
    let bridge = start(&[
        ("GREYCAT_URL", &slow),
        ("GREYCAT_WRITE_USER", "w"),
        ("GREYCAT_WRITE_PASSWORD", "x"),
        ("BRIDGE_REQUEST_TIMEOUT_SECONDS", "1"),
    ]);
    let (status, text) = status_and_text(
        client::post(&format!("{}/greycat/sparql", bridge.url))
            .set("Content-Type", "application/sparql-update")
            .send_string("INSERT DATA { <http://example.org/s> <http://example.org/p> 1 }"),
    );
    assert_eq!(status, 504, "{text}");
    assert!(
        !text.contains("malformed") && text.contains("GreyCat may still apply it"),
        "{text}"
    );
}

/// On shutdown, the bridge counts an abandoned write that is still running, the write it cuts has its line in the
/// request log, and a response that its client does not read is cut with its identifier and its `send_cut` line.
#[test]
fn stopping_counts_and_names_what_it_cuts() {
    // a write that GreyCat takes six seconds to apply, that its client leaves, then the shutdown, with one second to finish
    let (slow, _) = fake_greycat(|path, stream| {
        if path.contains("update") {
            std::thread::sleep(Duration::from_secs(6));
        }
        empty(path, stream);
    });
    let bridge = start(&[
        ("GREYCAT_URL", &slow),
        ("GREYCAT_WRITE_USER", "w"),
        ("GREYCAT_WRITE_PASSWORD", "x"),
        ("BRIDGE_SHUTDOWN_GRACE_SECONDS", "1"),
        ("BRIDGE_LOG_FORMAT", "json"),
    ]);
    assert!(
        client::post(&format!("{}/greycat/sparql", bridge.url))
            .timeout(Duration::from_millis(500))
            .set("Content-Type", "application/sparql-update")
            .send_string("INSERT DATA { <http://example.org/s> <http://example.org/p> 1 }")
            .is_err()
    );
    let (written, code) = log_of(bridge);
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
            && cut["request"] == "POST /sparql"
            && cut["reason"]
                .as_str()
                .unwrap()
                .contains("GreyCat may still apply it"),
        "{cut}"
    );
    assert_eq!(code, Some(1));
    // a response of 12 MiB that its client does not read, then the shutdown
    let (greycat, _) = fake_greycat(engine_of(12 << 20));
    let bridge = start(&[
        ("GREYCAT_URL", &greycat),
        ("BRIDGE_TRUSTED_PROXIES", "1"),
        ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
        ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
        ("BRIDGE_SHUTDOWN_GRACE_SECONDS", "1"),
        ("BRIDGE_METRICS_OPEN", "1"),
        ("BRIDGE_LOG_FORMAT", "json"),
    ]);
    let deaf = open(&bridge, &engine_post("203.0.113.7"));
    let started = Instant::now();
    while gauge(&bridge, "bridge_pending_memory_bytes") < 12 << 20 {
        assert!(
            started.elapsed() < patience(),
            "the budget does not fill up"
        );
        std::thread::sleep(Duration::from_millis(50));
    }
    // the send has started: the first bytes of the response have reached the client, which does not read the rest
    let mut deaf = deaf;
    deaf.set_read_timeout(Some(Duration::from_secs(20)))
        .unwrap();
    let mut head = [0u8; 12];
    deaf.read_exact(&mut head)
        .expect("the send of the response does not start");
    assert_eq!(&head, b"HTTP/1.1 200");
    let (written, code) = log_of(bridge);
    drop(deaf);
    assert!(
        written.contains("shutdown requested: 1 requests in progress"),
        "{written}"
    );
    let cut = written
        .lines()
        .find(|line| line.contains("\"event\":\"send_cut\""))
        .unwrap_or_else(|| panic!("the cut response has no line: {written}"));
    let cut: serde_json::Value = serde_json::from_str(cut).unwrap();
    assert!(
        cut["client"] == "203.0.113.7"
            && cut["reason"].as_str().unwrap().contains("bridge shutdown")
            && cut["bytes_sent"].as_u64().unwrap() > 0,
        "{cut}"
    );
    let request = written.lines().find(|line| {
        line.contains("\"event\":\"request\"")
            && line.contains(&format!("\"id\":\"{}\"", cut["id"].as_str().unwrap()))
    });
    assert!(request.is_some(), "{written}");
    assert_eq!(code, Some(1));
}

/// A body larger than what a client may hold on the budget is refused for good, before being read when its length is
/// announced, and not with "503, come back in a moment", on every attempt and endlessly.
#[test]
fn a_body_bigger_than_the_share_of_a_client_is_refused_for_good() {
    let (greycat, calls) = fake_greycat(engine_of(100));
    // a budget of 8 MiB: a client's share is 2 MiB
    let bridge = start(&[
        ("GREYCAT_URL", &greycat),
        ("GREYCAT_WRITE_USER", "w"),
        ("GREYCAT_WRITE_PASSWORD", "x"),
        ("BRIDGE_PENDING_MEMORY_MAX_MIB", "8"),
    ]);
    // 3 MiB announced, no byte sent: the response arrives all the same
    let mut stream = open(&bridge, format!("PUT /store?default HTTP/1.1\r\nHost: x\r\nContent-Type: application/n-triples\r\nContent-Length: {}\r\n\r\n", 3 << 20).as_bytes());
    let answer = answer_of(&mut stream, Duration::from_secs(5));
    assert!(
        answer.starts_with("HTTP/1.1 413")
            && answer.contains("BRIDGE_PENDING_MEMORY_MAX_MIB")
            && answer.contains("2097152"),
        "{answer}"
    );
    assert!(
        !answer.to_ascii_lowercase().contains("retry-after"),
        "{answer}"
    );
    // without an announced length: refused as soon as the share is exceeded
    let mut stream = open(&bridge, b"PUT /store?default HTTP/1.1\r\nHost: x\r\nContent-Type: application/n-triples\r\nTransfer-Encoding: chunked\r\n\r\n");
    let line = format!(
        "<http://example.org/s> <http://example.org/p> \"{}\" .\n",
        "x".repeat(1000)
    );
    let chunk = format!("{:x}\r\n{}\r\n", line.len() * 64, line.repeat(64));
    for _ in 0..48 {
        if stream.write_all(chunk.as_bytes()).is_err() {
            break;
        }
    }
    let answer = answer_of(&mut stream, Duration::from_secs(5));
    assert!(
        answer.starts_with("HTTP/1.1 413") && answer.contains("BRIDGE_PENDING_MEMORY_MAX_MIB"),
        "{answer}"
    );
    // a document under the share goes through
    let document: String = (0..8000)
        .map(|i| {
            format!(
                "<http://example.org/s{i}> <http://example.org/p> \"{}\" .\n",
                "x".repeat(100)
            )
        })
        .collect();
    let (status, text) = status_and_text(
        client::put(&format!("{}/store?default", bridge.url))
            .set("Content-Type", "application/n-triples")
            .send_string(&document),
    );
    assert_eq!((status, applied(&calls)), (204, 1), "{text}");
}

/// The bridge warns its compute processes with SIGUSR1. Received by the bridge itself, this signal does not stop it.
#[test]
fn the_bridge_ignores_the_signal_it_sends_to_its_computations() {
    let mut bridge = start_with(&[], Stdio::null);
    Command::new("kill")
        .args(["-USR1", &bridge.child.id().to_string()])
        .status()
        .unwrap();
    std::thread::sleep(Duration::from_millis(300));
    assert!(
        bridge.child.try_wait().unwrap().is_none(),
        "the bridge went down"
    );
    let (status, _) = status_and_text(
        client::post(&format!("{}/sparql", bridge.url))
            .set("Content-Type", "application/sparql-query")
            .send_string("ASK {}"),
    );
    assert_eq!(status, 200);
}
