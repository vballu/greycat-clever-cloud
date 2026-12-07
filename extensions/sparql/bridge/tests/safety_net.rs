//! Integration tests of the safety net against disk exhaustion: the real bridge program, in front of a fake GreyCat.
//!
//! GreyCat 8.4 rewrites a whole block or leaf at each change and never gives back the copy of a block larger than
//! about 4 MB. Instead of closing every path, the bridge bounds what an account sends to write
//! (`BRIDGE_WRITE_MIB_PER_MINUTE`) and exposes the storage size (`bridge_greycat_store_bytes`). What the bridge must
//! do, each point with its test:
//! - an account that exceeds its quota is refused whole (429, `Retry-After`, nothing sent to GreyCat), another account
//!   passes, and a write larger than the whole quota receives 413;
//! - a `LOAD` counts the document received, not only the text of the update;
//! - the storage size read from GreyCat is exposed and follows an upload.
//!
//! The release of the sliding window is checked without waiting, with the clock passed as an argument: `ops::tests`.

mod client;
mod common;

use base64::Engine;
use common::*;
use std::io::{BufRead, BufReader, Write};
use std::net::TcpListener;
use std::sync::Arc;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{Duration, Instant};

/// The two write accounts of the tests.
const ACCOUNTS: &str =
    "a:write:test-password-a-0123456789-abcdefghij;b:write:test-password-b-0123456789-abcdefghij";

fn basic(name: &str) -> String {
    let password = ACCOUNTS
        .split(';')
        .find_map(|account| account.strip_prefix(&format!("{name}:write:")))
        .unwrap();
    format!(
        "Basic {}",
        base64::engine::general_purpose::STANDARD.encode(format!("{name}:{password}"))
    )
}

fn settings<'a>(greycat: &'a str, more: &[(&'a str, &'a str)]) -> Vec<(&'a str, &'a str)> {
    let mut all = vec![
        ("GREYCAT_URL", greycat),
        ("GREYCAT_WRITE_USER", "w"),
        ("GREYCAT_WRITE_PASSWORD", "x"),
        ("SPARQL_ACCOUNTS", ACCOUNTS),
        ("BRIDGE_METRICS_OPEN", "1"),
        ("BRIDGE_TEST_PRIVATE_LOAD_TARGETS", "1"),
    ];
    all.extend(more);
    all
}

/// A write by `account`: status, `Retry-After`, text.
fn write(
    bridge: &Bridge,
    account: &str,
    route: &str,
    kind: &str,
    body: &[u8],
) -> (u16, Option<String>, String) {
    let sent = client::post(&format!("{}{route}", bridge.url))
        .set("Authorization", &basic(account))
        .set("Content-Type", kind)
        .send_bytes(body);
    match sent {
        Ok(response) | Err(client::Error::Status(_, response)) => {
            let retry = response.header("Retry-After").map(str::to_owned);
            (
                response.status(),
                retry,
                response.into_string().unwrap_or_default(),
            )
        }
        Err(e) => panic!("no response: {e}"),
    }
}

/// An N-Triples document of exactly `kib` kibibytes: one line of 1,024 bytes per triple.
fn triples(kib: usize) -> Vec<u8> {
    let document: Vec<u8> = (0..kib)
        .flat_map(|n| {
            format!(
                "<http://example.org/s{n:08}> <http://example.org/p> \"{}\" .\n",
                "v".repeat(965)
            )
            .into_bytes()
        })
        .collect();
    assert_eq!(document.len(), kib << 10, "document of exact size");
    document
}

/// A server that always returns the same document.
fn served(body: Vec<u8>) -> String {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let url = format!("http://{}", listener.local_addr().unwrap());
    std::thread::spawn(move || {
        for stream in listener.incoming() {
            let Ok(mut stream) = stream else { continue };
            let mut reader = BufReader::new(stream.try_clone().unwrap());
            let mut line = String::new();
            while reader.read_line(&mut line).unwrap_or(0) > 0 && line != "\r\n" {
                line.clear();
            }
            let _ = stream.write_all(format!("HTTP/1.1 200 OK\r\nContent-Type: application/n-triples\r\nContent-Length: {}\r\nConnection: close\r\n\r\n", body.len()).as_bytes());
            let _ = stream.write_all(&body);
        }
    });
    url
}

/// The value of a labelled counter (`name{kind="token"}`); absent: nothing.
fn labelled(bridge: &Bridge, line: &str) -> Option<u64> {
    let counters = client::get(&format!("{}/metrics", bridge.url))
        .call()
        .unwrap()
        .into_string()
        .unwrap();
    counters.lines().find_map(|written| {
        written
            .strip_prefix(line)
            .and_then(|value| value.trim().parse().ok())
    })
}

const FLOOR: u64 = 64 << 10;

