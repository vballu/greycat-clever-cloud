//! Integration tests of the bridge's operating limits: the real bridge program runs in front of a fake GreyCat.
//! They check that:
//! - writing a document in the GreyCat-native architecture happens in a separate process, and a refusal for lack of
//!   memory arrives before any write;
//! - a send cut by the bridge has its log line and its count;
//! - when memory runs short, the sends that do not move give their room back;
//! - a document that the memory of one request cannot write is refused before it is read;
//! - a GreyCat response without an announced length goes through, a response too large for good is not a 503;
//! - a reader of the error output that stops reading does not block the compute processes;
//! - a client above the minimum rate is not cut, even with a short write timeout;
//! - headers larger than 64 KiB are refused;
//! - a SPARQL text too long sent in chunks is refused in the name of the right limit;
//! - on shutdown, the last log line is whole, and the exit code says whether lines are missing;
//! - an account that does not write receives its 403 without its document being read;
//! - the architecture logged for an interrupted computation is that of its request;
//! - the bridge's GreyCat accounts are checked at start-up, or at GreyCat's first response.

mod client;
mod common;

use common::*;
use std::io::{Read, Write};
use std::net::TcpStream;
use std::process::{Command, Stdio};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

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

/// In the GreyCat-native architecture, writing a document happens in a separate process, under a hard ceiling: a
/// refusal for lack of memory arrives before any write, and a written document gives a success. Parsed in the bridge,
/// under a ceiling that stops nothing, the document would go to GreyCat before the client received "500, too much
/// memory".
#[test]
fn a_greycat_native_document_is_refused_before_any_write_or_written_and_told_so() {
    let (greycat, calls) = fake_greycat(empty);
    // The read timeout is raised to 600 s: the test looks at the memory ceiling alone. In a debug build, under load,
    // parsing the dense document can exceed the default 2,150 ms timeout, and the refusal would be a 400 (read too
    // costly) instead of the expected 500.
    let bridge = start(&[
        ("GREYCAT_URL", &greycat),
        ("GREYCAT_WRITE_USER", "writer"),
        ("GREYCAT_WRITE_PASSWORD", "x"),
        ("BRIDGE_REQUEST_MEMORY_MAX_MIB", "20"),
        ("BRIDGE_LOG_FORMAT", "json"),
        ("BRIDGE_REQUEST_READ_TIMEOUT_MILLISECONDS", "600000"),
    ]);
    let post = |document: &str| {
        status_and_text(
            client::post(&format!("{}/greycat/store?default", bridge.url))
                .set("Content-Type", "application/n-triples")
                .send_string(document),
        )
    };
    // 3.6 MiB of very short triples: parsing them takes well over five times their size, so more than 20 MiB
    let dense: String = (0..160_000)
        .map(|i| format!("<a:{i}> <a:p> \"1\" .\n"))
        .collect();
    assert!(
        dense.len() > 3 << 20 && dense.len() < 4 << 20,
        "{}",
        dense.len()
    );
    let (status, text) = post(&dense);
    assert_eq!(status, 500, "{text}");
    assert!(text.contains("BRIDGE_REQUEST_MEMORY_MAX_MIB"), "{text}");
    // the message for an upload does not advise "Add LIMIT"
    assert!(
        text.contains("several parts") && !text.contains("LIMIT"),
        "{text}"
    );
    assert_eq!(
        applied(&calls),
        0,
        "the document refused for lack of memory was written into GreyCat"
    );
    // 2 MiB of ordinary triples: written, and the client knows it
    let plain: String = (0..16_000).map(|i| format!("<http://example.org/subject/{i}> <http://example.org/predicate/{}> \"value number {i} with a little bit of text to make a realistic line\" .\n", i % 50)).collect();
    assert!(
        plain.len() > 2 << 20 && plain.len() < 3 << 20,
        "{}",
        plain.len()
    );
    let (status, text) = post(&plain);
    assert_eq!(status, 204, "{text}");
    assert_eq!(applied(&calls), 1);
    let sent = calls
        .lock()
        .unwrap()
        .iter()
        .find(|(path, _)| path.contains("apply"))
        .unwrap()
        .1;
    assert!(
        sent > plain.len() && sent < plain.len() * 5 / 4,
        "{sent} bytes sent to GreyCat for {}",
        plain.len()
    );
    // both requests are logged under their architecture
    let (log, _) = log_of(bridge);
    let lines: Vec<&str> = log
        .lines()
        .filter(|line| line.contains("\"kind\":\"graph_write\""))
        .collect();
    assert_eq!(lines.len(), 2, "{log}");
    assert!(
        lines
            .iter()
            .all(|line| line.contains("\"architecture\":\"greycat\"")),
        "{log}"
    );
}

/// A document that the memory of one request cannot write is refused on its announced length, through both
/// architectures, and the refusal says why. The announced ceiling is the one that really goes through.
#[test]
fn a_document_the_memory_of_a_request_cannot_write_is_refused_before_it_is_read() {
    let (greycat, calls) = fake_greycat(empty);
    let bridge = start(&[
        ("GREYCAT_URL", &greycat),
        ("GREYCAT_WRITE_USER", "writer"),
        ("GREYCAT_WRITE_PASSWORD", "x"),
        ("BRIDGE_REQUEST_MEMORY_MAX_MIB", "8"),
    ]);
    for path in [
        "/store?default",
        "/greycat/store?default",
        "/store?graph=http%3A%2F%2Fexample.org%2Fg",
    ] {
        // 3 MiB announced, no byte sent: the response arrives all the same
        let mut stream = open(&bridge, format!("PUT {path} HTTP/1.1\r\nHost: x\r\nContent-Type: text/turtle\r\nContent-Length: {}\r\n\r\n", 3 << 20).as_bytes());
        let answer = answer_of(&mut stream, Duration::from_secs(3));
        assert!(answer.starts_with("HTTP/1.1 413"), "{path}: {answer}");
        assert!(
            answer.contains("BRIDGE_REQUEST_MEMORY_MAX_MIB") && answer.contains("1677721"),
            "{path}: {answer}"
        );
    }
    // under this size, the document is read and written
    let (status, text) = status_and_text(
        client::put(&format!("{}/store?default", bridge.url))
            .set("Content-Type", "text/turtle")
            .send_string("<a:s> <a:p> <a:o> ."),
    );
    assert_eq!(status, 204, "{text}");
    assert_eq!(applied(&calls), 1);
}