/// An account that exceeds its quota for the minute is refused whole, before anything is sent to GreyCat; another
/// account passes; a write larger than the whole quota receives 413. The counters give the bytes counted and the
/// refusals.
#[test]
fn a_writer_over_its_volume_is_refused_whole_and_another_writer_passes() {
    let (greycat, calls) = fake_greycat(empty);
    let bridge = start(&settings(&greycat, &[("BRIDGE_WRITE_MIB_PER_MINUTE", "1")]));
    let document = triples(400);
    let route = "/store?graph=http%3A%2F%2Fexample.org%2Fg";
    for _ in 0..2 {
        let (status, _, said) = write(&bridge, "a", route, "application/n-triples", &document);
        assert!((200..300).contains(&status), "{status} {said}");
    }
    assert_eq!(applied(&calls), 2);
    // 800 KiB counted: 400 KiB more would exceed the mebibyte of the minute
    let (status, retry, said) = write(&bridge, "a", route, "application/n-triples", &document);
    assert_eq!(status, 429, "{said}");
    assert!(
        said.contains("BRIDGE_WRITE_MIB_PER_MINUTE") && said.contains("Nothing was written"),
        "{said}"
    );
    assert_eq!(retry.as_deref(), Some("60"));
    // through the GreyCat-native architecture too, and a small update counts 64 KiB: 800 + 64 KiB fit, not 800 + 64 + 400
    let (status, _, said) = write(
        &bridge,
        "a",
        "/sparql",
        "application/sparql-update",
        b"INSERT DATA { <http://example.org/s> <http://example.org/p> 1 }",
    );
    assert!((200..300).contains(&status), "{status} {said}");
    let (status, retry, said) = write(
        &bridge,
        "a",
        &format!("/greycat{route}"),
        "application/n-triples",
        &document,
    );
    assert_eq!(status, 429, "GreyCat-native architecture: {said}");
    assert_eq!(retry.as_deref(), Some("60"));
    assert_eq!(
        applied(&calls)
            + calls
                .lock()
                .unwrap()
                .iter()
                .filter(|(path, _)| path.contains("update"))
                .count(),
        3,
        "nothing sent for the refusals"
    );
    // the other account has its own minute
    let (status, _, said) = write(&bridge, "b", route, "application/n-triples", &document);
    assert!((200..300).contains(&status), "b: {status} {said}");
    // larger than the whole quota: never
    let (status, retry, said) = write(&bridge, "b", route, "application/n-triples", &triples(1025));
    assert!(
        status == 413 && retry.is_none() && said.contains("will never pass"),
        "{status} {said}"
    );
    // both password accounts in the same series: no account name is written
    assert_eq!(
        labelled(&bridge, "bridge_write_bytes_total{kind=\"password\"}"),
        Some(3 * (400 << 10) + FLOOR)
    );
    assert_eq!(
        labelled(
            &bridge,
            "bridge_write_quota_refusals_total{kind=\"password\"}"
        ),
        Some(3)
    );
}

/// Runs `oxigraph-bridge token …` and returns what it prints. The keys and the tokens live only in memory.
fn token_command(arguments: &[&str], environment: &[(&str, &str)]) -> String {
    let mut command = std::process::Command::new(env!("CARGO_BIN_EXE_oxigraph-bridge"));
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
    String::from_utf8(output.stdout).unwrap().trim().to_owned()
}

/// A pair of issuer keys: (private, public).
fn keys() -> (String, String) {
    let printed = token_command(&["keys"], &[]);
    let value = |name: &str| {
        printed
            .lines()
            .find_map(|line| line.strip_prefix(name))
            .unwrap()
            .to_owned()
    };
    (
        value("BRIDGE_BISCUIT_PRIVATE_KEY="),
        value("BRIDGE_BISCUIT_PUBLIC_KEY="),
    )
}

/// An update presented with `authorization`: its status and its text.
fn update_as(bridge: &Bridge, authorization: &str, text: &str) -> (u16, String) {
    status_and_text(
        client::post(&format!("{}/sparql", bridge.url))
            .set("Authorization", authorization)
            .set("Content-Type", "application/sparql-update")
            .send_string(text),
    )
}

/// `/metrics` is read by any account of the bridge, and the platform's collector takes it away. The name of a token
/// (`token:<name>`) or of an account therefore never becomes a label there. The quota counters have one series per
/// client kind: neither the name of a token nor that of an account appears in them.
#[test]
fn no_name_of_a_token_or_an_account_is_written_in_the_counters() {
    let (greycat, calls) = fake_greycat(empty);
    let (private, public) = keys();
    let writer = token_command(
        &[
            "issue",
            "--user",
            "alice.holder@example.org",
            "--right",
            "write",
        ],
        &[("BRIDGE_BISCUIT_PRIVATE_KEY", &private)],
    );
    let account = "named-witness-writer";
    let password = "test-password-witness-0123456789-abcdefghij";
    let accounts = format!("{account}:write:{password}");
    let bridge = start(&[
        ("GREYCAT_URL", &greycat),
        ("GREYCAT_WRITE_USER", "w"),
        ("GREYCAT_WRITE_PASSWORD", "x"),
        ("SPARQL_ACCOUNTS", &accounts),
        ("BRIDGE_METRICS_OPEN", "1"),
        ("BRIDGE_TEST_PRIVATE_LOAD_TARGETS", "1"),
        ("BRIDGE_BISCUIT_PUBLIC_KEY", &public),
    ]);
    let by_password = format!(
        "Basic {}",
        base64::engine::general_purpose::STANDARD.encode(format!("{account}:{password}"))
    );
    assert_eq!(
        update_as(
            &bridge,
            &format!("Bearer {writer}"),
            "INSERT DATA { <http://example.org/s> <http://example.org/p> 1 }"
        )
        .0,
        200
    );
    assert_eq!(
        update_as(
            &bridge,
            &by_password,
            "INSERT DATA { <http://example.org/s> <http://example.org/p> 2 }"
        )
        .0,
        200
    );
    assert_eq!(applied(&calls), 2);
    let counters = client::get(&format!("{}/metrics", bridge.url))
        .call()
        .unwrap()
        .into_string()
        .unwrap();
    for name in ["alice", "holder", "example.org", "token:", account] {
        assert!(
            !counters.contains(name),
            "\"{name}\" is written in /metrics:\n{counters}"
        );
    }
    assert_eq!(
        labelled(&bridge, "bridge_write_bytes_total{kind=\"token\"}"),
        Some(FLOOR)
    );
    assert_eq!(
        labelled(&bridge, "bridge_write_bytes_total{kind=\"password\"}"),
        Some(FLOOR)
    );
}

/// A token attenuated to read only shares the quota of its holder (same name). Each of its updates, refused for its
/// right, reserves 64 KiB of the quota. Without giving it back, 16 refusals would empty a quota of one mebibyte, and
/// the holder would receive 429. The same goes for writes refused by the per-client throttle (429). A write refused
/// before anything is sent to GreyCat therefore gives its share back.
#[test]
fn writes_refused_before_any_sending_give_their_share_of_the_quota_back() {
    let (greycat, calls) = fake_greycat(empty);
    let (private, public) = keys();
    let writer = token_command(
        &["issue", "--user", "holder", "--right", "write"],
        &[("BRIDGE_BISCUIT_PRIVATE_KEY", &private)],
    );
    let reader = token_command(
        &["attenuate", "--read-only"],
        &[
            ("BRIDGE_BISCUIT_PUBLIC_KEY", public.as_str()),
            ("BRIDGE_BISCUIT_TOKEN", writer.as_str()),
        ],
    );
    // only the issuer can set a rate of its own: a second token with the same name, which shares the throttle and the
    // quota
    let slow = token_command(
        &[
            "issue",
            "--user",
            "holder",
            "--right",
            "write",
            "--limit",
            "requests_per_minute=1",
        ],
        &[("BRIDGE_BISCUIT_PRIVATE_KEY", &private)],
    );
    let bridge = start(&settings(
        &greycat,
        &[
            ("BRIDGE_WRITE_MIB_PER_MINUTE", "1"),
            ("BRIDGE_BISCUIT_PUBLIC_KEY", &public),
            ("BRIDGE_REFUSED_CREDENTIALS_PER_MINUTE", "0"),
            ("BRIDGE_REFUSED_CREDENTIALS_PER_MINUTE_48", "0"),
        ],
    ));
    let insert = "INSERT DATA { <http://example.org/s> <http://example.org/p> 1 }";
    // twenty refusals for the right of the attenuated token: more than the sixteen writes of a one-mebibyte quota
    for n in 0..20 {
        let (status, said) = update_as(&bridge, &format!("Bearer {reader}"), insert);
        assert_eq!(
            status, 403,
            "refusal {n} of the read-only attenuated token: {said}"
        );
    }
    // one write of the token at a rate of one per minute, then twenty refusals by its throttle
    let (status, said) = update_as(&bridge, &format!("Bearer {slow}"), insert);
    assert_eq!(status, 200, "{said}");
    for n in 0..20 {
        let (status, said) = update_as(&bridge, &format!("Bearer {slow}"), insert);
        assert_eq!(status, 429, "refusal {n} by the throttle: {said}");
        assert!(
            !said.contains("BRIDGE_WRITE_MIB_PER_MINUTE"),
            "refusal {n} by the quota and not by the throttle: {said}"
        );
    }
    // the holder still has its quota: 15 writes of 64 KiB fit in the mebibyte, with that of the other token
    for n in 0..15 {
        let (status, said) = update_as(&bridge, &format!("Bearer {writer}"), insert);
        assert_eq!(status, 200, "write {n} of the holder: {said}");
    }
    assert_eq!(applied(&calls), 16);
    // the seventeenth exceeds the mebibyte: the quota still holds
    let (status, said) = update_as(&bridge, &format!("Bearer {writer}"), insert);
    assert!(
        status == 429 && said.contains("BRIDGE_WRITE_MIB_PER_MINUTE"),
        "{status} {said}"
    );
}

/// A `LOAD` counts the document received: the text of the update (64 KiB at the floor) then the document. The second
/// `LOAD` of the same document exceeds the quota: it is refused whole, nothing is sent to GreyCat.
#[test]
fn a_load_counts_the_document_it_receives() {
    let (greycat, calls) = fake_greycat(empty);
    let bridge = start(&settings(&greycat, &[("BRIDGE_WRITE_MIB_PER_MINUTE", "1")]));
    let document = served(triples(700));
    let update = format!("LOAD <{document}/doc.nt> INTO GRAPH <http://example.org/l>");
    let (status, _, said) = write(
        &bridge,
        "a",
        "/sparql",
        "application/sparql-update",
        update.as_bytes(),
    );
    assert_eq!(status, 200, "{said}");
    assert_eq!(applied(&calls), 1);
    assert_eq!(
        labelled(&bridge, "bridge_write_bytes_total{kind=\"password\"}"),
        Some(FLOOR + (700 << 10))
    );
    let (status, retry, said) = write(
        &bridge,
        "a",
        "/sparql",
        "application/sparql-update",
        update.as_bytes(),
    );
    assert_eq!(status, 429, "{said}");
    assert!(
        said.contains("each LOAD document counts its size"),
        "{said}"
    );
    assert_eq!(retry.as_deref(), Some("60"));
    assert_eq!(applied(&calls), 1, "the second LOAD wrote nothing");
    // the text of the second LOAD is counted on receipt (its body is received), not its document
    assert_eq!(
        labelled(&bridge, "bridge_write_bytes_total{kind=\"password\"}"),
        Some(2 * FLOOR + (700 << 10))
    );
    assert_eq!(
        labelled(
            &bridge,
            "bridge_write_quota_refusals_total{kind=\"password\"}"
        ),
        Some(1)
    );
}

/// The storage size read from GreyCat (`diagnostic::storage_bytes`) is exposed on `/metrics`, and follows an
/// upload. The fake GreyCat grows its storage by the size of each write it receives.
#[test]
fn the_storage_size_is_exposed_and_follows_a_deposit() {
    let stored = Arc::new(AtomicU64::new(4_000_000));
    let held = Arc::clone(&stored);
    let (greycat, _) = fake_greycat(move |path, stream| {
        if path.contains("storage_bytes") {
            json(stream, held.load(Ordering::SeqCst).to_string().as_bytes());
        } else {
            if path.contains("apply") {
                held.fetch_add(1_000_000, Ordering::SeqCst);
            }
            empty(path, stream);
        }
    });
    let bridge = start(&settings(
        &greycat,
        &[("BRIDGE_STORE_SIZE_POLL_SECONDS", "1")],
    ));
    let size = || labelled(&bridge, "bridge_greycat_store_bytes ");
    until("first reading of the storage", || size().is_some());
    assert_eq!(size(), Some(4_000_000));
    let (status, _, said) = write(
        &bridge,
        "a",
        "/store?graph=http%3A%2F%2Fexample.org%2Fg",
        "application/n-triples",
        &triples(4),
    );
    assert!((200..300).contains(&status), "{status} {said}");
    until("reading after the upload", || size() == Some(5_000_000));
    assert_eq!(
        labelled(&bridge, "bridge_greycat_store_poll_failures_total "),
        Some(0)
    );
}