/// An account without the write right receives 403 without its document being read.
#[test]
fn an_account_that_cannot_write_is_refused_before_its_document_is_read() {
    let (greycat, calls) = fake_greycat(empty);
    let bridge = start(&[
        ("GREYCAT_URL", &greycat),
        ("GREYCAT_WRITE_USER", "writer"),
        ("GREYCAT_WRITE_PASSWORD", "x"),
        (
            "SPARQL_ACCOUNTS",
            "reader:read:test-secret-0123456789-abcdefghijk;author:write:test-password-0123456789-abcdefghij",
        ),
    ]);
    // "reader" and "author" with their test passwords, in base64 (at least 32 characters)
    let (reader, writer) = (
        "Basic cmVhZGVyOnRlc3Qtc2VjcmV0LTAxMjM0NTY3ODktYWJjZGVmZ2hpams=",
        "Basic YXV0aG9yOnRlc3QtcGFzc3dvcmQtMDEyMzQ1Njc4OS1hYmNkZWZnaGlq",
    );
    for (method, path) in [
        ("PUT", "/store?default"),
        ("POST", "/greycat/store?default"),
        ("POST", "/store"),
    ] {
        // 30 MiB announced, no byte sent
        let started = Instant::now();
        let mut stream = open(&bridge, format!("{method} {path} HTTP/1.1\r\nHost: x\r\nAuthorization: {reader}\r\nContent-Type: text/turtle\r\nContent-Length: {}\r\n\r\n", 30 << 20).as_bytes());
        let answer = answer_of(&mut stream, Duration::from_secs(5));
        assert!(
            answer.starts_with("HTTP/1.1 403") && answer.contains("this account cannot write"),
            "{method} {path}: {answer}"
        );
        assert!(
            started.elapsed() < Duration::from_secs(3),
            "{method} {path}: refusal after {:?}",
            started.elapsed()
        );
    }
    // the account that writes, for its part, writes
    let (status, text) = status_and_text(
        client::put(&format!("{}/store?default", bridge.url))
            .set("Authorization", writer)
            .set("Content-Type", "text/turtle")
            .send_string("<a:s> <a:p> <a:o> ."),
    );
    assert_eq!(status, 204, "{text}");
    assert_eq!(applied(&calls), 1);
    // a read-only bridge refuses likewise, without reading
    let read_only = start(&[("GREYCAT_URL", &greycat)]);
    let mut stream = open(&read_only, format!("PUT /store?default HTTP/1.1\r\nHost: x\r\nContent-Type: text/turtle\r\nContent-Length: {}\r\n\r\n", 30 << 20).as_bytes());
    let answer = answer_of(&mut stream, Duration::from_secs(5));
    assert!(
        answer.starts_with("HTTP/1.1 403") && answer.contains("not open for writing"),
        "{answer}"
    );
}

/// A SPARQL text too long, sent in chunks, is refused in the name of its own limit, not of `BRIDGE_UPLOAD_MAX_MIB`.
#[test]
fn a_sparql_text_too_long_sent_in_chunks_is_refused_in_the_name_of_its_own_limit() {
    let bridge = start(&[]);
    let mut stream = open(&bridge, b"POST /sparql HTTP/1.1\r\nHost: x\r\nContent-Type: application/sparql-query\r\nTransfer-Encoding: chunked\r\n\r\n");
    let chunk = format!("{:x}\r\n{}\r\n", 16 << 10, "#".repeat(16 << 10));
    // 400 KiB in chunks of 16 KiB: the ceiling of a text is 64 KiB, four times more for a form
    for _ in 0..25 {
        if stream.write_all(chunk.as_bytes()).is_err() {
            break;
        }
    }
    let answer = answer_of(&mut stream, Duration::from_secs(5));
    assert!(answer.starts_with("HTTP/1.1 413"), "{answer}");
    assert!(
        answer.contains("BRIDGE_QUERY_TEXT_MAX_KIB")
            && answer.contains("65536")
            && !answer.contains("BRIDGE_UPLOAD_MAX_MIB"),
        "{answer}"
    );
}

/// Headers larger than 64 KiB are refused, however they arrive.
#[test]
fn headers_over_the_ceiling_are_refused_whatever_the_way_they_arrive() {
    let bridge = start(&[("BRIDGE_LOG_FORMAT", "json")]);
    let ask = |size: usize| {
        let filler: String = (0..size / 1000)
            .map(|i| format!("X-Padding-Row-{i}: {}\r\n", "a".repeat(1000 - 22)))
            .collect();
        let mut stream = open(&bridge, format!("POST /sparql HTTP/1.1\r\nHost: x\r\n{filler}Content-Type: application/sparql-query\r\nContent-Length: 6\r\n\r\nASK {{}}").as_bytes());
        answer_of(&mut stream, Duration::from_secs(5))
    };
    assert!(ask(60 << 10).starts_with("HTTP/1.1 200"));
    for size in [70 << 10, 100 << 10, 120 << 10] {
        let answer = ask(size);
        assert!(
            answer.starts_with("HTTP/1.1 431"),
            "{size} bytes of headers: {}",
            &answer[..answer.len().min(200)]
        );
    }
    let (log, _) = log_of(bridge);
    assert_eq!(
        log.lines()
            .filter(|line| line.contains("\"status\":431"))
            .count(),
        3,
        "{log}"
    );
}