/// The 100 KiB literal that the tests of the production copy.
const SEED: usize = 100 << 10;
/// What the fake GreyCat says it wrote for an update of the GreyCat-native architecture: 60 copies of the seed.
const MADE: u64 = 6_000_000;

/// What `making_greycat` received: the writes of the embedded Oxigraph architecture, and the allowances.
type Seen = Arc<std::sync::Mutex<(usize, Vec<u64>)>>;

/// A fake GreyCat that holds a graph `<http://x/src>`: 60 subjects `<http://x/S0>` to `<http://x/S59>`, each with the
/// 100 KiB literal. An update of the GreyCat-native architecture (`update_counted`) says it wrote `MADE` bytes if the
/// allowance the bridge passes it covers them, and otherwise refuses it as GreyCat does ("write quota exceeded").
/// Returns its address, the writes received from the embedded Oxigraph architecture (`apply_within`) and the
/// allowances received, through both architectures.
fn making_greycat() -> (String, Seen) {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let url = format!("http://{}", listener.local_addr().unwrap());
    let seen: Seen = Arc::default();
    let kept = Arc::clone(&seen);
    std::thread::spawn(move || {
        for stream in listener.incoming() {
            let Ok(mut stream) = stream else { continue };
            let _ = stream.set_nodelay(true);
            let kept = Arc::clone(&kept);
            std::thread::spawn(move || {
                let mut reader = BufReader::new(stream.try_clone().unwrap());
                while let Some((first, authorization, body)) = read_request(&mut reader) {
                    if let Some(answer) = accounts_answer(&first, authorization.as_deref(), &body) {
                        json(&mut stream, answer.as_bytes());
                        continue;
                    }
                    let path = first.split(' ').nth(1).unwrap_or("").to_owned();
                    let args: serde_json::Value = serde_json::from_slice(&body).unwrap_or_default();
                    if path.contains("scan") {
                        let literal = format!("\"{}\"", "a".repeat(SEED));
                        let rows: Vec<serde_json::Value> = if args[0] == "<http://x/src>" {
                            (0..60)
                                .map(|n| format!("<http://x/S{n}>"))
                                .filter(|subject| args[1].is_null() || args[1] == subject.as_str())
                                .map(|subject| serde_json::json!({"g": "<http://x/src>", "s": subject, "p": "<http://x/t>", "o": literal}))
                                .collect()
                        } else {
                            Vec::new()
                        };
                        json(
                            &mut stream,
                            serde_json::json!({"rows": rows, "next": null})
                                .to_string()
                                .as_bytes(),
                        );
                    } else if path.contains("triples_held") {
                        // the copies go onto new subjects: none is already held
                        json(&mut stream, none_held(&body).as_bytes());
                    } else if path.contains("sparql_api::graphs") {
                        json(&mut stream, b"[\"<http://x/src>\"]");
                    } else if path.contains("described") {
                        // what GreyCat says of the update to a token: an insertion into <http://x/dst>
                        let summary = serde_json::to_string(
                            r#"{"form":null,"updates":["insert"],"targets":["<http://x/dst>"],"words":false,"service":false}"#,
                        )
                        .unwrap();
                        json(&mut stream, summary.as_bytes());
                    } else if path.contains("update") {
                        let most = args
                            .as_array()
                            .and_then(|list| list.last())
                            .and_then(serde_json::Value::as_u64)
                            .expect("the allowance, as last argument");
                        kept.lock().unwrap().1.push(most);
                        if most >= MADE {
                            json(&mut stream, MADE.to_string().as_bytes());
                        } else {
                            let refused = format!(
                                "{{\"message\":\"execution: write quota exceeded: this update needs {MADE} bytes of triples, more than the {most} the bridge reserved for it on the client's write volume quota (BRIDGE_WRITE_MIB_PER_MINUTE). Nothing was written.\"}}"
                            );
                            let _ = stream.write_all(format!("HTTP/1.1 400 Bad Request\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{refused}", refused.len()).as_bytes());
                        }
                    } else {
                        if path.contains("apply") {
                            // the allowance of the embedded Oxigraph architecture, as last argument: what the bridge
                            // counted for the send
                            let most = args
                                .as_array()
                                .and_then(|list| list.get(4))
                                .and_then(serde_json::Value::as_u64)
                                .expect("the allowance, as fifth argument");
                            let mut seen = kept.lock().unwrap();
                            seen.0 += 1;
                            seen.1.push(most);
                        }
                        empty(&path, &mut stream);
                    }
                }
            });
        }
    });
    (url, seen)
}

/// An update of about 400 bytes that copies the seed onto 60 new subjects.
fn sixty_copies() -> String {
    let values: String = (0..60).map(|n| format!(" {n}")).collect();
    format!(
        "INSERT {{ GRAPH <http://x/dst> {{ ?s <http://x/c> ?t }} }} WHERE {{ GRAPH <http://x/src> {{ <http://x/S0> <http://x/t> ?t }} VALUES ?a {{{values} }} BIND(IRI(CONCAT(\"http://x/s\", STR(?a))) AS ?s) }}"
    )
}

/// The bytes of the triples written by `sixty_copies`: subject, predicate and object of each.
fn sixty_copies_bytes() -> u64 {
    (0..60)
        .map(|n| (format!("<http://x/s{n}>").len() + "<http://x/c>".len() + SEED + 2) as u64)
        .sum()
}