/// A send cut by the bridge has its `send_cut` line and its counter. `hyper` does not return the cause of a write
/// error: the watched connection records it itself.
#[test]
fn a_send_the_bridge_cuts_is_told_in_the_log_and_counted() {
    let bridge = start(&[
        ("BRIDGE_SEND_RATE_GRACE_SECONDS", "1"),
        ("BRIDGE_METRICS_OPEN", "1"),
        ("BRIDGE_LOG_FORMAT", "json"),
    ]);
    assert_eq!(gauge(&bridge, "bridge_sends_cut_total"), 0);
    // a response of about ten mebibytes, that its client does not read: the kernel buffers take only part of it
    let deaf = open(&bridge, &post_from("10.0.0.1", &square(1000)));
    let started = Instant::now();
    while gauge(&bridge, "bridge_sends_cut_total") == 0 {
        assert!(
            started.elapsed() < patience(),
            "the send that does not move is not counted as cut"
        );
        std::thread::sleep(Duration::from_millis(100));
    }
    // a response read to the end is not a cut send
    let (status, text) = status_and_text(
        client::post(&format!("{}/sparql", bridge.url))
            .set("Accept", "text/csv")
            .set("Content-Type", "application/sparql-query")
            .send_string(&square(400)),
    );
    assert!(
        status == 200 && text.len() > 1 << 20,
        "{status}, {} bytes",
        text.len()
    );
    assert_eq!(gauge(&bridge, "bridge_sends_cut_total"), 1);
    drop(deaf);
    let (log, _) = log_of(bridge);
    let cut: Vec<&str> = log
        .lines()
        .filter(|line| line.contains("\"event\":\"send_cut\""))
        .collect();
    assert_eq!(cut.len(), 1, "{log}");
    let cut: serde_json::Value = serde_json::from_str(cut[0]).unwrap();
    assert!(
        cut["reason"].as_str().unwrap().contains("send too slow"),
        "{cut}"
    );
    assert!(cut["bytes_sent"].as_u64().unwrap() > 0, "{cut}");
    // the line names the request whose response did not arrive: the one the log gives as 200
    let id = cut["id"].as_str().unwrap();
    let request = log
        .lines()
        .find(|line| {
            line.contains("\"event\":\"request\"") && line.contains(&format!("\"id\":\"{id}\""))
        })
        .expect("the cut request is not in the log");
    assert!(request.contains("\"status\":200"), "{request}");
}

/// A few addresses that each hold large responses without reading them do not keep the whole budget. A refusal for
/// lack of room gets the sends that do not move cut: the refused client gets through on its next attempt.
#[test]
fn sends_that_do_not_move_give_their_room_back_when_another_client_needs_it() {
    let bridge = start(&[
        ("BRIDGE_TRUSTED_PROXIES", "1"),
        ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
        ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
        ("BRIDGE_PENDING_MEMORY_MAX_MIB", "64"),
        ("BRIDGE_RESPONSE_MAX_MIB", "64"),
        ("BRIDGE_REQUEST_MEMORY_MAX_MIB", "0"),
        ("BRIDGE_CLIENT_CONCURRENCY_LIMIT", "0"),
        ("BRIDGE_METRICS_OPEN", "1"),
        ("BRIDGE_LOG_FORMAT", "json"),
    ]);
    let big = square(1000);
    let one = status_and_text(
        client::post(&format!("{}/sparql", bridge.url))
            .set("X-Forwarded-For", "10.9.9.9")
            .set("Accept", "text/csv")
            .set("Content-Type", "application/sparql-query")
            .send_string(&big),
    )
    .1
    .len() as u64;
    assert!(
        one > 8 << 20 && one < 12 << 20,
        "{one} bytes per response: the test is tuned for 8 to 12 MiB"
    );
    // several addresses each hold a response they do not read, as many as fit under 56 MiB: beyond that, the large
    // takes have no room left
    let deaf: Vec<TcpStream> = (1..=(56 << 20) / one)
        .map(|address| open(&bridge, &post_from(&format!("10.0.0.{address}"), &big)))
        .collect();
    let ask = || {
        status_and_text(
            client::post(&format!("{}/sparql", bridge.url))
                .set("X-Forwarded-For", "10.9.9.9")
                .set("Accept", "text/csv")
                .set("Content-Type", "application/sparql-query")
                .send_string(&big),
        )
    };
    let started = Instant::now();
    while gauge(&bridge, "bridge_pending_memory_bytes") + one <= 56 << 20 {
        assert!(
            started.elapsed() < patience(),
            "the budget does not fill up: {} bytes held",
            gauge(&bridge, "bridge_pending_memory_bytes")
        );
        std::thread::sleep(Duration::from_millis(100));
    }
    // the sends have not moved for more than five seconds
    std::thread::sleep(Duration::from_secs(6));
    let held = gauge(&bridge, "bridge_pending_memory_bytes");
    assert!(
        held + one > 56 << 20,
        "nothing was to be cut before a client lacked room: {held} bytes held"
    );
    // a small response always goes through: the budget's reserve is for it
    let small = status_and_text(
        client::post(&format!("{}/sparql", bridge.url))
            .set("X-Forwarded-For", "10.9.9.9")
            .set("Accept", "text/csv")
            .set("Content-Type", "application/sparql-query")
            .send_string(&square(150)),
    );
    assert!(
        small.0 == 200 && small.1.len() > 64 << 10,
        "{} {}",
        small.0,
        small.1.len()
    );
    // The victim is refused at once, without holding a worker thread, and comes back. Once it has been refused for
    // five seconds, an idle send is reclaimed, just enough to serve it.
    let (first, text) = ask();
    assert_eq!(first, 503, "{}", &text[..text.len().min(200)]);
    let refused = Instant::now();
    let served = loop {
        std::thread::sleep(Duration::from_secs(1));
        let (status, text) = ask();
        if status == 200 {
            break text.len() as u64;
        }
        assert!(
            refused.elapsed() < patience(),
            "still refused {:?} after the first refusal: {status}",
            refused.elapsed()
        );
    };
    assert_eq!(served, one);
    assert!(
        refused.elapsed() > Duration::from_secs(3),
        "served {:?} after its refusal: nothing was to be reclaimed before five seconds",
        refused.elapsed()
    );
    drop(deaf);
    let (log, _) = log_of(bridge);
    // one send was enough: the bridge reclaimed no more (on a slow machine, others may have been cut in the meantime
    // for their slowness, at thirty seconds: that is not a reclaim)
    assert_eq!(
        log.lines()
            .filter(|line| line.contains("send_cut") && line.contains("send reclaimed"))
            .count(),
        1,
        "{log}"
    );
}