/// Embedded Oxigraph architecture: an update of 400 bytes that makes GreyCat write 6 MB is counted 6 MB, before the
/// send, and leaves with these 6 MB as its allowance. Under a quota that does not cover them, it is refused whole:
/// nothing goes to GreyCat.
#[test]
fn embedded_an_update_of_400_bytes_that_writes_6_mb_is_counted_6_mb() {
    let text = sixty_copies();
    assert!(text.len() < 512, "{}", text.len());
    let (greycat, seen) = making_greycat();
    let bridge = start(&settings(&greycat, &[("BRIDGE_WRITE_MIB_PER_MINUTE", "8")]));
    let (status, _, said) = write(
        &bridge,
        "a",
        "/sparql",
        "application/sparql-update",
        text.as_bytes(),
    );
    assert_eq!(status, 200, "{said}");
    assert_eq!(seen.lock().unwrap().0, 1);
    let made = sixty_copies_bytes();
    assert!(made > 6_000_000);
    assert_eq!(
        labelled(&bridge, "bridge_write_bytes_total{kind=\"password\"}"),
        Some(made)
    );
    // GreyCat receives what the bridge counted as its allowance: it counts by itself and refuses beyond it
    assert_eq!(seen.lock().unwrap().1, vec![made]);
    // the same, again within the minute: 6 MB more would exceed the 8 MiB, refused before the send, with the delay
    let (status, retry, said) = write(
        &bridge,
        "a",
        "/sparql",
        "application/sparql-update",
        text.as_bytes(),
    );
    assert_eq!(status, 429, "{said}");
    assert!(
        said.contains("BRIDGE_WRITE_MIB_PER_MINUTE") && said.contains("Nothing was written"),
        "{said}"
    );
    assert_eq!(retry.as_deref(), Some("60"));
    assert_eq!(seen.lock().unwrap().0, 1, "nothing sent for the refusal");
    // under a quota of one mebibyte, it will never pass: 413
    let (greycat, seen) = making_greycat();
    let bridge = start(&settings(&greycat, &[("BRIDGE_WRITE_MIB_PER_MINUTE", "1")]));
    let (status, retry, said) = write(
        &bridge,
        "a",
        "/sparql",
        "application/sparql-update",
        text.as_bytes(),
    );
    assert!(
        status == 413 && retry.is_none() && said.contains("will never pass"),
        "{status} {said}"
    );
    assert_eq!(seen.lock().unwrap().0, 0);
    assert_eq!(
        labelled(&bridge, "bridge_write_bytes_total{kind=\"password\"}"),
        Some(FLOOR)
    );
}

/// An upload that can never fit with its own body: under a quota of 1 MiB, a Turtle body of about 560 KiB whose
/// triples, once their prefix is expanded, make about 1.15 MB. What it asks for beyond its body fits in the quota,
/// but not together with its body, which is held until the request ends: 413 without `Retry-After`, never a 429 that
/// a client would follow for ever. Nothing is sent to GreyCat.
#[test]
fn an_upload_whose_expanded_triples_exceed_the_quota_with_its_body_is_413() {
    let (greycat, calls) = fake_greycat(empty);
    let bridge = start(&settings(&greycat, &[("BRIDGE_WRITE_MIB_PER_MINUTE", "1")]));
    let namespace = format!("http://example.org/{}/", "n".repeat(500));
    let mut body = format!("@prefix p: <{namespace}> .\n");
    for n in 0..600 {
        body.push_str(&format!("p:s{n:04} p:p \"{}\" .\n", "v".repeat(900)));
    }
    // each triple: `<namespace s0000>`, `<namespace p>` and the quoted value
    let expanded: usize = (0..600)
        .map(|_| (namespace.len() + 7) + (namespace.len() + 3) + 902)
        .sum();
    assert!(
        body.len() < 600 << 10 && expanded > 1 << 20,
        "{} {expanded}",
        body.len()
    );
    assert!(expanded - body.len() < 1 << 20);
    let (status, retry, said) = write(
        &bridge,
        "a",
        "/store?graph=http%3A%2F%2Fexample.org%2Fbig",
        "text/turtle",
        body.as_bytes(),
    );
    assert!(
        status == 413 && retry.is_none() && said.contains("will never pass"),
        "{status} {retry:?} {said}"
    );
    assert_eq!(applied(&calls), 0);
}

/// Embedded Oxigraph architecture: `COPY` and `ADD` count what they copy, 60 triples of 100 KiB, and do not leave
/// beyond the quota.
#[test]
fn embedded_copy_and_add_count_what_they_copy() {
    let copied: u64 = (0..60)
        .map(|n| (format!("<http://x/S{n}>").len() + "<http://x/t>".len() + SEED + 2) as u64)
        .sum();
    for op in ["COPY", "ADD"] {
        let (greycat, seen) = making_greycat();
        let bridge = start(&settings(&greycat, &[("BRIDGE_WRITE_MIB_PER_MINUTE", "8")]));
        let text = format!("{op} <http://x/src> TO <http://x/dst>");
        let (status, _, said) = write(
            &bridge,
            "a",
            "/sparql",
            "application/sparql-update",
            text.as_bytes(),
        );
        assert_eq!(status, 200, "{op}: {said}");
        assert_eq!(
            labelled(&bridge, "bridge_write_bytes_total{kind=\"password\"}"),
            Some(copied),
            "{op}"
        );
        let (status, retry, said) = write(
            &bridge,
            "a",
            "/sparql",
            "application/sparql-update",
            text.as_bytes(),
        );
        assert_eq!(status, 429, "{op}: {said}");
        assert_eq!(retry.as_deref(), Some("60"), "{op}");
        assert_eq!(
            seen.lock().unwrap().0,
            1,
            "{op}: nothing sent for the refusal"
        );
    }
}