/// With a short write timeout, a client that reads above the minimum rate is not cut, although the kernel shows its
/// progress only in blocks. Here the client reads 96 KiB per second, three times the minimum rate.
#[test]
fn a_reader_above_the_minimal_rate_gets_its_whole_answer_with_a_short_write_delay() {
    let bridge = start(&[
        ("BRIDGE_SEND_RATE_GRACE_SECONDS", "2"),
        ("BRIDGE_METRICS_OPEN", "1"),
    ]);
    let mut stream = open(&bridge, &post_from("10.0.0.1", &square(500)));
    // (computing the response may take a while on a loaded machine: the timeout judges only the reading)
    stream.set_read_timeout(Some(patience())).unwrap();
    let (mut read, mut part, started) = (Vec::new(), vec![0u8; 24 << 10], Instant::now());
    let mut whole: Option<usize> = None;
    loop {
        // 24 KiB every 250 ms
        let got = match stream.read(&mut part) {
            Ok(0) | Err(_) => break,
            Ok(got) => got,
        };
        read.extend_from_slice(&part[..got]);
        if whole.is_none()
            && let Some(end) = read.windows(4).position(|window| window == b"\r\n\r\n")
        {
            let head = String::from_utf8_lossy(&read[..end]).to_ascii_lowercase();
            whole = Some(
                end + 4
                    + head
                        .lines()
                        .find_map(|line| line.strip_prefix("content-length:"))
                        .unwrap()
                        .trim()
                        .parse::<usize>()
                        .unwrap(),
            );
        }
        if whole.is_some_and(|whole| read.len() >= whole) {
            break;
        }
        std::thread::sleep(Duration::from_millis(250));
    }
    let whole = whole.expect("no headers");
    assert!(whole > 2 << 20, "response too small for the test: {whole}");
    assert_eq!(
        read.len(),
        whole,
        "response cut after {:?}, {} bytes read",
        started.elapsed(),
        read.len()
    );
    assert_eq!(gauge(&bridge, "bridge_sends_cut_total"), 0);
}

/// A GreyCat response without an announced length goes through if it fits. A response larger than a client's share
/// is refused for good, never with "503, come back in a moment", since coming back would change nothing.
#[test]
fn a_response_of_greycat_is_taken_if_it_fits_and_refused_for_good_if_it_never_will() {
    let sizes: Arc<Mutex<(usize, bool)>> = Arc::new(Mutex::new((0, false)));
    let asked = Arc::clone(&sizes);
    let (greycat, _) = fake_greycat(move |path, stream| {
        if !path.contains("query_as") {
            return empty(path, stream);
        }
        let (size, chunked) = *asked.lock().unwrap();
        let block = vec![b'a'; 64 << 10];
        if chunked {
            // without an announced length: in chunks
            let _ = stream.write_all(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nTransfer-Encoding: chunked\r\n\r\nb\r\n\"text/csv\\n\r\n");
            for _ in 0..size / block.len() {
                if stream
                    .write_all(format!("{:x}\r\n", block.len()).as_bytes())
                    .and_then(|()| stream.write_all(&block))
                    .and_then(|()| stream.write_all(b"\r\n"))
                    .is_err()
                {
                    return;
                }
            }
            let _ = stream.write_all(b"1\r\n\"\r\n0\r\n\r\n");
        } else {
            let _ = stream.write_all(format!("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n\"text/csv\\n", size + 12).as_bytes());
            for _ in 0..size / block.len() {
                if stream.write_all(&block).is_err() {
                    return;
                }
            }
            let _ = stream.write_all(b"\"");
        }
    });
    // a budget of 64 MiB: a client's share is 16 MiB
    let bridge = start(&[
        ("GREYCAT_URL", &greycat),
        ("BRIDGE_PENDING_MEMORY_MAX_MIB", "64"),
        ("BRIDGE_RESPONSE_MAX_MIB", "64"),
    ]);
    let ask = |size: usize, chunked: bool| {
        *sizes.lock().unwrap() = (size, chunked);
        let result = client::post(&format!("{}/greycat/sparql", bridge.url))
            .set("Content-Type", "application/sparql-query")
            .set("Accept", "text/csv")
            .send_string("SELECT * { ?s ?p ?o }");
        let retry = match &result {
            Ok(response) | Err(client::Error::Status(_, response)) => {
                response.header("Retry-After").map(str::to_owned)
            }
            Err(e) => panic!("no response: {e}"),
        };
        let (status, text) = status_and_text(result);
        (status, text, retry)
    };
    // 10 MiB, length announced or not: under a client's share, the response goes through
    for chunked in [false, true] {
        let (status, text, _) = ask(10 << 20, chunked);
        assert_eq!(
            (status, text.len()),
            (200, 10 << 20),
            "in chunks: {chunked}, {}",
            &text[..text.len().min(200)]
        );
    }
    // 24 MiB: more than a client's share. The refusal is final, and states it: neither 503 nor a wait offered
    for chunked in [false, true] {
        let (status, text, retry) = ask(24 << 20, chunked);
        assert_eq!((status, retry), (500, None), "in chunks: {chunked}, {text}");
        assert!(
            text.contains("BRIDGE_PENDING_MEMORY_MAX_MIB")
                && text.contains("bridge limit exceeded"),
            "{text}"
        );
    }
}

/// A reader of the bridge's error output that stops reading blocks no computation. If the compute processes wrote
/// straight to this output, a request would stay blocked on a trace line until its deadline.
#[test]
fn an_error_output_nobody_reads_blocks_no_computation() {
    // a GreyCat that returns 1,500 triples on the first search, nothing on the following ones: the join makes 1,501
    // calls, so 1,501 trace lines, more than 200 KiB
    let rows: Vec<String> = (0..1500).map(|i| format!("{{\"g\": \"default\", \"s\": \"<http://example.org/s{i}>\", \"p\": \"<http://example.org/p>\", \"o\": \"<http://example.org/an/object/with/a/name/long/enough/to/fill/the/trace/{i}>\"}}")).collect();
    let page = format!("{{\"rows\": [{}], \"next\": null}}", rows.join(",")).into_bytes();
    let first = std::sync::atomic::AtomicBool::new(true);
    let (greycat, calls) = fake_greycat(move |path, stream| {
        if path.contains("scan") && first.swap(false, std::sync::atomic::Ordering::SeqCst) {
            json(stream, &page)
        } else {
            empty(path, stream)
        }
    });
    // the bridge's error output is a pipe that nobody reads
    let bridge = start_with(
        &[
            ("GREYCAT_URL", &greycat),
            ("BRIDGE_TRACE_GREYCAT_CALLS", "1"),
            ("BRIDGE_REQUEST_TIMEOUT_SECONDS", "25"),
        ],
        Stdio::piped,
    );
    let started = Instant::now();
    let (status, text) = status_and_text(
        client::post(&format!("{}/sparql", bridge.url))
            .set("Content-Type", "application/sparql-query")
            .send_string(
                "SELECT * { ?s <http://example.org/p> ?o . ?o <http://example.org/p> ?z }",
            ),
    );
    assert_eq!(status, 200, "after {:?}: {text}", started.elapsed());
    assert!(
        started.elapsed() < Duration::from_secs(20),
        "{:?}",
        started.elapsed()
    );
    let scans = calls
        .lock()
        .unwrap()
        .iter()
        .filter(|(path, _)| path.contains("scan"))
        .count();
    assert!(
        scans > 1000,
        "{scans} searches: the test does not write enough trace to fill a pipe"
    );
    // and the next one goes through too
    let (status, _) = status_and_text(
        client::post(&format!("{}/sparql", bridge.url))
            .set("Content-Type", "application/sparql-query")
            .send_string("ASK {}"),
    );
    assert_eq!(status, 200);
}

/// On shutdown, with a slow log reader, the last line written is whole, and the exit code says that some lines could
/// not be written.
#[test]
fn stopping_with_a_slow_log_reader_cuts_no_line_and_says_what_is_missing() {
    let mut bridge = start(&[("BRIDGE_LOG_FORMAT", "json")]);
    // 700 requests with a long path, while nobody reads the log: several hundred KiB waiting
    let path = format!("/{}", "folder".repeat(120));
    let sent = 700;
    for number in 0..sent {
        let _ = client::get(&format!("{}{path}?n={number}", bridge.url)).call();
    }
    Command::new("kill")
        .args(["-TERM", &bridge.child.id().to_string()])
        .status()
        .unwrap();
    // the reader reads, but slowly: 16 KiB per second. The bridge waits ten seconds at most, then exits
    let mut output = bridge.child.stdout.take().unwrap();
    let (mut read, mut part) = (Vec::new(), [0u8; 1600]);
    let stopped = Instant::now();
    loop {
        match output.read(&mut part) {
            Ok(0) | Err(_) => break,
            Ok(got) => read.extend_from_slice(&part[..got]),
        }
        std::thread::sleep(Duration::from_millis(100));
        assert!(stopped.elapsed() < patience(), "the bridge does not exit");
    }
    let code = bridge.child.wait().unwrap().code();
    let log = String::from_utf8_lossy(&read);
    let requests = log
        .lines()
        .filter(|line| line.contains("\"event\":\"request\""))
        .count();
    assert!(
        requests > 100 && requests < sent,
        "{requests} request lines read out of {sent}: the test was meant to lose some of them"
    );
    // every line read is whole, the last one included
    assert!(
        log.ends_with("}\n") || log.ends_with("finished\n"),
        "end of the log: {:?}",
        &log[log.len().saturating_sub(120)..]
    );
    for line in log.lines().filter(|line| line.starts_with('{')) {
        assert!(
            serde_json::from_str::<serde_json::Value>(line).is_ok(),
            "cut line: {line}"
        );
    }
    // lines are missing: the exit code reports it
    assert_eq!(code, Some(1));
}