/// GreyCat-native architecture: GreyCat computes the update. The bridge passes it what it reserved on the client's
/// quota; GreyCat returns what it wrote, and the bridge counts it: 6 MB for 400 bytes received. Beyond the slice the
/// bridge reserved first, GreyCat refuses it outright and says what it needs; the bridge reserves exactly that and runs
/// it once more. When what it needs does not fit in what is left, the client receives the quota refusal (429 with
/// `Retry-After: 60`, or 413 when it needs more than the whole minute).
#[test]
fn greycat_native_an_update_of_400_bytes_that_writes_6_mb_is_counted_6_mb() {
    let text = sixty_copies();
    let (greycat, seen) = making_greycat();
    let bridge = start(&settings(&greycat, &[("BRIDGE_WRITE_MIB_PER_MINUTE", "8")]));
    let (status, _, said) = write(
        &bridge,
        "a",
        "/greycat/sparql",
        "application/sparql-update",
        text.as_bytes(),
    );
    assert_eq!(status, 200, "{said}");
    assert_eq!(
        labelled(&bridge, "bridge_write_bytes_total{kind=\"password\"}"),
        Some(MADE)
    );
    // the allowances passed to GreyCat: first the counted body and the slice (a sixteenth of the quota), refused
    // without writing anything, then exactly what GreyCat said the update needs
    assert_eq!(seen.lock().unwrap().1, vec![FLOOR + (512 << 10), MADE]);
    let (status, retry, said) = write(
        &bridge,
        "a",
        "/greycat/sparql",
        "application/sparql-update",
        text.as_bytes(),
    );
    assert_eq!(status, 429, "{said}");
    assert!(
        said.contains("BRIDGE_WRITE_MIB_PER_MINUTE") && said.contains("Nothing was written"),
        "{said}"
    );
    assert_eq!(retry.as_deref(), Some("60"));
    // the second one had its slice, then the 6 MB it needs no longer fit in what is left: refused without a second
    // run, with `Retry-After: 60`
    assert_eq!(seen.lock().unwrap().1[2..], [FLOOR + (512 << 10)]);
    // refused by GreyCat, it counts only its body
    assert_eq!(
        labelled(&bridge, "bridge_write_bytes_total{kind=\"password\"}"),
        Some(MADE + FLOOR)
    );
    assert_eq!(
        labelled(
            &bridge,
            "bridge_write_quota_refusals_total{kind=\"password\"}"
        ),
        Some(1)
    );
    let (greycat, _) = making_greycat();
    let bridge = start(&settings(&greycat, &[("BRIDGE_WRITE_MIB_PER_MINUTE", "1")]));
    let (status, retry, said) = write(
        &bridge,
        "a",
        "/greycat/sparql",
        "application/sparql-update",
        text.as_bytes(),
    );
    assert!(
        status == 413 && retry.is_none() && said.contains("will never pass"),
        "{status} {said}"
    );
}

/// GreyCat-native architecture, a token update: it is computed in a compute process, which the bridge launches again
/// for the second run, with exactly what GreyCat said the update needs. Only what it wrote stays counted.
#[test]
fn greycat_native_a_token_update_runs_again_in_a_new_compute_process_with_exactly_what_it_needs() {
    let (greycat, seen) = making_greycat();
    let (private, public) = keys();
    let writer = token_command(
        &["issue", "--user", "holder", "--right", "write"],
        &[("BRIDGE_BISCUIT_PRIVATE_KEY", &private)],
    );
    let bridge = start(&settings(
        &greycat,
        &[
            ("BRIDGE_WRITE_MIB_PER_MINUTE", "8"),
            ("BRIDGE_BISCUIT_PUBLIC_KEY", &public),
            ("BRIDGE_TOKENS_GREYCAT_NATIVE", "1"),
        ],
    ));
    let (status, said) = status_and_text(
        client::post(&format!("{}/greycat/sparql", bridge.url))
            .set("Authorization", &format!("Bearer {writer}"))
            .set("Content-Type", "application/sparql-update")
            // the fake GreyCat says any update writes `MADE` bytes
            .send_string("INSERT DATA { <http://x/a> <http://x/b> 1 }"),
    );
    assert_eq!(status, 200, "{said}");
    assert_eq!(seen.lock().unwrap().1, vec![FLOOR + (512 << 10), MADE]);
    assert_eq!(
        labelled(&bridge, "bridge_write_bytes_total{kind=\"token\"}"),
        Some(MADE)
    );
}

/// What a scripted fake GreyCat answers to the `n`-th update it receives (from 0), with the allowance `most`: the
/// bytes written, or a refusal text (HTTP 400).
type Script = fn(usize, u64) -> Result<u64, String>;