/// An interrupted computation is logged under the architecture of its request, not always under the embedded Oxigraph
/// architecture. Here the client leaves while a graph is read through the GreyCat-native architecture, in front of a
/// silent GreyCat.
#[test]
fn a_computation_that_is_cut_short_is_told_under_the_architecture_of_its_request() {
    let (greycat, _) = fake_greycat(|path, stream| {
        if path.contains("scan") {
            std::thread::sleep(Duration::from_secs(30));
        } else {
            empty(path, stream);
        }
    });
    let bridge = start(&[
        ("GREYCAT_URL", &greycat),
        ("BRIDGE_METRICS_OPEN", "1"),
        ("BRIDGE_LOG_FORMAT", "json"),
    ]);
    for path in ["/greycat/store?default", "/store?default"] {
        let gone = client::get(&format!("{}{path}", bridge.url))
            .timeout(Duration::from_millis(700))
            .call();
        assert!(gone.is_err());
    }
    // both abandoned computations have finished, with 499, before the shutdown that reads the log
    let left = || {
        let counters = client::get(&format!("{}/metrics", bridge.url))
            .call()
            .unwrap()
            .into_string()
            .unwrap();
        counters
            .lines()
            .filter(|line| {
                line.starts_with("bridge_requests_total{") && line.contains("status=\"499\"}")
            })
            .filter_map(|line| line.rsplit_once(' ')?.1.parse::<u64>().ok())
            .sum::<u64>()
    };
    until(
        "both abandoned computations finished with 499",
        Duration::from_secs(20),
        || left() >= 2,
    );
    let (log, _) = log_of(bridge);
    let left: Vec<&str> = log
        .lines()
        .filter(|line| line.contains("\"status\":499"))
        .collect();
    assert_eq!(left.len(), 2, "{log}");
    assert!(
        left[0].contains("\"architecture\":\"greycat\"")
            && left[1].contains("\"architecture\":\"oxigraph\""),
        "{log}"
    );
}

/// A fake GreyCat that gives, when the permissions are read (`runtime::Identity::permissions`), those of `reader` on
/// the first call (the read account, read first) and those of `writer` on the second; empty for any other call.
fn greycat_with_permissions(reader: &'static str, writer: &'static str) -> String {
    greycat_with_permissions_on(
        std::net::TcpListener::bind("127.0.0.1:0").unwrap(),
        reader,
        writer,
    )
}

/// The same fake GreyCat, on a port already open: that of a GreyCat that starts after the bridge.
fn greycat_with_permissions_on(
    listener: std::net::TcpListener,
    reader: &'static str,
    writer: &'static str,
) -> String {
    let url = format!("http://{}", listener.local_addr().unwrap());
    let asked = Arc::new(Mutex::new(0usize));
    std::thread::spawn(move || {
        for stream in listener.incoming() {
            let Ok(mut stream) = stream else { continue };
            let asked = Arc::clone(&asked);
            std::thread::spawn(move || {
                let mut reader_side = std::io::BufReader::new(stream.try_clone().unwrap());
                loop {
                    let (mut first, mut length) = (String::new(), 0usize);
                    if std::io::BufRead::read_line(&mut reader_side, &mut first).unwrap_or(0) == 0 {
                        return;
                    }
                    loop {
                        let mut line = String::new();
                        if std::io::BufRead::read_line(&mut reader_side, &mut line).unwrap_or(0)
                            == 0
                            || line == "\r\n"
                        {
                            break;
                        }
                        if let Some(value) =
                            line.to_ascii_lowercase().strip_prefix("content-length:")
                        {
                            length = value.trim().parse().unwrap_or(0);
                        }
                    }
                    let _ = std::io::copy(
                        &mut (&mut reader_side).take(length as u64),
                        &mut std::io::sink(),
                    );
                    let path = first.split(' ').nth(1).unwrap_or("").to_owned();
                    if path.contains("login") {
                        json(&mut stream, b"\"session\"");
                    } else if path.contains("Identity::permissions") {
                        let mut count = asked.lock().unwrap();
                        *count += 1;
                        json(
                            &mut stream,
                            if *count == 1 {
                                reader.as_bytes()
                            } else {
                                writer.as_bytes()
                            },
                        );
                    } else {
                        empty(&path, &mut stream);
                    }
                }
            });
        }
    });
    url
}