/// A fake GreyCat whose updates of the GreyCat-native architecture answer as `script` says. Returns its address and
/// the allowances received.
fn scripted_greycat(script: Script) -> (String, Arc<std::sync::Mutex<Vec<u64>>>) {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let url = format!("http://{}", listener.local_addr().unwrap());
    let seen: Arc<std::sync::Mutex<Vec<u64>>> = Arc::default();
    let kept = Arc::clone(&seen);
    std::thread::spawn(move || {
        for stream in listener.incoming() {
            let Ok(mut stream) = stream else { continue };
            let _ = stream.set_nodelay(true);
            let kept = Arc::clone(&kept);
            std::thread::spawn(move || {
                let mut reader = BufReader::new(stream.try_clone().unwrap());
                while let Some((first, authorization, body)) = read_request(&mut reader) {
                    if let Some(answer) = accounts_answer(&first, authorization.as_deref(), &body) {
                        json(&mut stream, answer.as_bytes());
                        continue;
                    }
                    let path = first.split(' ').nth(1).unwrap_or("").to_owned();
                    if path.contains("triples_held") {
                        json(&mut stream, none_held(&body).as_bytes());
                        continue;
                    }
                    if path.contains("described") {
                        // what GreyCat says of the update to a token: an insertion into the default graph
                        let summary = serde_json::to_string(
                            r#"{"form":null,"updates":["insert"],"targets":["default"],"words":false,"service":false}"#,
                        )
                        .unwrap();
                        json(&mut stream, summary.as_bytes());
                        continue;
                    }
                    if !path.contains("sparql_api::update") {
                        empty(&path, &mut stream);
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
                    let n = {
                        let mut seen = kept.lock().unwrap();
                        seen.push(most);
                        seen.len() - 1
                    };
                    match script(n, most) {
                        Ok(written) => json(&mut stream, written.to_string().as_bytes()),
                        Err(text) => {
                            let refused = serde_json::json!({ "message": text }).to_string();
                            let _ = stream.write_all(format!("HTTP/1.1 400 Bad Request\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{refused}", refused.len()).as_bytes());
                        }
                    }
                }
            });
        }
    });
    (url, seen)
}

/// GreyCat's refusal of an update: it needs `bytes`, and other operations follow if `follows`.
fn needs(bytes: u64, follows: bool, most: u64) -> String {
    let more = if follows {
        " (other operations follow)"
    } else {
        ""
    };
    format!(
        "execution: write quota exceeded: this update needs {bytes} bytes{more}, more than the {most} the bridge reserved for it on the client's write volume quota (BRIDGE_WRITE_MIB_PER_MINUTE). Nothing was written."
    )
}

/// An update through the GreyCat-native architecture by account `a`, under a quota of 8 MiB (a slice of 512 KiB):
/// status, `Retry-After`, text, and the bridge to read its counters.
fn native_update(
    script: Script,
    more: &[(&str, &str)],
) -> (u16, Option<String>, String, Bridge, Vec<u64>) {
    let (greycat, seen) = scripted_greycat(script);
    let mut settings = settings(&greycat, &[("BRIDGE_WRITE_MIB_PER_MINUTE", "8")]);
    settings.extend(more);
    let bridge = start(&settings);
    let (status, retry, said) = write(
        &bridge,
        "a",
        "/greycat/sparql",
        "application/sparql-update",
        b"INSERT DATA { <http://x/a> <http://x/b> 1 }",
    );
    let seen = seen.lock().unwrap().clone();
    (status, retry, said, bridge, seen)
}

const SLICE: u64 = 512 << 10;
const QUOTA: u64 = 8 << 20;

/// A single remaining operation whose second run needs more than its first run reported (what it reads changed in
/// between): 409 with a fixed text, nothing more counted than the body, no third run.
#[test]
fn greycat_native_a_second_run_that_needs_more_is_refused_409_and_never_run_a_third_time() {
    let (status, retry, said, bridge, seen) =
        native_update(|n, most| Err(needs(MADE + n as u64, false, most)), &[]);
    assert!(
        status == 409 && retry.is_none() && said.contains("changed between the two runs"),
        "{status} {said}"
    );
    assert_eq!(seen, vec![FLOOR + SLICE, MADE]);
    assert_eq!(
        labelled(&bridge, "bridge_write_bytes_total{kind=\"password\"}"),
        Some(FLOOR)
    );
    // a 409 is not a per-client rate limit refusal (429)
    assert_eq!(labelled(&bridge, "bridge_rate_limited_total "), Some(0));
    assert_eq!(
        labelled(
            &bridge,
            "bridge_write_quota_refusals_total{kind=\"password\"}"
        ),
        Some(1)
    );
    // nothing was written, so the body of the refused update was given back: the whole quota is free at once
    assert_whole_quota_free(&bridge);
}

/// A write of exactly the whole quota (8 MiB) by account `a`: it passes only if nothing is counted for `a`.
fn assert_whole_quota_free(bridge: &Bridge) {
    let (status, retry, said) = write(
        bridge,
        "a",
        "/store?graph=http%3A%2F%2Fe%2Fwhole",
        "application/n-triples",
        &triples((QUOTA >> 10) as usize),
    );
    assert!((200..300).contains(&status), "{status} {retry:?} {said}");
}

/// A request that already received a `LOAD` document, and whose next document does not fit now, gets 429 with
/// `Retry-After: 60`, the length of the window, like every refusal of the quota; never a 413, since it does not
/// exceed the quota on its own.
#[test]
fn a_request_that_keeps_a_document_is_told_to_come_back_in_sixty_seconds() {
    let (greycat, calls) = fake_greycat(empty);
    let bridge = start(&settings(&greycat, &[("BRIDGE_WRITE_MIB_PER_MINUTE", "1")]));
    let (status, _, said) = write(
        &bridge,
        "a",
        "/store?graph=http%3A%2F%2Fe%2Fg",
        "application/n-triples",
        &triples(400),
    );
    assert!((200..300).contains(&status), "{status} {said}");
    // 400 KiB in the window; the update counts 64 KiB, then 300 KiB (fits), then 300 KiB more (does not fit now,
    // although 64 + 300 + 300 KiB would fit in the quota on their own)
    let document = served(triples(300));
    let update = format!(
        "LOAD <{document}/one.nt> INTO GRAPH <http://e/one> ; LOAD <{document}/two.nt> INTO GRAPH <http://e/two>"
    );
    let (status, retry, said) = write(
        &bridge,
        "a",
        "/sparql",
        "application/sparql-update",
        update.as_bytes(),
    );
    assert!(
        status == 429 && said.contains("each LOAD document counts its size"),
        "{status} {said}"
    );
    assert_eq!(retry.as_deref(), Some("60"));
    assert_eq!(applied(&calls), 1, "only the first upload was written");
}

/// A refusal on the quota that states no figure: GreyCat and the bridge do not match. 500, never counted as a quota
/// refusal, and no second run.
#[test]
fn greycat_native_a_quota_refusal_without_a_figure_is_an_internal_error() {
    let (status, _, said, bridge, seen) = native_update(
        |_, _| Err("execution: write quota exceeded: something else. Nothing was written.".into()),
        &[],
    );
    assert!(
        status == 500 && said.contains("without stating the number of bytes"),
        "{status} {said}"
    );
    assert_eq!(seen, vec![FLOOR + SLICE]);
    assert_eq!(
        labelled(
            &bridge,
            "bridge_write_quota_refusals_total{kind=\"password\"}"
        ),
        Some(0)
    );
}

/// Other operations follow the one refused: the second run receives the whole free rest of the quota, not only what
/// the update needed so far, and only what it wrote stays counted.
#[test]
fn greycat_native_with_operations_following_the_second_run_has_the_whole_free_rest() {
    let (status, _, said, bridge, seen) = native_update(
        |n, most| {
            if n == 0 {
                Err(needs(SLICE + FLOOR + 1, true, most))
            } else {
                Ok(MADE)
            }
        },
        &[],
    );
    assert_eq!(status, 200, "{said}");
    assert_eq!(seen, vec![FLOOR + SLICE, QUOTA]);
    assert_eq!(
        labelled(&bridge, "bridge_write_bytes_total{kind=\"password\"}"),
        Some(MADE)
    );
}

/// With the whole free rest, the second run is refused again: a later operation writes more. 429 with a delay when the
/// whole quota could hold what it needs now, 413 when it could not.
#[test]
fn greycat_native_a_second_run_refused_with_the_whole_rest_is_429_or_413() {
    let (status, retry, said, bridge, seen) = native_update(
        |n, most| {
            Err(needs(
                if n == 0 { SLICE + FLOOR + 1 } else { QUOTA },
                n == 0,
                most,
            ))
        },
        &[],
    );
    assert!(
        status == 429 && said.contains("BRIDGE_WRITE_MIB_PER_MINUTE"),
        "{status} {said}"
    );
    assert_eq!(retry.as_deref(), Some("60"));
    assert_eq!(seen, vec![FLOOR + SLICE, QUOTA]);
    // the 429 is counted as a rate limit refusal, the 413 below is not
    assert_eq!(labelled(&bridge, "bridge_rate_limited_total "), Some(1));
    let (status, retry, said, bridge, seen) = native_update(
        |n, most| {
            Err(needs(
                if n == 0 { SLICE + FLOOR + 1 } else { QUOTA + 1 },
                n == 0,
                most,
            ))
        },
        &[],
    );
    assert!(
        status == 413 && retry.is_none() && said.contains("will never pass"),
        "{status} {said}"
    );
    assert_eq!(seen.len(), 2);
    assert_eq!(labelled(&bridge, "bridge_rate_limited_total "), Some(0));
    // nothing was written, so the body of the refused update was given back: the whole quota is free at once
    assert_whole_quota_free(&bridge);
}

/// A client limited to one request per minute still makes an update that needs a second run: the second run takes
/// its unit as a debt, paid back by waiting before the next request.
#[test]
fn greycat_native_a_client_at_one_request_per_minute_still_passes_an_update_with_a_second_run() {
    let (status, _, said, bridge, seen) = native_update(
        |n, most| {
            if n == 0 {
                Err(needs(MADE, false, most))
            } else {
                Ok(MADE)
            }
        },
        &[("BRIDGE_CLIENT_REQUESTS_PER_MINUTE", "1")],
    );
    assert_eq!(status, 200, "{said}");
    assert_eq!(seen, vec![FLOOR + SLICE, MADE]);
    let (status, retry, said) = write(
        &bridge,
        "a",
        "/greycat/sparql",
        "application/sparql-update",
        b"INSERT DATA { <http://x/a> <http://x/b> 2 }",
    );
    assert!(
        status == 429
            && said.contains("BRIDGE_CLIENT_REQUESTS_PER_MINUTE")
            && retry.is_some_and(|retry| retry.parse::<u64>().unwrap() > 60),
        "{status} {said}"
    );
}

/// A GreyCat error that quotes the words of the quota refusal away from its start (a parse error citing the client's
/// text) stays that error: no second run, nothing counted as a quota refusal.
#[test]
fn greycat_native_an_error_that_quotes_the_quota_refusal_is_not_one() {
    let (status, _, said, _, seen) = native_update(
        |_, _| Err("parse error near 'write quota exceeded: this update needs 5 bytes'".into()),
        &[],
    );
    assert!(
        (400..500).contains(&status) && status != 409 && status != 413 && status != 429,
        "{status} {said}"
    );
    assert_eq!(seen, vec![FLOOR + SLICE]);
}

/// A token update whose refused operation others follow: its second run, in a new compute process, receives the whole
/// free rest of the quota.
#[test]
fn greycat_native_a_token_update_with_operations_following_runs_again_with_the_whole_free_rest() {
    let (greycat, seen) = scripted_greycat(|n, most| {
        if n == 0 {
            Err(needs(SLICE + FLOOR + 1, true, most))
        } else {
            Ok(MADE)
        }
    });
    let (private, public) = keys();
    let writer = token_command(
        &["issue", "--user", "holder", "--right", "write"],
        &[("BRIDGE_BISCUIT_PRIVATE_KEY", &private)],
    );
    let bridge = start(&settings(
        &greycat,
        &[
            ("BRIDGE_WRITE_MIB_PER_MINUTE", "8"),
            ("BRIDGE_BISCUIT_PUBLIC_KEY", &public),
            ("BRIDGE_TOKENS_GREYCAT_NATIVE", "1"),
        ],
    ));
    let (status, said) = status_and_text(
        client::post(&format!("{}/greycat/sparql", bridge.url))
            .set("Authorization", &format!("Bearer {writer}"))
            .set("Content-Type", "application/sparql-update")
            .send_string("INSERT DATA { <http://x/a> <http://x/b> 1 }"),
    );
    assert_eq!(status, 200, "{said}");
    assert_eq!(*seen.lock().unwrap(), vec![FLOOR + SLICE, QUOTA]);
    assert_eq!(
        labelled(&bridge, "bridge_write_bytes_total{kind=\"token\"}"),
        Some(MADE)
    );
}

/// Waits for a condition to hold, 20 s at most: the reading runs every second.
fn until(what: &str, done: impl Fn() -> bool) {
    let started = Instant::now();
    while !done() {
        assert!(
            started.elapsed() < Duration::from_secs(20),
            "never happened: {what}"
        );
        std::thread::sleep(Duration::from_millis(50));
    }
}