/// The bridge does not accept a GreyCat account that loads (`automate`) as its read account. At start-up, it reads
/// the permissions of its accounts: a read account that holds more than `public` and `read`, or a write account
/// that holds more than `public`, `read` and `write`, or that lacks `write`, stops the start-up, with the
/// name of the setting and the extra permissions.
#[test]
fn an_account_of_the_bridge_that_holds_more_than_its_trade_stops_the_start() {
    let run = |reader: &'static str, writer: &'static str| {
        let output = Command::new(env!("CARGO_BIN_EXE_oxigraph-bridge"))
            .env_clear()
            .env("GREYCAT_URL", greycat_with_permissions(reader, writer))
            .env("PORT", "0")
            .env("GREYCAT_USER", "automate")
            .env("GREYCAT_PASSWORD", "x")
            .env("GREYCAT_WRITE_USER", "writer")
            .env("GREYCAT_WRITE_PASSWORD", "y")
            .stdout(Stdio::null())
            .output()
            .unwrap();
        (
            output.status.code(),
            String::from_utf8_lossy(&output.stderr).into_owned(),
        )
    };
    let loading = r#"["public","read","write","load","maintenance","debug"]"#;
    let (code, message) = run(loading, r#"["public","read","write"]"#);
    assert_eq!(code, Some(2), "{message}");
    assert!(
        message.contains("GREYCAT_USER")
            && message.contains("write, load, maintenance, debug")
            && !message.contains("GREYCAT_WRITE_USER"),
        "{message}"
    );
    let (code, message) = run(r#"["public","read"]"#, loading);
    assert_eq!(code, Some(2), "{message}");
    assert!(
        message.starts_with("GREYCAT_WRITE_USER")
            && message.contains("load, maintenance, debug")
            && !message.contains("write,"),
        "{message}"
    );
    let (code, message) = run(r#"["public","read"]"#, r#"["public","read"]"#);
    assert_eq!(code, Some(2), "{message}");
    assert!(
        message.starts_with("GREYCAT_WRITE_USER") && message.contains("lacks the write permission"),
        "{message}"
    );
    // the accounts of their role: the bridge starts
    let bridge = start(&[
        (
            "GREYCAT_URL",
            &greycat_with_permissions(r#"["public","read"]"#, r#"["read","public","write"]"#),
        ),
        ("GREYCAT_WRITE_USER", "writer"),
        ("GREYCAT_WRITE_PASSWORD", "y"),
    ]);
    assert_eq!(
        client::get(&format!("{}/", bridge.url))
            .call()
            .map(|answer| answer.status())
            .ok(),
        Some(200)
    );
}

/// The bridge's GreyCat accounts are checked even when GreyCat does not answer at the bridge's start-up (bridge and
/// GreyCat redeployed together): without this, the bridge would serve, read and write with `GREYCAT_USER=automate`.
/// The bridge repeats the check every second until GreyCat's first response; it returns 503 until then, then stops
/// (code 2) if an account holds too many rights, or serves if they are those of its role.
#[test]
fn the_accounts_are_checked_at_the_first_answer_of_greycat() {
    let run = |reader: &'static str| {
        // GreyCat's port, held from the start: until GreyCat starts, the system takes the connections and nobody
        // answers them, so each check of the bridge waits its 1 s deadline. A port drawn then released, for a closed
        // port, could be taken by a server of another test running beside this one before GreyCat starts on it.
        // Another process that tries to take it fails.
        let greycat = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let port = greycat.local_addr().unwrap().port();
        assert!(
            std::net::TcpListener::bind(("127.0.0.1", port)).is_err(),
            "port {port} can be taken"
        );
        let mut child = Command::new(env!("CARGO_BIN_EXE_oxigraph-bridge"))
            .env_clear()
            .env("GREYCAT_URL", format!("http://127.0.0.1:{port}"))
            .env("PORT", "0")
            .env("BRIDGE_HEALTH_CHECK_TIMEOUT_SECONDS", "1")
            .env("GREYCAT_USER", "automate")
            .env("GREYCAT_PASSWORD", "x")
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap();
        let url = format!(
            "http://{}",
            listening_address(&mut child).expect("the bridge stopped before listening")
        );
        let ask = || status_and_text(client::get(&format!("{url}/sparql?query=ASK%7B%7D")).call());
        let (status, text) = ask();
        assert_eq!(status, 503, "{text}");
        assert!(
            text.contains("check the permissions of its GreyCat accounts"),
            "{text}"
        );
        assert_eq!(
            client::get(&format!("{url}/health"))
                .call()
                .map(|answer| answer.status())
                .unwrap_or_else(|e| match e {
                    client::Error::Status(code, _) => code,
                    _ => 0,
                }),
            503
        );
        // GreyCat starts: the bridge reads the permissions at its first response
        greycat_with_permissions_on(greycat, reader, "[]");
        let deadline = Instant::now() + Duration::from_secs(15);
        let mut seen = Vec::new();
        while Instant::now() < deadline {
            if child.try_wait().unwrap().is_some() {
                break;
            }
            let status = client::get(&format!("{url}/sparql?query=ASK%7B%7D"))
                .call()
                .map(|answer| answer.status())
                .unwrap_or_else(|e| match e {
                    client::Error::Status(code, _) => code,
                    _ => 0,
                });
            seen.push(status);
            if status == 200 {
                break;
            }
            std::thread::sleep(Duration::from_millis(100));
        }
        (child, seen)
    };
    // automate as the read account: 503, then shutdown, never 200
    let (mut child, seen) = run(r#"["public","debug","maintenance","read","write","load"]"#);
    let status = child.wait().unwrap();
    let mut errors = String::new();
    child
        .stderr
        .take()
        .unwrap()
        .read_to_string(&mut errors)
        .unwrap();
    assert_eq!(status.code(), Some(2), "{errors}");
    assert!(
        errors.contains(
            "GREYCAT_USER: this GreyCat account also holds debug, maintenance, write, load"
        ),
        "{errors}"
    );
    assert!(!seen.contains(&200), "{seen:?}");
    // the account of its role: 503, then the bridge serves
    let (mut child, seen) = run(r#"["public","read"]"#);
    assert_eq!(seen.last(), Some(&200), "{seen:?}");
    assert!(child.try_wait().unwrap().is_none());
    let _ = child.kill();
    let _ = child.wait();
}

/// Before any check of the client, the 503 of the GreyCat account check reveals nothing about their state: neither
/// that a GreyCat password of the bridge is wrong, nor for which account (`GREYCAT_PASSWORD`). The text returned is
/// fixed; the reason goes to the bridge's log only.
#[test]
fn the_refusal_before_the_accounts_are_checked_reveals_nothing_about_their_state() {
    // a GreyCat that refuses the bridge's login: a password that no longer matches
    let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
    let greycat = format!("http://{}", listener.local_addr().unwrap());
    std::thread::spawn(move || {
        for stream in listener.incoming() {
            let Ok(mut stream) = stream else { continue };
            std::thread::spawn(move || {
                let mut reader_side = std::io::BufReader::new(stream.try_clone().unwrap());
                let mut length = 0usize;
                loop {
                    let mut line = String::new();
                    if std::io::BufRead::read_line(&mut reader_side, &mut line).unwrap_or(0) == 0
                        || line == "\r\n"
                    {
                        break;
                    }
                    if let Some(value) = line.to_ascii_lowercase().strip_prefix("content-length:") {
                        length = value.trim().parse().unwrap_or(0);
                    }
                }
                let _ = std::io::copy(
                    &mut (&mut reader_side).take(length as u64),
                    &mut std::io::sink(),
                );
                let _ = stream.write_all(b"HTTP/1.1 400 Bad Request\r\nContent-Type: application/json\r\nContent-Length: 28\r\nConnection: close\r\n\r\n{\"message\":\"login rejected\"}");
            });
        }
    });
    let mut child = Command::new(env!("CARGO_BIN_EXE_oxigraph-bridge"))
        .env_clear()
        .env("GREYCAT_URL", &greycat)
        .env("PORT", "0")
        .env("BRIDGE_HEALTH_CHECK_TIMEOUT_SECONDS", "1")
        .env("GREYCAT_USER", "reader")
        .env("GREYCAT_PASSWORD", "wrong")
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    let url = format!(
        "http://{}",
        listening_address(&mut child).expect("the bridge stopped before listening")
    );
    for route in ["/sparql?query=ASK%7B%7D", "/health"] {
        let (status, text) = status_and_text(client::get(&format!("{url}{route}")).call());
        println!("{route} -> {status}: {text}");
        assert_eq!(status, 503, "{route}: {text}");
        assert_eq!(
            text,
            "the bridge is waiting to check the permissions of its GreyCat accounts, which it does at GreyCat's first response. Come back in a moment.",
            "{route}"
        );
    }
    // the reason, for its part, is in the bridge's log: read while the bridge runs, since the line that names the
    // setting may follow the 503 by a moment, and a bridge stopped at once would never write it
    let errors = Arc::new(Mutex::new(String::new()));
    let mut stderr = child.stderr.take().unwrap();
    let written = Arc::clone(&errors);
    std::thread::spawn(move || {
        let mut chunk = [0u8; 4096];
        while let Ok(n) = stderr.read(&mut chunk) {
            if n == 0 {
                break;
            }
            written
                .lock()
                .unwrap()
                .push_str(&String::from_utf8_lossy(&chunk[..n]));
        }
    });
    until(
        "the bridge's log names GREYCAT_PASSWORD",
        Duration::from_secs(10),
        || errors.lock().unwrap().contains("GREYCAT_PASSWORD"),
    );
    let _ = child.kill();
    let _ = child.wait();
}

/// A connection that the system does not let the bridge accept (no free descriptor left) does not stop the bridge: it
/// logs it, listens again a little later, and serves again as soon as a descriptor is freed. A retry with
/// no bound on the count, on purpose: this test checks that it is logged.
#[test]
fn a_connection_the_system_refuses_is_retried_and_told() {
    use std::io::BufRead;
    use std::os::unix::process::CommandExt;
    let mut command = Command::new(env!("CARGO_BIN_EXE_oxigraph-bridge"));
    command
        .env_clear()
        .env("GREYCAT_URL", accounts_only())
        .env("PORT", "0")
        .env("BRIDGE_CLIENT_CONNECTIONS_MAX", "0");
    // SAFETY: `setrlimit` makes only a system call: it is allowed between `fork` and `exec`.
    unsafe {
        command.pre_exec(|| {
            let limit = libc::rlimit {
                rlim_cur: 20,
                rlim_max: 20,
            };
            if libc::setrlimit(libc::RLIMIT_NOFILE, &limit) == 0 {
                Ok(())
            } else {
                Err(std::io::Error::last_os_error())
            }
        });
    }
    let child = command
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    let mut bridge = Bridge {
        child,
        address: String::new(),
        url: String::new(),
    };
    let address =
        listening_address(&mut bridge.child).expect("the bridge stopped before listening");
    (bridge.url, bridge.address) = (format!("http://{address}"), address);
    // the error output, read as it comes
    let said = Arc::new(Mutex::new(String::new()));
    let errors = bridge.child.stderr.take().unwrap();
    std::thread::spawn({
        let said = Arc::clone(&said);
        move || {
            for line in std::io::BufReader::new(errors)
                .lines()
                .map_while(Result::ok)
            {
                said.lock().unwrap().push_str(&format!("{line}\n"));
            }
        }
    });
    // Twenty descriptors: the bridge lowers its connection ceiling to sixteen, but its own descriptors (outputs,
    // listening socket, event queue) already take some of them. Thirty silent connections: it accepts them until it
    // has no free descriptor left.
    let held: Vec<TcpStream> = (0..30)
        .map(|_| TcpStream::connect(&bridge.address).unwrap())
        .collect();
    until(
        "the line of the connection not accepted",
        Duration::from_secs(20),
        || {
            said.lock()
                .unwrap()
                .contains("connection not accepted, retrying in 50 ms")
        },
    );
    assert!(
        bridge.child.try_wait().unwrap().is_none(),
        "the bridge exited: {}",
        said.lock().unwrap()
    );
    // the closed connections give their descriptors back: the bridge serves again
    drop(held);
    until("the bridge serving again", Duration::from_secs(20), || {
        client::get(&format!("{}/", bridge.url))
            .timeout(Duration::from_secs(2))
            .call()
            .is_ok()
    });
}
