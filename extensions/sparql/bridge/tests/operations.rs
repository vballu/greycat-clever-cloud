//! Integration tests: the real bridge program is started, and queried over HTTP.
//!
//! They cover the wiring that the unit tests do not see: reading the settings at start-up, the response headers, the
//! per-client throttle, the refusal of a body that is too large, the counters and the shutdown.
//! GreyCat is not started: its address points at a closed port. `ASK {}` is answered without it.
//!
//! A body larger than the ceiling is refused, never silently cut: `a_body_over_the_ceiling_is_refused_not_cut`.

mod client;
mod common;

use std::io::Read;
use std::net::TcpListener;
use std::process::{Child, Command, Stdio};
use std::time::Duration;

struct Bridge {
    child: Child,
    url: String,
}

impl Drop for Bridge {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

/// A GreyCat that holds only the list of revoked tokens: `taken_back` returns what `list` holds (nothing: the
/// connection is closed, GreyCat does not answer), the bridge's login is accepted, and every other call finds the
/// connection closed, like a closed port. The bridge refuses every token until it has read this list once; the token
/// tests without GreyCat therefore need it.
fn revocations_only(list: std::sync::Arc<std::sync::Mutex<Option<String>>>) -> String {
    use std::io::{BufReader, Write};
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let url = format!("http://{}", listener.local_addr().unwrap());
    std::thread::spawn(move || {
        for stream in listener.incoming() {
            let Ok(mut stream) = stream else { continue };
            let list = std::sync::Arc::clone(&list);
            std::thread::spawn(move || {
                let mut reader = BufReader::new(stream.try_clone().unwrap());
                let Some((first, authorization, body)) = common::read_request(&mut reader) else {
                    return;
                };
                // the accounts' login and their permissions, then the list of revoked tokens
                let answer = common::accounts_answer(&first, authorization.as_deref(), &body)
                    .or_else(|| {
                        if first.contains("taken_back") {
                            list.lock().unwrap().clone()
                        } else {
                            None
                        }
                    });
                if let Some(answer) = answer {
                    let _ = stream.write_all(format!("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\nContent-Length: {}\r\n\r\n{answer}", answer.len()).as_bytes());
                }
                let _ = stream.shutdown(std::net::Shutdown::Both);
            });
        }
    });
    url
}

/// Starts the bridge with these settings and waits for it to answer.
///
/// Three precautions: the error output goes nowhere rather than into a pipe that nobody reads, and that would block
/// the bridge once full; the log goes into a pipe read at the end by the tests that want it, and it stays small; the
/// port is the one the system gives the bridge (`PORT=0`), read from its "listening" line. A port drawn then released
/// could be taken in the meantime by another process on the machine, and the test would then talk to another server
/// than its own (see `common::listening_address`).
fn start(settings: &[(&str, &str)]) -> Bridge {
    let mut command = Command::new(env!("CARGO_BIN_EXE_oxigraph-bridge"));
    command
        .env_clear()
        .env("GREYCAT_URL", common::accounts_only())
        .env("PORT", "0");
    // with tokens, the bridge asks for the name of its database: a test that does not give it is called "test"
    let tokens = settings
        .iter()
        .any(|(name, _)| *name == "BRIDGE_BISCUIT_PUBLIC_KEY");
    if tokens
        && !settings
            .iter()
            .any(|(name, _)| *name == "BRIDGE_INSTANCE_NAME")
    {
        command.env("BRIDGE_INSTANCE_NAME", "test");
    }
    // and it must have read the list of revoked tokens once: a GreyCat that holds only that list, empty
    if tokens && !settings.iter().any(|(name, _)| *name == "GREYCAT_URL") {
        command.env(
            "GREYCAT_URL",
            revocations_only(std::sync::Arc::new(std::sync::Mutex::new(Some(
                "[]".to_owned(),
            )))),
        );
    }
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
        url: String::new(),
    };
    bridge.url = format!(
        "http://{}",
        common::listening_address(&mut bridge.child).expect("the bridge stopped before listening")
    );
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

/// The status and the headers of a response, whether it is a success or an error.
fn outcome(result: Result<client::Response, client::Error>) -> client::Response {
    match result {
        Ok(response) | Err(client::Error::Status(_, response)) => response,
        Err(e) => panic!("no response: {e}"),
    }
}

fn ask(bridge: &Bridge) -> client::Response {
    outcome(
        client::post(&format!("{}/sparql", bridge.url))
            .set("Content-Type", "application/sparql-query")
            .send_string("ASK {}"),
    )
}

#[test]
fn health_tells_the_bridge_from_greycat() {
    let bridge = start(&[]);
    // the bridge runs; GreyCat does not answer
    assert_eq!(
        outcome(client::get(&format!("{}/", bridge.url)).call()).status(),
        200
    );
    let whole = outcome(client::get(&format!("{}/health", bridge.url)).call());
    assert_eq!(whole.status(), 503);
    assert!(
        whole
            .into_string()
            .unwrap()
            .contains("GreyCat does not answer")
    );
}

#[test]
fn every_answer_carries_its_identifier_and_two_requests_have_two() {
    let bridge = start(&[]);
    let first = ask(&bridge);
    assert_eq!(first.status(), 200);
    let (a, b) = (
        first.header("X-Request-Id").unwrap().to_owned(),
        ask(&bridge).header("X-Request-Id").unwrap().to_owned(),
    );
    assert!(a.starts_with('r') && a != b);
}

#[test]
fn a_body_over_the_ceiling_is_refused_not_cut() {
    let bridge = start(&[("BRIDGE_UPLOAD_MAX_MIB", "1")]);
    let post = |size: usize| {
        let body = format!("ASK {{}} #{}", "x".repeat(size));
        outcome(
            client::post(&format!("{}/sparql", bridge.url))
                .set("Content-Type", "application/sparql-query")
                .send_string(&body),
        )
    };
    // under the ceiling, the request passes; above it, it is refused whole
    assert_eq!(post(1000).status(), 200);
    let refused = post(1 << 20);
    assert_eq!(refused.status(), 413);
    assert!(
        refused
            .into_string()
            .unwrap()
            .contains("BRIDGE_UPLOAD_MAX_MIB")
    );
}

#[test]
fn a_client_over_its_rate_is_told_when_to_come_back() {
    let bridge = start(&[("BRIDGE_CLIENT_REQUESTS_PER_MINUTE", "2")]);
    assert_eq!((ask(&bridge).status(), ask(&bridge).status()), (200, 200));
    let slowed = ask(&bridge);
    assert_eq!(slowed.status(), 429);
    // 30 seconds for one request at 2 per minute; 29 if the second ticked over between the two calls
    assert!(
        matches!(slowed.header("Retry-After"), Some("30" | "29")),
        "{:?}",
        slowed.header("Retry-After")
    );
    // health checks are never throttled
    assert_eq!(
        outcome(client::get(&format!("{}/", bridge.url)).call()).status(),
        200
    );
}

#[test]
fn metrics_need_an_account_count_the_requests_and_are_compressed_on_demand() {
    let bridge = start(&[
        ("SPARQL_USER", "tester"),
        ("SPARQL_PASSWORD", "test-password-aaaaaaaaaaaaaaaaaaaaaa"),
        (
            "SPARQL_ACCOUNTS",
            "other:read:test-secret-0123456789-abcdefghijk",
        ),
    ]);
    let metrics = format!("{}/metrics", bridge.url);
    assert_eq!(outcome(client::get(&metrics).call()).status(), 401);
    // "tester" and "other" with their test passwords, in base64 (at least 32 characters)
    let (first_account, other_account) = (
        "Basic dGVzdGVyOnRlc3QtcGFzc3dvcmQtYWFhYWFhYWFhYWFhYWFhYWFhYWFhYQ==",
        "Basic b3RoZXI6dGVzdC1zZWNyZXQtMDEyMzQ1Njc4OS1hYmNkZWZnaGlqaw==",
    );
    let asked = outcome(
        client::post(&format!("{}/sparql", bridge.url))
            .set("Authorization", other_account)
            .set("Content-Type", "application/sparql-query")
            .send_string("ASK {}"),
    );
    assert_eq!(asked.status(), 200);
    let text = outcome(
        client::get(&metrics)
            .set("Authorization", first_account)
            .call(),
    )
    .into_string()
    .unwrap();
    assert!(
        text.contains("bridge_requests_total{architecture=\"oxigraph\",status=\"200\"} 1\n"),
        "{text}"
    );
    assert!(text.contains("bridge_requests_processing 0\n"));
    // compressed when the client asks for it: the body starts with the gzip signature
    // (the request is written by hand: the tests' HTTP client would decompress silently)
    let mut stream =
        std::net::TcpStream::connect(bridge.url.trim_start_matches("http://")).unwrap();
    let request = format!(
        "GET /metrics HTTP/1.1\r\nHost: bridge\r\nAuthorization: {first_account}\r\nAccept-Encoding: gzip\r\nConnection: close\r\n\r\n"
    );
    std::io::Write::write_all(&mut stream, request.as_bytes()).unwrap();
    let mut raw = Vec::new();
    stream.read_to_end(&mut raw).unwrap();
    let split = raw.windows(4).position(|w| w == b"\r\n\r\n").unwrap();
    let head = String::from_utf8_lossy(&raw[..split]).to_ascii_lowercase();
    assert!(head.contains("content-encoding: gzip"), "{head}");
    assert!(head.contains("vary: accept-encoding"));
    assert!(raw[split + 4..].windows(2).any(|w| w == [0x1f, 0x8b]));
    // without asking for it, the response arrives as it is
    let plain = outcome(
        client::get(&metrics)
            .set("Authorization", first_account)
            .set("Accept-Encoding", "identity")
            .call(),
    );
    assert_eq!(plain.header("Content-Encoding"), None);
}

#[test]
fn a_browser_is_answered_when_an_origin_is_allowed() {
    let bridge = start(&[("BRIDGE_CORS_ORIGIN", "https://example.test")]);
    let preflight = outcome(client::request("OPTIONS", &format!("{}/sparql", bridge.url)).call());
    assert_eq!(preflight.status(), 204);
    assert_eq!(
        preflight.header("Access-Control-Allow-Origin"),
        Some("https://example.test")
    );
    assert_eq!(
        ask(&bridge).header("Access-Control-Allow-Origin"),
        Some("https://example.test")
    );
    // without the setting, no CORS header
    assert_eq!(ask(&start(&[])).header("Access-Control-Allow-Origin"), None);
}

#[test]
fn a_setting_that_cannot_be_read_stops_the_start_with_its_name() {
    let run = |name: &str, value: &str| {
        let output = Command::new(env!("CARGO_BIN_EXE_oxigraph-bridge"))
            .env_clear()
            .env("GREYCAT_URL", "http://127.0.0.1:9")
            .env("PORT", "0")
            .env(name, value)
            .output()
            .unwrap();
        (
            output.status.code(),
            String::from_utf8_lossy(&output.stderr).into_owned(),
        )
    };
    let (code, message) = run("BRIDGE_REQUEST_TIMEOUT_SECONDS", "five minutes");
    assert_eq!(code, Some(2));
    assert!(
        message.contains("BRIDGE_REQUEST_TIMEOUT_SECONDS"),
        "{message}"
    );
    let (code, message) = run("SPARQL_ACCOUNTS", "alice:secret");
    assert_eq!(code, Some(2));
    // the reason is given, not the password
    assert!(
        message.contains("SPARQL_ACCOUNTS") && !message.contains("secret"),
        "{message}"
    );
}

#[test]
fn the_bridge_stops_cleanly_when_asked_to() {
    let mut bridge = start(&[
        ("BRIDGE_SHUTDOWN_GRACE_SECONDS", "5"),
        ("BRIDGE_LOG_FORMAT", "json"),
    ]);
    assert_eq!(ask(&bridge).status(), 200);
    Command::new("kill")
        .args(["-TERM", &bridge.child.id().to_string()])
        .status()
        .unwrap();
    let mut waited = 0;
    let status = loop {
        if let Some(status) = bridge.child.try_wait().unwrap() {
            break status;
        }
        assert!(waited < 100, "the bridge did not stop");
        waited += 1;
        std::thread::sleep(Duration::from_millis(100));
    };
    assert_eq!(status.code(), Some(0));
    let mut log = String::new();
    bridge
        .child
        .stdout
        .take()
        .unwrap()
        .read_to_string(&mut log)
        .unwrap();
    // the log keeps the request, in JSON, then the shutdown
    let line = log
        .lines()
        .find(|l| l.contains("\"event\":\"request\""))
        .unwrap();
    let record: serde_json::Value = serde_json::from_str(line).unwrap();
    assert_eq!(
        (
            record["status"].as_u64(),
            record["kind"].as_str(),
            record["architecture"].as_str()
        ),
        (Some(200), Some("query"), Some("oxigraph"))
    );
    assert!(
        log.contains("shutdown requested")
            && log.contains("all requests in progress have finished")
    );
}

/// Runs `oxigraph-bridge token …` and returns what it prints.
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

/// `token_command` on `token`, passed through `BRIDGE_BISCUIT_TOKEN`: the command never takes it as an argument.
fn token_command_on(token: &str, arguments: &[&str], environment: &[(&str, &str)]) -> String {
    let mut environment: Vec<(&str, &str)> = environment.iter().map(|&(n, v)| (n, v)).collect();
    environment.push(("BRIDGE_BISCUIT_TOKEN", token));
    token_command(arguments, &environment)
}

fn ask_with(bridge: &Bridge, token: &str, text: &str) -> client::Response {
    outcome(
        client::post(&format!("{}/sparql", bridge.url))
            .set("Authorization", &format!("Bearer {}", token.trim()))
            .set("Content-Type", "application/sparql-query")
            .send_string(text),
    )
}

#[test]
fn a_biscuit_token_made_by_the_command_opens_the_bridge_within_its_rights() {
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
    let issuer = [("BRIDGE_BISCUIT_PRIVATE_KEY", private.as_str())];
    let holder = [("BRIDGE_BISCUIT_PUBLIC_KEY", public.as_str())];
    let reader = token_command(
        &["issue", "--user", "alice", "--right", "read", "--days", "1"],
        &issuer,
    );
    // the bridge has a password account, and also accepts tokens: one does not prevent the other
    let bridge = start(&[
        ("BRIDGE_BISCUIT_PUBLIC_KEY", &public),
        ("SPARQL_USER", "tester"),
        ("SPARQL_PASSWORD", "test-password-aaaaaaaaaaaaaaaaaaaaaa"),
    ]);
    assert_eq!(ask(&bridge).status(), 401);
    let by_password = outcome(
        client::post(&format!("{}/sparql", bridge.url))
            .set(
                "Authorization",
                "Basic dGVzdGVyOnRlc3QtcGFzc3dvcmQtYWFhYWFhYWFhYWFhYWFhYWFhYWFhYQ==",
            )
            .set("Content-Type", "application/sparql-query")
            .send_string("ASK {}"),
    );
    assert_eq!(by_password.status(), 200);
    assert_eq!(ask_with(&bridge, &reader, "ASK {}").status(), 200);
    // a token from another issuer, or something that is not a token: not valid
    let other = token_command(&["keys"], &[]);
    let other_private = other
        .lines()
        .find_map(|line| line.strip_prefix("BRIDGE_BISCUIT_PRIVATE_KEY="))
        .unwrap()
        .to_owned();
    let forged = token_command(
        &["issue", "--user", "alice", "--right", "write"],
        &[("BRIDGE_BISCUIT_PRIVATE_KEY", &other_private)],
    );
    assert_eq!(ask_with(&bridge, &forged, "ASK {}").status(), 401);
    assert_eq!(ask_with(&bridge, "anything at all", "ASK {}").status(), 401);
    // writing with a read token: forbidden
    let insert = outcome(
        client::post(&format!("{}/sparql", bridge.url))
            .set("Authorization", &format!("Bearer {}", reader.trim()))
            .set("Content-Type", "application/sparql-update")
            .send_string("INSERT DATA { <http://example.org/a> <http://example.org/p> 1 }"),
    );
    assert_eq!(insert.status(), 403);
    // the holder attenuates its token to SELECT: an ASK no longer passes
    let selects = token_command_on(
        reader.trim(),
        &["attenuate", "--rule", r#"check if form("select")"#],
        &holder,
    );
    assert_eq!(ask_with(&bridge, &selects, "ASK {}").status(), 403);
    assert_eq!(
        ask_with(&bridge, &selects, "SELECT (1 AS ?x) {}").status(),
        200
    );
    // a token does not read the counters: they also count what an attenuated token does not show
    let metrics = outcome(
        client::get(&format!("{}/metrics", bridge.url))
            .set("Authorization", &format!("Bearer {}", reader.trim()))
            .call(),
    );
    assert_eq!(metrics.status(), 403);
}

#[test]
fn a_token_carries_its_own_rate_and_its_holder_is_named_in_the_log() {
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
    let slow = token_command(
        &[
            "issue",
            "--user",
            "bob",
            "--right",
            "read",
            "--limit",
            "requests_per_minute=1",
        ],
        &[("BRIDGE_BISCUIT_PRIVATE_KEY", &private)],
    );
    let free = token_command(
        &["issue", "--user", "carol", "--right", "read"],
        &[("BRIDGE_BISCUIT_PRIVATE_KEY", &private)],
    );
    let mut bridge = start(&[
        ("BRIDGE_BISCUIT_PUBLIC_KEY", &public),
        ("BRIDGE_SHUTDOWN_GRACE_SECONDS", "5"),
        ("BRIDGE_PUBLIC_READ", "1"),
    ]);
    assert_eq!(ask_with(&bridge, &slow, "ASK {}").status(), 200);
    let second = ask_with(&bridge, &slow, "ASK {}");
    assert_eq!(second.status(), 429);
    assert!(
        matches!(second.header("Retry-After"), Some("60" | "59")),
        "{:?}",
        second.header("Retry-After")
    );
    // the rate of a token throttles only its holder
    for _ in 0..5 {
        assert_eq!(ask_with(&bridge, &free, "ASK {}").status(), 200);
    }
    Command::new("kill")
        .args(["-TERM", &bridge.child.id().to_string()])
        .status()
        .unwrap();
    for _ in 0..100 {
        if bridge.child.try_wait().unwrap().is_some() {
            break;
        }
        std::thread::sleep(Duration::from_millis(100));
    }
    assert!(
        bridge.child.try_wait().unwrap().is_some(),
        "the bridge did not stop within the 10 s after TERM"
    );
    let mut log = String::new();
    bridge
        .child
        .stdout
        .take()
        .unwrap()
        .read_to_string(&mut log)
        .unwrap();
    assert!(log.contains("\"account\":\"token:bob\""), "{log}");
    assert!(log.contains("\"account\":\"token:carol\""));
    // the token itself is never written to the log
    assert!(!log.contains(slow.trim()) && !log.contains(free.trim()));
}

#[test]
fn a_bridge_without_the_public_key_takes_no_token() {
    let printed = token_command(&["keys"], &[]);
    let private = printed
        .lines()
        .find_map(|line| line.strip_prefix("BRIDGE_BISCUIT_PRIVATE_KEY="))
        .unwrap()
        .to_owned();
    let token = token_command(
        &["issue", "--user", "alice", "--right", "read"],
        &[("BRIDGE_BISCUIT_PRIVATE_KEY", &private)],
    );
    let bridge = start(&[]);
    let refused = ask_with(&bridge, &token, "ASK {}");
    assert_eq!(refused.status(), 401);
    assert!(
        refused
            .into_string()
            .unwrap()
            .contains("does not accept tokens")
    );
}

// ---------------------------------------------------------------- bridge robustness: requests, timeouts, throttles, accounts

/// A silent GreyCat: it accepts connections and never answers.
/// A GreyCat that answers only the check of the bridge's accounts, and stays silent for the rest.
fn mute_greycat() -> ((), String) {
    ((), common::mute_but_accounts())
}

fn alive(bridge: &Bridge) -> bool {
    client::get(&format!("{}/", bridge.url))
        .timeout(Duration::from_secs(3))
        .call()
        .is_ok()
}

fn query(bridge: &Bridge, text: &str) -> (u16, std::time::Duration) {
    let started = std::time::Instant::now();
    let response = outcome(
        client::post(&format!("{}/sparql", bridge.url))
            .set("Content-Type", "application/sparql-query")
            .send_string(text),
    );
    (response.status(), started.elapsed())
}

/// Waits for `done` to be true, at most `most`, and fails saying what did not happen.
fn until(what: &str, most: Duration, done: impl Fn() -> bool) {
    let started = std::time::Instant::now();
    while !done() {
        assert!(
            started.elapsed() < most,
            "never happened within {most:?}: {what}"
        );
        std::thread::sleep(Duration::from_millis(20));
    }
}

/// The bridge's counters (`/metrics`), read with these headers.
fn counters(bridge: &Bridge, headers: &[(&str, &str)]) -> String {
    let mut request = client::get(&format!("{}/metrics", bridge.url));
    for (name, value) in headers {
        request = request.set(name, value);
    }
    let response = outcome(request.call());
    assert_eq!(response.status(), 200, "counters refused");
    response.into_string().unwrap()
}

/// The sum of the lines of the counter `name` whose labels contain `labels` (empty: the line without labels).
fn counted(text: &str, name: &str, labels: &str) -> u64 {
    text.lines()
        .filter_map(|line| line.strip_prefix(name)?.rsplit_once(' '))
        .filter(|(label, _)| {
            if labels.is_empty() {
                label.is_empty()
            } else {
                label.starts_with('{') && label.contains(labels)
            }
        })
        .filter_map(|(_, value)| value.trim().parse::<u64>().ok())
        .sum()
}

/// 1,000 nested groups do not overflow the parser's stack, and the process holds. The parse happens in the compute
/// process, whose stack holds the largest admitted text: a deep nesting is parsed, then refused for the height of its
/// tree (`BRIDGE_QUERY_TREE_HEIGHT_MAX`), or computed if its tree stays low (empty groups, parentheses around a value).
#[test]
fn a_deeply_nested_query_is_refused_and_the_bridge_stays_up() {
    let bridge = start(&[]);
    let nested = format!("SELECT * {}{}", "{ ".repeat(2000), "} ".repeat(2000));
    assert_eq!(query(&bridge, &nested).0, 200);
    let brackets = format!(
        "SELECT ({}1{} AS ?x) {{}}",
        "(".repeat(3000),
        ")".repeat(3000)
    );
    assert_eq!(query(&bridge, &brackets).0, 200);
    // the same, hidden in a parameter of the address: "%7B" is a brace
    let hidden = format!(
        "{}/sparql?query=SELECT%20*%20{}{}",
        bridge.url,
        "%7B".repeat(2000),
        "%7D".repeat(2000)
    );
    assert_eq!(outcome(client::get(&hidden).call()).status(), 200);
    assert!(alive(&bridge));
    // up to the ceiling, the parser holds: the default limit does not overflow the stack
    let fine = format!("SELECT * {}{}", "{ ".repeat(200), "} ".repeat(200));
    assert_eq!(query(&bridge, &fine).0, 200);
    let sum = format!(
        "SELECT ({}1{} AS ?x) {{}}",
        "(".repeat(199),
        ")".repeat(199)
    );
    assert_eq!(query(&bridge, &sum).0, 200);
    assert!(alive(&bridge));
}

/// With tokens on, the token is checked before the query is parsed.
#[test]
fn a_request_with_a_forged_token_is_refused_before_its_query_is_read() {
    let printed = token_command(&["keys"], &[]);
    let public = printed
        .lines()
        .find_map(|line| line.strip_prefix("BRIDGE_BISCUIT_PUBLIC_KEY="))
        .unwrap()
        .to_owned();
    let bridge = start(&[
        ("BRIDGE_BISCUIT_PUBLIC_KEY", &public),
        ("SPARQL_USER", "tester"),
        ("SPARQL_PASSWORD", "test-password-aaaaaaaaaaaaaaaaaaaaaa"),
    ]);
    let nested = format!("SELECT * {}{}", "{ ".repeat(2000), "} ".repeat(2000));
    assert_eq!(ask_with(&bridge, "anythingatall", &nested).status(), 401);
    assert!(alive(&bridge));
}

/// A response that is too large is abandoned while it is written, never written whole in memory.
#[test]
fn a_response_over_the_ceiling_is_dropped_while_it_is_written() {
    let bridge = start(&[("BRIDGE_RESPONSE_MAX_MIB", "1")]);
    let values: String = (1..=400)
        .map(|n| n.to_string())
        .collect::<Vec<_>>()
        .join(" ");
    let cross = format!(
        "SELECT * {{ VALUES ?a {{ {values} }} VALUES ?b {{ {values} }} VALUES ?c {{ {values} }} }}"
    );
    let (status, took) = query(&bridge, &cross);
    assert_eq!(status, 500);
    assert!(took < Duration::from_secs(5), "{took:?}");
}

/// A query of pure computation never calls the source: it is stopped between two results. Known limit, noted in
/// docs/measurements.md: an aggregate of pure computation (`COUNT` over a product of `VALUES`) returns only one
/// result, and the Oxigraph engine does not stop before it.
#[test]
fn a_query_of_pure_computation_stops_at_the_time_limit() {
    let bridge = start(&[
        ("BRIDGE_REQUEST_TIMEOUT_SECONDS", "1"),
        ("BRIDGE_RESPONSE_MAX_MIB", "4096"),
        ("BRIDGE_REQUEST_MEMORY_MAX_MIB", "0"),
    ]);
    let values: String = (1..=400)
        .map(|n| n.to_string())
        .collect::<Vec<_>>()
        .join(" ");
    let cross = format!(
        "SELECT * {{ VALUES ?a {{ {values} }} VALUES ?b {{ {values} }} VALUES ?c {{ {values} }} }}"
    );
    let (status, took) = query(&bridge, &cross);
    assert_eq!(status, 504);
    assert!(took < Duration::from_secs(5), "{took:?}");
    assert!(alive(&bridge));
}

/// A call to GreyCat does not last longer than the maximum duration of the request.
#[test]
fn a_silent_greycat_does_not_hold_a_query_past_its_time_limit() {
    let (_listener, greycat) = mute_greycat();
    for path in ["/sparql", "/greycat/sparql"] {
        let bridge = start(&[
            ("GREYCAT_URL", &greycat),
            ("BRIDGE_REQUEST_TIMEOUT_SECONDS", "1"),
            ("BRIDGE_GREYCAT_CALL_TIMEOUT_SECONDS", "30"),
        ]);
        let started = std::time::Instant::now();
        let response = outcome(
            client::post(&format!("{}{path}", bridge.url))
                .set("Content-Type", "application/sparql-query")
                .send_string("SELECT * { ?s ?p ?o } LIMIT 1"),
        );
        assert_eq!(response.status(), 504, "{path}");
        assert!(
            started.elapsed() < Duration::from_secs(5),
            "{path}: {:?}",
            started.elapsed()
        );
    }
}

/// Connections that announce a body and do not send it do not take all the threads: the platform's health check
/// answers.
#[test]
fn slow_clients_do_not_stop_the_health_check() {
    let bridge = start(&[
        ("BRIDGE_CONCURRENT_REQUESTS", "2"),
        ("BRIDGE_METRICS_OPEN", "1"),
    ]);
    let address = bridge.url.trim_start_matches("http://").to_owned();
    let mut slow = Vec::new();
    for _ in 0..4 {
        let mut stream = std::net::TcpStream::connect(&address).unwrap();
        std::io::Write::write_all(&mut stream, b"POST /sparql HTTP/1.1\r\nHost: bridge\r\nContent-Type: application/sparql-query\r\nContent-Length: 5000\r\n\r\n").unwrap();
        slow.push(stream);
    }
    // The four requests are received and wait for their body. Reading the counters counts as a request too, without
    // taking a worker thread: it does not disturb what is observed.
    until(
        "the four slow requests received by the bridge",
        Duration::from_secs(20),
        || counted(&counters(&bridge, &[]), "bridge_requests_open", "") >= 5,
    );
    let started = std::time::Instant::now();
    assert!(alive(&bridge));
    assert!(started.elapsed() < Duration::from_secs(1));
}

/// A body announced larger than the ceiling is refused without being read.
#[test]
fn a_body_announced_over_the_ceiling_is_refused_without_being_read() {
    let bridge = start(&[("BRIDGE_UPLOAD_MAX_MIB", "1")]);
    let mut stream =
        std::net::TcpStream::connect(bridge.url.trim_start_matches("http://")).unwrap();
    stream
        .set_read_timeout(Some(Duration::from_secs(3)))
        .unwrap();
    // 10 MiB announced, nothing sent: the response must come at once
    std::io::Write::write_all(&mut stream, b"POST /sparql HTTP/1.1\r\nHost: bridge\r\nContent-Type: application/sparql-query\r\nContent-Length: 10485760\r\n\r\n").unwrap();
    let mut head = [0u8; 12];
    stream.read_exact(&mut head).unwrap();
    assert_eq!(&head, b"HTTP/1.1 413");
}

/// Without an admitted proxy, the client's address is not read from X-Forwarded-For, which the client writes itself.
#[test]
fn a_client_cannot_escape_the_throttle_by_forging_its_address() {
    let bridge = start(&[("BRIDGE_CLIENT_REQUESTS_PER_MINUTE", "2")]);
    let forged = |address: &str| {
        outcome(
            client::post(&format!("{}/sparql", bridge.url))
                .set("X-Forwarded-For", address)
                .set("Content-Type", "application/sparql-query")
                .send_string("ASK {}"),
        )
        .status()
    };
    assert_eq!(
        (
            forged("198.51.100.1"),
            forged("198.51.100.2"),
            forged("198.51.100.3")
        ),
        (200, 200, 429)
    );
}

/// Behind a trusted proxy, the address that counts is the one it added, the last one.
#[test]
fn behind_a_trusted_proxy_the_address_it_added_is_the_client() {
    let bridge = start(&[
        ("BRIDGE_CLIENT_REQUESTS_PER_MINUTE", "1"),
        ("BRIDGE_TRUSTED_PROXIES", "1"),
        ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
        ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
    ]);
    let through = |list: &str| {
        outcome(
            client::post(&format!("{}/sparql", bridge.url))
                .set("X-Forwarded-For", list)
                .set("Content-Type", "application/sparql-query")
                .send_string("ASK {}"),
        )
        .status()
    };
    // the client writes what it wants at the head of the list: the last address, added by the proxy, is what counts
    assert_eq!(through("10.0.0.1, 203.0.113.7"), 200);
    assert_eq!(through("10.0.0.2, 203.0.113.7"), 429);
    assert_eq!(through("10.0.0.1, 203.0.113.8"), 200);
}

/// The throttle key is never the name read from the header before the password is checked: refusals take nothing
/// from the rate of the real account.
#[test]
fn failed_passwords_do_not_use_up_the_rate_of_the_real_account() {
    let bridge = start(&[
        ("BRIDGE_CLIENT_REQUESTS_PER_MINUTE", "2"),
        ("BRIDGE_TRUSTED_PROXIES", "1"),
        ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
        ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
        ("SPARQL_USER", "alice"),
        ("SPARQL_PASSWORD", "test-password-aaaaaaaaaaaaaaaaaaaaaa"),
    ]);
    let with = |address: &str, authorization: &str| {
        outcome(
            client::post(&format!("{}/sparql", bridge.url))
                .set("X-Forwarded-For", address)
                .set("Authorization", authorization)
                .set("Content-Type", "application/sparql-query")
                .send_string("ASK {}"),
        )
        .status()
    };
    // "alice:wrong" and "alice" with her test password, in base64
    let (wrong, right, guesser, holder) = (
        "Basic YWxpY2U6d3Jvbmc=",
        "Basic YWxpY2U6dGVzdC1wYXNzd29yZC1hYWFhYWFhYWFhYWFhYWFhYWFhYWFh",
        "203.0.113.7",
        "203.0.113.8",
    );
    // two refusals, then the guessing address is throttled
    assert_eq!(
        (
            with(guesser, wrong),
            with(guesser, wrong),
            with(guesser, wrong)
        ),
        (401, 401, 429)
    );
    // throttled, it learns nothing more: even the right password receives 429, without being checked
    assert_eq!(with(guesser, right), 429);
    // the real holder, from its own address, has lost nothing of its rate
    assert_eq!(
        (
            with(holder, right),
            with(holder, right),
            with(holder, right)
        ),
        (200, 200, 429)
    );
}

/// The refusal throttle also counts per /48. Counting per /64 only would let a client that holds a /48 (65,536 /64s)
/// try passwords by rotating over its /64s, without a single 429. Refusals are therefore also counted per /48, under
/// their own threshold (`BRIDGE_REFUSED_CREDENTIALS_PER_MINUTE_48`, 120 by default, higher than the 30 of one address).
#[test]
fn guesses_spread_over_the_64s_of_one_48_are_slowed_down() {
    let settings = [
        ("BRIDGE_TRUSTED_PROXIES", "1"),
        ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
        ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
        ("SPARQL_USER", "alice"),
        ("SPARQL_PASSWORD", "test-password-aaaaaaaaaaaaaaaaaaaaaa"),
    ];
    let (wrong, right) = (
        "Basic YWxpY2U6d3Jvbmc=",
        "Basic YWxpY2U6dGVzdC1wYXNzd29yZC1hYWFhYWFhYWFhYWFhYWFhYWFhYWFh",
    );
    let with = |bridge: &Bridge, address: &str, authorization: &str| {
        outcome(
            client::post(&format!("{}/sparql", bridge.url))
                .set("X-Forwarded-For", address)
                .set("Authorization", authorization)
                .set("Content-Type", "application/sparql-query")
                .send_string("ASK {}"),
        )
        .status()
    };
    let bridge = start(&settings);
    // 300 attempts, one per /64 of the same /48: each /64 sees only one, the /48 counts them all.
    // The bucket of the /48 holds 120 refusals and regains 120 per minute, 2 per second: the burst regains 2 for each
    // second it lasts. A fixed bound of 125 would assume a burst of less than 2.5 s; in a debug build, under load, it
    // lasts longer, and the test would fail without any fault in the bridge. The bound therefore follows the measured
    // duration.
    let begun = std::time::Instant::now();
    let statuses: Vec<u16> = (0..300)
        .map(|n| with(&bridge, &format!("2001:db8:aa:{n:x}::1"), wrong))
        .collect();
    let seconds = begun.elapsed().as_secs_f64();
    let refused = statuses.iter().filter(|status| **status == 401).count();
    let regained = (seconds * 2.0).ceil() as usize;
    assert!(
        refused >= 120
            && refused <= 120 + regained
            && statuses.iter().all(|status| [401, 429].contains(status)),
        "{refused} refusals in {seconds:.2} s (at most {}): {statuses:?}",
        120 + regained
    );
    // the cause, for certain: 3 s of waiting regain 6 refusals, beyond what a fixed bound of 125 would admit
    let paused = std::time::Instant::now();
    std::thread::sleep(Duration::from_secs(3));
    let later = (0..20)
        .filter(|n| with(&bridge, &format!("2001:db8:aa:1{n:03x}::1"), wrong) == 401)
        .count();
    let waited = paused.elapsed().as_secs_f64();
    assert!(
        later >= 6 && later <= 1 + (waited * 2.0).ceil() as usize,
        "{later} refusals regained in {waited:.2} s"
    );
    // another /48, and an IPv4 address, are not affected
    assert_eq!(with(&bridge, "2001:db8:ab:1::1", right), 200);
    assert_eq!(with(&bridge, "203.0.113.9", right), 200);
    // throttled, the /48 learns nothing more: the right password, from a new /64 of the same /48, receives 429. This
    // bridge has a threshold of 2 per minute (one refusal regained every 30 s), so that no refusal comes back during the
    // check.
    let slow = start(&[
        settings[0],
        settings[1],
        settings[2],
        settings[3],
        settings[4],
        ("BRIDGE_REFUSED_CREDENTIALS_PER_MINUTE_48", "2"),
    ]);
    let first: Vec<u16> = (0..3)
        .map(|n| with(&slow, &format!("2001:db8:aa:{n:x}::1"), wrong))
        .collect();
    assert_eq!(first, [401, 401, 429]);
    assert_eq!(with(&slow, "2001:db8:aa:ffff::7", right), 429);
    assert_eq!(with(&slow, "2001:db8:ab:1::1", right), 200);
    assert_eq!(with(&slow, "203.0.113.9", right), 200);
    // switched off (0), only the per-/64 count applies: 130 attempts over 130 /64s all reach the password refusal
    let off = start(&[
        settings[0],
        settings[1],
        settings[2],
        settings[3],
        settings[4],
        ("BRIDGE_REFUSED_CREDENTIALS_PER_MINUTE_48", "0"),
    ]);
    assert!((0..130).all(|n| with(&off, &format!("2001:db8:aa:{n:x}::1"), wrong) == 401));
}

/// The per-/48 count does not close off a known neighbour. Without this, a single household (a /56, 256 /64s) would
/// close off the 255 other households of its /48: an honest neighbour would receive 429 with its right password. The
/// scenario: the neighbour has already logged in; the attacker exhausts the /48 by rotating the /64s of its /56. The
/// known neighbour receives 200; a new /64 of the /48 receives 429; the neighbour stays throttled by its own count if
/// it gets the password wrong.
#[test]
fn a_known_neighbour_is_not_closed_by_the_count_of_its_48() {
    let settings = [
        ("BRIDGE_TRUSTED_PROXIES", "1"),
        ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
        ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
        ("SPARQL_USER", "alice"),
        ("SPARQL_PASSWORD", "test-password-aaaaaaaaaaaaaaaaaaaaaa"),
    ];
    let (wrong, right) = (
        "Basic YWxpY2U6d3Jvbmc=",
        "Basic YWxpY2U6dGVzdC1wYXNzd29yZC1hYWFhYWFhYWFhYWFhYWFhYWFhYWFh",
    );
    let with = |bridge: &Bridge, address: &str, authorization: &str| {
        outcome(
            client::post(&format!("{}/sparql", bridge.url))
                .set("X-Forwarded-For", address)
                .set("Authorization", authorization)
                .set("Content-Type", "application/sparql-query")
                .send_string("ASK {}"),
        )
        .status()
    };
    // The /48 admits 2 refusals per minute here, and regains one every 30 s. With the default 120, it regains 2 per
    // second: a fixed bound on refusals, and the 429 expected from the new /64 just after the burst, would depend on
    // the duration of the burst (in a debug build under load, for example).
    let bridge = start(&[
        settings[0],
        settings[1],
        settings[2],
        settings[3],
        settings[4],
        ("BRIDGE_REFUSED_CREDENTIALS_PER_MINUTE_48", "2"),
    ]);
    let neighbour = "2001:db8:aa:1::5";
    assert_eq!(with(&bridge, neighbour, right), 200);
    // the attacker, in its /56 (2001:db8:aa:100::/56), rotates its /64s: 2 attempts checked, then many more
    let begun = std::time::Instant::now();
    let statuses: Vec<u16> = (0..300)
        .map(|n| with(&bridge, &format!("2001:db8:aa:1{:02x}::1", n % 256), wrong))
        .collect();
    let regained = (begun.elapsed().as_secs_f64() / 30.0).ceil() as usize;
    assert!(
        statuses.iter().filter(|status| **status == 401).count() <= 2 + regained
            && statuses[299] == 429,
        "{statuses:?}"
    );
    // the known neighbour, right password: served
    for _ in 0..5 {
        assert_eq!(with(&bridge, neighbour, right), 200);
    }
    // a new /64 of the same /48, which has proved nothing: 429, without a check
    assert_eq!(with(&bridge, "2001:db8:aa:ffff::7", right), 429);
    // the neighbour who gets it wrong stays throttled by its own count (30 per minute): 429 at the 31st refusal
    let own: Vec<u16> = (0..31).map(|_| with(&bridge, neighbour, wrong)).collect();
    assert_eq!(
        own.iter().filter(|status| **status == 401).count(),
        30,
        "{own:?}"
    );
    assert_eq!(own[30], 429);
    assert_eq!(with(&bridge, neighbour, right), 429);
    // an IPv4 address has no per-/48 count: nothing changes for it
    assert_eq!(with(&bridge, "203.0.113.9", right), 200);
}

/// The exemption of a known /64 holds only for the account that succeeded from this /64: an attempt on another account
/// counts against the /48, and the known neighbour stays served. Otherwise, a client that holds any valid account would
/// log in to it once from each /64 of its /48, then try the password of another account without any throttle.
#[test]
fn a_known_64_is_dispensed_for_its_own_account_only() {
    let settings = [
        ("BRIDGE_TRUSTED_PROXIES", "1"),
        ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
        ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
        ("SPARQL_USER", "tester"),
        ("SPARQL_PASSWORD", "test-password-aaaaaaaaaaaaaaaaaaaaaa"),
        (
            "SPARQL_ACCOUNTS",
            "target:read:secret-of-the-target-0123456789-abcdef",
        ),
        ("BRIDGE_REFUSED_CREDENTIALS_PER_MINUTE_48", "2"),
    ];
    // "tester" with its test password, and "target:wrong", in base64
    let (known, guess) = (
        "Basic dGVzdGVyOnRlc3QtcGFzc3dvcmQtYWFhYWFhYWFhYWFhYWFhYWFhYWFhYQ==",
        "Basic dGFyZ2V0Ondyb25n",
    );
    let with = |bridge: &Bridge, address: &str, authorization: &str| {
        outcome(
            client::post(&format!("{}/sparql", bridge.url))
                .set("X-Forwarded-For", address)
                .set("Authorization", authorization)
                .set("Content-Type", "application/sparql-query")
                .send_string("ASK {}"),
        )
        .status()
    };
    let bridge = start(&settings);
    // each /64 makes itself known with the account "tester", then tries the password of "target"
    let addresses: Vec<String> = (0..20).map(|n| format!("2001:db8:aa:{n:x}::1")).collect();
    for address in &addresses {
        assert_eq!(with(&bridge, address, known), 200, "{address}");
    }
    let begun = std::time::Instant::now();
    let statuses: Vec<u16> = addresses
        .iter()
        .flat_map(|address| {
            (0..30)
                .map(|_| with(&bridge, address, guess))
                .collect::<Vec<_>>()
        })
        .collect();
    let regained = (begun.elapsed().as_secs_f64() / 30.0).ceil() as usize;
    let checked = statuses.iter().filter(|status| **status == 401).count();
    // two refusals for the whole /48 (and what the duration of the burst regains), then 429 without a check
    assert!(
        checked <= 2 + regained && statuses.iter().all(|status| [401, 429].contains(status)),
        "{checked} passwords checked: {statuses:?}"
    );
    // each /64 stays known for the account "tester": served
    for address in &addresses {
        assert_eq!(with(&bridge, address, known), 200, "{address}");
    }
}

/// A password of a bridge account shorter than 32 characters, or with fewer than 8 different characters, stops the
/// start-up, with the name of the setting, never the value.
#[test]
fn a_short_password_of_an_account_of_the_bridge_stops_the_start() {
    let run = |settings: &[(&str, &str)]| {
        let mut command = Command::new(env!("CARGO_BIN_EXE_oxigraph-bridge"));
        command
            .env_clear()
            .env("GREYCAT_URL", "http://127.0.0.1:9")
            .env("PORT", "0");
        for (name, value) in settings {
            command.env(name, value);
        }
        let output = command.output().unwrap();
        (
            output.status.code(),
            String::from_utf8_lossy(&output.stderr).into_owned(),
        )
    };
    let long = "test-password-aaaaaaaaaaaaaaaaaaaaaa";
    let monotonous = "ab".repeat(20);
    for (settings, setting, value) in [
        (
            vec![("SPARQL_USER", "alice"), ("SPARQL_PASSWORD", "k7")],
            "SPARQL_PASSWORD",
            "k7",
        ),
        (
            vec![
                ("SPARQL_USER", "alice"),
                ("SPARQL_PASSWORD", long),
                ("SPARQL_WRITE_USER", "bob"),
                ("SPARQL_WRITE_PASSWORD", "short-but-not-enough"),
            ],
            "SPARQL_WRITE_PASSWORD",
            "short-but-not-enough",
        ),
        (
            vec![
                ("SPARQL_USER", "alice"),
                ("SPARQL_PASSWORD", monotonous.as_str()),
            ],
            "SPARQL_PASSWORD",
            monotonous.as_str(),
        ),
        (
            vec![("SPARQL_ACCOUNTS", "bob:read:password-of-bob")],
            "account 1 (bob)",
            "password-of-bob",
        ),
    ] {
        let (code, message) = run(&settings);
        assert_eq!(code, Some(2), "{message}");
        assert!(
            message.contains(setting) && message.contains("at least") && !message.contains(value),
            "{message}"
        );
    }
}

/// Guessing passwords on /metrics is throttled as elsewhere.
#[test]
fn guessing_passwords_on_the_metrics_is_slowed_down_too() {
    let bridge = start(&[
        ("BRIDGE_CLIENT_REQUESTS_PER_MINUTE", "2"),
        ("SPARQL_USER", "alice"),
        ("SPARQL_PASSWORD", "test-password-aaaaaaaaaaaaaaaaaaaaaa"),
    ]);
    let guess = || {
        outcome(
            client::get(&format!("{}/metrics", bridge.url))
                .set("Authorization", "Basic YWxpY2U6d3Jvbmc=")
                .call(),
        )
        .status()
    };
    assert_eq!((guess(), guess(), guess()), (401, 401, 429));
}

/// The counters can be read without an account from the machine itself when the setting allows it, and from there only:
/// this is how the platform's collection agent reads them.
#[test]
fn the_metrics_are_read_without_an_account_from_the_machine_itself_only() {
    let closed = start(&[
        ("SPARQL_USER", "alice"),
        ("SPARQL_PASSWORD", "test-password-aaaaaaaaaaaaaaaaaaaaaa"),
    ]);
    assert_eq!(
        outcome(client::get(&format!("{}/metrics", closed.url)).call()).status(),
        401
    );
    let local = start(&[
        ("SPARQL_USER", "alice"),
        ("SPARQL_PASSWORD", "test-password-aaaaaaaaaaaaaaaaaaaaaa"),
        ("BRIDGE_METRICS_LOCAL", "1"),
    ]);
    let metrics = format!("{}/metrics", local.url);
    assert_eq!(outcome(client::get(&metrics).call()).status(), 200);
    // passed through a proxy, the call comes from elsewhere: the account is required
    assert_eq!(
        outcome(
            client::get(&metrics)
                .set("X-Forwarded-For", "203.0.113.7")
                .call()
        )
        .status(),
        401
    );
    // and the rest of the bridge still requires an account
    assert_eq!(ask(&local).status(), 401);
    // Listening on `::`, a connection from 127.0.0.1 arrives as `::ffff:127.0.0.1`. It comes from the machine itself,
    // like a connection from ::1: it is not refused.
    let both = start(&[
        ("SPARQL_USER", "alice"),
        ("SPARQL_PASSWORD", "test-password-aaaaaaaaaaaaaaaaaaaaaa"),
        ("BRIDGE_METRICS_LOCAL", "1"),
        ("BRIDGE_LISTEN_ADDRESS", "::"),
    ]);
    let port = both.url.rsplit(':').next().unwrap();
    for host in ["127.0.0.1", "[::1]"] {
        assert_eq!(
            outcome(client::get(&format!("http://{host}:{port}/metrics")).call()).status(),
            200,
            "{host}"
        );
        assert_eq!(
            outcome(
                client::get(&format!("http://{host}:{port}/metrics"))
                    .set("X-Forwarded-For", "203.0.113.7")
                    .call()
            )
            .status(),
            401,
            "{host}"
        );
    }
}

/// /health gives neither GreyCat's internal address nor the name of the account.
#[test]
fn the_health_check_does_not_tell_where_greycat_is() {
    let bridge = start(&[
        ("GREYCAT_URL", "http://127.0.0.1:9"),
        ("GREYCAT_USER", "internal-account"),
    ]);
    let down = outcome(client::get(&format!("{}/health", bridge.url)).call());
    assert_eq!(down.status(), 503);
    let text = down.into_string().unwrap();
    assert!(
        !text.contains("127.0.0.1")
            && !text.contains("internal-account")
            && !text.contains("Identity"),
        "{text}"
    );
}

/// An account declared "read" never writes, even when no write account is set.
#[test]
fn an_account_declared_for_reading_never_writes() {
    // "alice" and her test password, in base64. The bridge has a GreyCat write account: it is therefore open for writing.
    let bridge = start(&[
        (
            "SPARQL_ACCOUNTS",
            "alice:read:pw-of-test-0123456789-abcdefghijklm",
        ),
        ("GREYCAT_WRITE_USER", "writer"),
        ("GREYCAT_WRITE_PASSWORD", "x"),
    ]);
    let insert = outcome(
        client::post(&format!("{}/sparql", bridge.url))
            .set(
                "Authorization",
                "Basic YWxpY2U6cHctb2YtdGVzdC0wMTIzNDU2Nzg5LWFiY2RlZmdoaWprbG0=",
            )
            .set("Content-Type", "application/sparql-update")
            .send_string("INSERT DATA { <http://example.org/a> <http://example.org/p> 1 }"),
    );
    assert_eq!(insert.status(), 403);
}

// ---------------------------------------------------------------- tokens, memory and GreyCat's responses

fn new_keys() -> (String, String) {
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

/// The counters also count what a token does not show. They can only be read with a bridge account.
#[test]
fn the_metrics_are_never_read_with_a_token() {
    let (private, public) = new_keys();
    let token = token_command(
        &[
            "issue",
            "--user",
            "eve",
            "--right",
            "read",
            "--hide-predicate",
            "http://example.org/salary",
        ],
        &[("BRIDGE_BISCUIT_PRIVATE_KEY", &private)],
    );
    let with = |bridge: &Bridge, authorization: &str| {
        outcome(
            client::get(&format!("{}/metrics", bridge.url))
                .set("Authorization", authorization)
                .call(),
        )
        .status()
    };
    let bridge = start(&[
        ("SPARQL_USER", "u"),
        ("SPARQL_PASSWORD", "test-password-aaaaaaaaaaaaaaaaaaaaaa"),
        ("BRIDGE_BISCUIT_PUBLIC_KEY", &public),
    ]);
    assert_eq!(with(&bridge, &format!("Bearer {}", token.trim())), 403);
    // "u" and its test password, in base64: a bridge account reads them
    assert_eq!(
        with(
            &bridge,
            "Basic dTp0ZXN0LXBhc3N3b3JkLWFhYWFhYWFhYWFhYWFhYWFhYWFhYWE="
        ),
        200
    );
    // on a token bridge without an account, "without an account" does not mean "open to all"
    let open = start(&[
        ("BRIDGE_BISCUIT_PUBLIC_KEY", &public),
        ("BRIDGE_PUBLIC_READ", "1"),
    ]);
    assert_eq!(
        outcome(client::get(&format!("{}/metrics", open.url)).call()).status(),
        401
    );
    assert_eq!(with(&open, &format!("Bearer {}", token.trim())), 403);
}

/// Several `X-Forwarded-For` lines form a single list, read whole.
#[test]
fn several_forwarded_headers_are_one_list() {
    let bridge = start(&[
        ("BRIDGE_TRUSTED_PROXIES", "1"),
        ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
        ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
        ("BRIDGE_CLIENT_REQUESTS_PER_MINUTE", "1"),
    ]);
    let send = |forged: u8| {
        let mut stream =
            std::net::TcpStream::connect(bridge.url.trim_start_matches("http://")).unwrap();
        let head = format!(
            "POST /sparql HTTP/1.1\r\nHost: x\r\nContent-Type: application/sparql-query\r\nContent-Length: 6\r\nConnection: close\r\nX-Forwarded-For: 9.9.9.{forged}\r\nX-Forwarded-For: 203.0.113.5\r\n\r\nASK {{}}"
        );
        std::io::Write::write_all(&mut stream, head.as_bytes()).unwrap();
        let mut answer = String::new();
        let _ = stream.read_to_string(&mut answer);
        answer.lines().next().unwrap_or("").to_owned()
    };
    // the line added by the proxy is the last one: it is the one that counts, whatever the client writes before it
    assert!(send(1).contains("200"));
    assert!(send(2).contains("429"));
}

/// A huge duration in a token does not overflow the computation of the deadline: no deadline, no panic.
#[test]
fn a_huge_duration_in_a_token_is_no_deadline_not_a_panic() {
    let (private, public) = new_keys();
    let bridge = start(&[
        ("BRIDGE_REQUEST_TIMEOUT_SECONDS", "0"),
        ("BRIDGE_BISCUIT_PUBLIC_KEY", &public),
        ("SPARQL_USER", "u"),
        ("SPARQL_PASSWORD", "test-password-aaaaaaaaaaaaaaaaaaaaaa"),
    ]);
    let token = token_command(
        &[
            "issue",
            "--user",
            "eve",
            "--right",
            "read",
            "--limit",
            "duration_seconds=9223372036854775807",
            "--limit",
            "response_mib=9223372036854775807",
        ],
        &[("BRIDGE_BISCUIT_PRIVATE_KEY", &private)],
    );
    assert_eq!(ask_with(&bridge, token.trim(), "ASK {}").status(), 200);
}

/// An error gives the client neither GreyCat's internal address nor the name of the bridge's account.
#[test]
fn an_error_tells_neither_where_greycat_is_nor_the_account_of_the_bridge() {
    let bridge = start(&[
        ("GREYCAT_URL", "http://127.0.0.1:9"),
        ("GREYCAT_USER", "internal-reader"),
    ]);
    for path in ["/sparql", "/greycat/sparql", "/store?default"] {
        let failed = if path.starts_with("/store") {
            outcome(
                client::get(&format!("{}{path}", bridge.url))
                    .set("Accept", "application/n-triples")
                    .call(),
            )
        } else {
            outcome(
                client::post(&format!("{}{path}", bridge.url))
                    .set("Content-Type", "application/sparql-query")
                    .send_string("SELECT * { ?s ?p ?o }"),
            )
        };
        let text = failed.into_string().unwrap();
        assert!(
            !text.contains("127.0.0.1")
                && !text.contains("internal-reader")
                && !text.contains("Identity"),
            "{path}: {text}"
        );
        // GreyCat absent: the bridge could not check its accounts, and reports it without the reason
        assert!(
            text.contains("the bridge is waiting to check the permissions of its GreyCat accounts")
                && !text.contains("GREYCAT_"),
            "{path}: {text}"
        );
    }
    // and /health does not count the graphs
    let health = start(&[]);
    assert!(
        !outcome(client::get(&format!("{}/health", health.url)).call())
            .into_string()
            .unwrap()
            .contains("graphs")
    );
}

/// Flat forms (unions, sums, paths, patterns) would overflow the stack, or would hold a thread for tens of seconds in
/// parsing or planning, outside the maximum duration. The query is therefore measured once parsed, and its text has a
/// maximum size.
#[test]
fn a_query_too_large_or_too_complex_is_refused_before_any_plan() {
    let bridge = start(&[("BRIDGE_REQUEST_TIMEOUT_SECONDS", "2")]);
    let star: String = (0..300)
        .map(|i| format!("?s <http://example.org/p{i}> ?o{i} . "))
        .collect();
    let refused: Vec<(&str, String, u16)> = vec![
        (
            "300 patterns on the same subject",
            format!("SELECT * {{ {star} }}"),
            400,
        ),
        (
            "400 identical patterns",
            format!("SELECT * {{ {} }}", "?s ?p ?o . ".repeat(400)),
            400,
        ),
        (
            "1,000 path steps",
            format!(
                "SELECT * {{ ?s {} ?o }}",
                vec!["<http://example.org/p>"; 1000].join("/")
            ),
            400,
        ),
        (
            "6,000 flat unions",
            format!("SELECT * {{ {} }}", vec!["{}"; 6000].join(" UNION ")),
            400,
        ),
        (
            "9,000 flat ors",
            format!("SELECT * {{ FILTER({}) }}", vec!["false"; 9000].join("||")),
            400,
        ),
        (
            "3,000 sums",
            format!("SELECT ({} AS ?x) {{}}", vec!["1"; 3000].join("+")),
            400,
        ),
        (
            "30,000 sums",
            format!("SELECT ({} AS ?x) {{}}", vec!["1"; 30000].join("+")),
            400,
        ),
        (
            "2,000 flat OPTIONAL",
            format!("SELECT * {{ {} }}", "OPTIONAL { ?s ?p ?o } ".repeat(2000)),
            400,
        ),
        (
            "2,000 nested brackets",
            format!(
                "SELECT * {{ ?s ?p {}1{} }}",
                "[ ?p ".repeat(2000),
                "]".repeat(2000)
            ),
            400,
        ),
        // (300 nested subqueries, behind an angle bracket or a comment, parse quickly, and are computed as a single
        // one: they are not in this list.)
        (
            "40,000 flat unions (360 KB)",
            format!("SELECT * {{ {} }}", vec!["{}"; 40000].join(" UNION ")),
            413,
        ),
        (
            "100,000 flat ors (700 KB)",
            format!(
                "SELECT * {{ FILTER({}) }}",
                vec!["false"; 100_000].join("||")
            ),
            413,
        ),
    ];
    for (name, text, expected) in &refused {
        let kind = if name.starts_with("update") {
            "application/sparql-update"
        } else {
            "application/sparql-query"
        };
        for path in ["/sparql", "/greycat/sparql"] {
            // with the GreyCat-native architecture, the GreyCat engine parses by itself: the bridge bounds only the
            // size of the text
            if path == "/greycat/sparql" && *expected != 413 {
                continue;
            }
            let started = std::time::Instant::now();
            let response = outcome(
                client::post(&format!("{}{path}", bridge.url))
                    .set("Content-Type", kind)
                    .send_string(text),
            );
            assert_eq!(response.status(), *expected, "{name} by {path}");
            assert!(
                started.elapsed() < Duration::from_secs(2),
                "{name} by {path}: {:?}",
                started.elapsed()
            );
        }
    }
    // the same query in a parameter of the address or of a form
    let form = outcome(
        client::post(&format!("{}/sparql", bridge.url))
            .send_form(&[("query", &format!("SELECT * {{ {star} }}"))]),
    );
    assert_eq!(form.status(), 400);
    assert!(
        form.into_string()
            .unwrap()
            .contains("BRIDGE_QUERY_COMPLEXITY_MAX")
    );
    // the deepest nesting that a text of the maximum size can write does not overflow the stack
    for deepest in [
        format!("SELECT * {}{}", "{".repeat(32_000), "}".repeat(32_000)),
        format!(
            "SELECT ({}1{} AS ?x) {{}}",
            "(".repeat(32_000),
            ")".repeat(32_000)
        ),
    ] {
        let status = query(&bridge, &deepest).0;
        assert!(status == 400 || status == 200, "{status}");
    }
    assert!(alive(&bridge));
    // a list of 300 conditions is not a complex query: it passes (here without GreyCat, hence 502 and not 400)
    let listed = format!(
        "SELECT * {{ ?s ?p ?o FILTER({}) }}",
        vec!["?o = 1"; 300].join(" || ")
    );
    assert_eq!(query(&bridge, &listed).0, 502);
    // what stays under the ceilings passes: 100 chained patterns, 2,000 rows of VALUES
    let chain: String = (0..100)
        .map(|i| format!("?v{i} <http://example.org/p> ?v{} . ", i + 1))
        .collect();
    assert_ne!(query(&bridge, &format!("SELECT * {{ {chain} }}")).0, 400);
    let rows: String = (0..2000).map(|i| format!("({i} {i}) ")).collect();
    assert_eq!(
        query(
            &bridge,
            &format!("SELECT * {{ VALUES (?a ?b) {{ {rows} }} }}")
        )
        .0,
        200
    );
}

/// What a fake GreyCat sent: the bytes written, the large responses started and those it finished writing, or whose
/// connection the bridge closed.
#[derive(Default)]
struct Sent {
    bytes: std::sync::atomic::AtomicUsize,
    begun: std::sync::atomic::AtomicUsize,
    ended: std::sync::atomic::AtomicUsize,
}

/// A fake GreyCat: it accepts the bridge's login. To every other call, it returns `page` if given, otherwise a
/// response of `size` bytes. Returns its address and what it sent.
fn fake_greycat(size: usize, page: Option<Vec<u8>>) -> (String, std::sync::Arc<Sent>) {
    use std::io::{BufReader, Write};
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let url = format!("http://{}", listener.local_addr().unwrap());
    let written = std::sync::Arc::new(Sent::default());
    let count = std::sync::Arc::clone(&written);
    std::thread::spawn(move || {
        for stream in listener.incoming() {
            let Ok(mut stream) = stream else { continue };
            let (count, page) = (std::sync::Arc::clone(&count), page.clone());
            std::thread::spawn(move || {
                let mut reader = BufReader::new(stream.try_clone().unwrap());
                loop {
                    let Some((first, authorization, body)) = common::read_request(&mut reader)
                    else {
                        return;
                    };
                    // the accounts' login and their permissions
                    if let Some(answer) =
                        common::accounts_answer(&first, authorization.as_deref(), &body)
                    {
                        let _ = stream.write_all(format!("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{answer}", answer.len()).as_bytes());
                        continue;
                    }
                    if let Some(page) = &page {
                        let head = format!(
                            "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n",
                            page.len()
                        );
                        if stream
                            .write_all(head.as_bytes())
                            .and_then(|()| stream.write_all(page))
                            .is_err()
                        {
                            return;
                        }
                        count
                            .bytes
                            .fetch_add(page.len(), std::sync::atomic::Ordering::Relaxed);
                        continue;
                    }
                    count
                        .begun
                        .fetch_add(1, std::sync::atomic::Ordering::SeqCst);
                    let _ = stream.write_all(format!("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n\"", size + 2).as_bytes());
                    let block = vec![b'a'; 64 << 10];
                    let mut sent = 0;
                    while sent < size {
                        if stream.write_all(&block).is_err() {
                            break;
                        }
                        sent += block.len();
                        count
                            .bytes
                            .fetch_add(block.len(), std::sync::atomic::Ordering::Relaxed);
                    }
                    if sent >= size {
                        let _ = stream.write_all(b"\"");
                    }
                    count
                        .ended
                        .fetch_add(1, std::sync::atomic::Ordering::SeqCst);
                    return;
                }
            });
        }
    });
    (url, written)
}

/// Reading a GreyCat response stops at the ceiling, for every call to GreyCat: it is never read whole before being
/// compared with the ceiling.
#[test]
fn a_response_of_greycat_over_the_ceiling_is_not_read_to_its_end() {
    let (greycat, written) = fake_greycat(200 << 20, None);
    let bridge = start(&[("GREYCAT_URL", &greycat), ("BRIDGE_RESPONSE_MAX_MIB", "1")]);
    for path in ["/greycat/sparql", "/sparql"] {
        let response = outcome(
            client::post(&format!("{}{path}", bridge.url))
                .set("Content-Type", "application/sparql-query")
                .send_string("SELECT * { ?s ?p ?o } LIMIT 1"),
        );
        assert_eq!(response.status(), 500, "{path}");
        assert!(
            response
                .into_string()
                .unwrap()
                .contains("BRIDGE_RESPONSE_MAX_MIB"),
            "{path}"
        );
    }
    // each large response started is finished: the bridge closed its connection, and the byte count no longer moves
    let ended = || {
        let begun = written.begun.load(std::sync::atomic::Ordering::SeqCst);
        begun >= 2 && written.ended.load(std::sync::atomic::Ordering::SeqCst) == begun
    };
    until(
        "the end of both responses of the fake GreyCat, connection closed by the bridge",
        Duration::from_secs(20),
        ended,
    );
    // the fake GreyCat could write only a little more than the ceiling (3 MiB read at most per call), not its 200 MiB
    let sent = written.bytes.load(std::sync::atomic::Ordering::Relaxed);
    assert!(sent < 32 << 20, "{sent} bytes written by GreyCat");
    let printed = Command::new("ps")
        .args(["-o", "rss=", "-p", &bridge.child.id().to_string()])
        .output()
        .unwrap();
    let resident_kib: u64 = String::from_utf8_lossy(&printed.stdout)
        .trim()
        .parse()
        .unwrap();
    assert!(resident_kib < 200 << 10, "{resident_kib} KiB");
}

/// A GreyCat failure comes out as 502, not as 500 like an error of the bridge.
#[test]
fn a_greycat_that_is_down_is_a_502_not_an_error_of_the_bridge() {
    let bridge = start(&[("BRIDGE_METRICS_OPEN", "1")]);
    for path in ["/sparql", "/greycat/sparql"] {
        let response = outcome(
            client::post(&format!("{}{path}", bridge.url))
                .set("Content-Type", "application/sparql-query")
                .send_string("SELECT * { ?s ?p ?o } LIMIT 1"),
        );
        assert_eq!(response.status(), 502, "{path}");
    }
    let counters = client::get(&format!("{}/metrics", bridge.url))
        .call()
        .unwrap()
        .into_string()
        .unwrap();
    assert!(
        counters.contains("bridge_requests_total{architecture=\"oxigraph\",status=\"502\"} 1"),
        "{counters}"
    );
}

/// The memory of a sorted query has a bound: without it, a sort would keep every triple read, up to the default
/// triple ceiling. The memory taken by a query is counted on its thread, and the query is stopped at the read
/// that follows the overrun.
/// Known limit: a pure computation, which reads nothing in GreyCat, is not stopped (see docs/measurements.md,
/// "Safeguards").
#[test]
fn a_query_that_takes_too_much_memory_is_stopped() {
    // a GreyCat that endlessly returns pages of 2,000 triples: a sort must keep everything
    let rows: Vec<serde_json::Value> = (0..2000).map(|i| serde_json::json!({"g": "default", "s": format!("<http://example.org/s{i}>"), "p": "<http://example.org/p>", "o": format!("\"value {i} {}\"", "x".repeat(100))})).collect();
    let page = serde_json::to_vec(&serde_json::json!({"rows": rows, "next": "more"})).unwrap();
    let (greycat, _) = fake_greycat(0, Some(page));
    let bridge = start(&[
        ("GREYCAT_URL", &greycat),
        ("BRIDGE_REQUEST_MEMORY_MAX_MIB", "32"),
        ("BRIDGE_REQUEST_TIMEOUT_SECONDS", "60"),
    ]);
    let started = std::time::Instant::now();
    let response = outcome(
        client::post(&format!("{}/sparql", bridge.url))
            .set("Content-Type", "application/sparql-query")
            .send_string("SELECT * { ?s ?p ?o } ORDER BY ?o"),
    );
    assert_eq!(response.status(), 500);
    assert!(
        response
            .into_string()
            .unwrap()
            .contains("BRIDGE_REQUEST_MEMORY_MAX_MIB")
    );
    assert!(
        started.elapsed() < Duration::from_secs(30),
        "{:?}",
        started.elapsed()
    );
    // the memory of the process stayed close to the ceiling
    let printed = Command::new("ps")
        .args(["-o", "rss=", "-p", &bridge.child.id().to_string()])
        .output()
        .unwrap();
    let resident_kib: u64 = String::from_utf8_lossy(&printed.stdout)
        .trim()
        .parse()
        .unwrap();
    assert!(resident_kib < 200 << 10, "{resident_kib} KiB");
    // the same read without a sort keeps nothing: it stops at another ceiling, not at the memory one
    let bridge = start(&[
        ("GREYCAT_URL", &greycat),
        ("BRIDGE_REQUEST_MEMORY_MAX_MIB", "32"),
        ("BRIDGE_TRIPLES_READ_MAX", "100000"),
        ("BRIDGE_RESPONSE_MAX_MIB", "4096"),
    ]);
    let streamed = outcome(
        client::post(&format!("{}/sparql", bridge.url))
            .set("Content-Type", "application/sparql-query")
            .send_string("ASK { ?s ?p ?o FILTER(?o = 1) }"),
    );
    assert!(
        !streamed
            .into_string()
            .unwrap()
            .contains("BRIDGE_REQUEST_MEMORY_MAX_MIB")
    );
}

/// The holder of a token adds to it a rule that concatenates a long string hundreds of times. The rules of a token run
/// only in a separate process, under a ceiling: read in the bridge's process, without a ceiling, they would take
/// hundreds of MiB per request.
#[test]
fn a_token_made_heavy_by_its_holder_costs_the_bridge_nothing() {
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
    let token = token_command(
        &["issue", "--user", "bob", "--right", "read", "--days", "1"],
        &[("BRIDGE_BISCUIT_PRIVATE_KEY", private.as_str())],
    );
    let (long, sum) = ("A".repeat(10_000), "$a + ".repeat(400));
    let heavy = token_command_on(
        token.trim(),
        &[
            "attenuate",
            "--rule",
            &format!("s(\"{long}\")"),
            "--rule",
            &format!("r($a) <- s($a), {sum}$a == \"x\""),
        ],
        &[("BRIDGE_BISCUIT_PUBLIC_KEY", public.as_str())],
    );
    let resident_mib = |bridge: &Bridge| {
        let printed = Command::new("ps")
            .args(["-o", "rss=", "-p", &bridge.child.id().to_string()])
            .output()
            .unwrap();
        String::from_utf8_lossy(&printed.stdout)
            .trim()
            .parse::<u64>()
            .unwrap()
            >> 10
    };
    // by default, a token of this size is refused before any computation
    let bridge = start(&[
        ("BRIDGE_BISCUIT_PUBLIC_KEY", &public),
        ("SPARQL_USER", "tester"),
        ("SPARQL_PASSWORD", "test-password-aaaaaaaaaaaaaaaaaaaaaa"),
    ]);
    assert!(heavy.trim().len() > 8 << 10);
    let refused = ask_with(&bridge, &heavy, "ASK {}");
    assert_eq!(refused.status(), 401);
    assert!(
        refused
            .into_string()
            .unwrap()
            .contains("BRIDGE_TOKEN_MAX_KIB")
    );
    // even admitted in size, its computation happens outside the bridge, under a ceiling: four requests at a time cost
    // it nothing
    let bridge = start(&[
        ("BRIDGE_BISCUIT_PUBLIC_KEY", &public),
        ("SPARQL_USER", "tester"),
        ("SPARQL_PASSWORD", "test-password-aaaaaaaaaaaaaaaaaaaaaa"),
        ("BRIDGE_TOKEN_MAX_KIB", "64"),
    ]);
    let started = std::time::Instant::now();
    let asking: Vec<_> = (0..4)
        .map(|_| {
            let (url, heavy) = (format!("{}/sparql", bridge.url), heavy.trim().to_owned());
            std::thread::spawn(move || {
                outcome(
                    client::post(&url)
                        .set("Authorization", &format!("Bearer {heavy}"))
                        .set("Content-Type", "application/sparql-query")
                        .send_string("ASK {}"),
                )
                .status()
            })
        })
        .collect();
    let mut most = 0;
    while asking.iter().any(|one| !one.is_finished()) {
        most = most.max(resident_mib(&bridge));
        std::thread::sleep(Duration::from_millis(10));
    }
    // Two are computed at a time, the other two wait for their turn: all are refused, the last ones without
    // computation once the origin token is suspended.
    let statuses: Vec<u16> = asking.into_iter().map(|one| one.join().unwrap()).collect();
    assert!(statuses.iter().all(|status| *status == 401), "{statuses:?}");
    assert!(
        started.elapsed() < Duration::from_secs(10),
        "{:?}",
        started.elapsed()
    );
    assert!(most < 100, "the bridge took {most} MiB");
    // The bridge lives. The origin token is suspended for a few minutes, since its attenuated tokens exceeded the
    // limits: it is refused without computation.
    assert!(alive(&bridge));
    let suspended = ask_with(&bridge, &token, "ASK {}");
    assert_eq!(suspended.status(), 401);
    assert!(suspended.into_string().unwrap().contains("suspended"));
}

/// Tokens never take more than half of the admission threads: tokens made heavy just under the limit do not make a
/// password account wait.
#[test]
fn heavy_tokens_never_make_a_password_account_wait() {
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
    let token = token_command(
        &["issue", "--user", "bob", "--right", "read", "--days", "1"],
        &[("BRIDGE_BISCUIT_PRIVATE_KEY", private.as_str())],
    );
    let (long, sum) = ("A".repeat(2_000), "$a + ".repeat(150));
    let heavy = token_command_on(
        token.trim(),
        &[
            "attenuate",
            "--rule",
            &format!("s(\"{long}\")"),
            "--rule",
            &format!("r($a) <- s($a), {sum}$a == \"x\""),
        ],
        &[("BRIDGE_BISCUIT_PUBLIC_KEY", public.as_str())],
    );
    // behind a proxy, heavy tokens arrive from ten addresses at a time
    let bridge = start(&[
        ("BRIDGE_BISCUIT_PUBLIC_KEY", &public),
        ("SPARQL_USER", "tester"),
        ("SPARQL_PASSWORD", "test-password-aaaaaaaaaaaaaaaaaaaaaa"),
        ("BRIDGE_TRUSTED_PROXIES", "1"),
        ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
        ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
    ]);
    let stop = std::sync::Arc::new(std::sync::atomic::AtomicBool::new(false));
    let answered = std::sync::Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let attackers: Vec<_> = (0..30)
        .map(|number| {
            let (url, heavy, stop, answered) = (
                format!("{}/sparql", bridge.url),
                heavy.trim().to_owned(),
                std::sync::Arc::clone(&stop),
                std::sync::Arc::clone(&answered),
            );
            std::thread::spawn(move || {
                while !stop.load(std::sync::atomic::Ordering::Relaxed) {
                    let _ = client::post(&url)
                        .timeout(Duration::from_secs(10))
                        .set("X-Forwarded-For", &format!("10.9.0.{}", number % 10))
                        .set("Authorization", &format!("Bearer {heavy}"))
                        .set("Content-Type", "application/sparql-query")
                        .send_string("ASK {}");
                    answered.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
                }
            })
        })
        .collect();
    // the attack runs: its heavy tokens have already had thirty responses
    until(
        "thirty responses to the heavy tokens",
        Duration::from_secs(20),
        || answered.load(std::sync::atomic::Ordering::Relaxed) >= 30,
    );
    let mut slowest = Duration::ZERO;
    for _ in 0..20 {
        let started = std::time::Instant::now();
        let by_password = outcome(
            client::post(&format!("{}/sparql", bridge.url))
                .timeout(Duration::from_secs(10))
                .set("X-Forwarded-For", "10.8.0.1")
                .set(
                    "Authorization",
                    "Basic dGVzdGVyOnRlc3QtcGFzc3dvcmQtYWFhYWFhYWFhYWFhYWFhYWFhYWFhYQ==",
                )
                .set("Content-Type", "application/sparql-query")
                .send_string("ASK {}"),
        );
        assert_eq!(by_password.status(), 200);
        slowest = slowest.max(started.elapsed());
        let health = std::time::Instant::now();
        assert_eq!(
            outcome(
                client::get(&format!("{}/health", bridge.url))
                    .timeout(Duration::from_secs(10))
                    .call()
            )
            .status(),
            503
        );
        slowest = slowest.max(health.elapsed());
    }
    stop.store(true, std::sync::atomic::Ordering::Relaxed);
    for attacker in attackers {
        let _ = attacker.join();
    }
    assert!(
        slowest < Duration::from_millis(1500),
        "the password account waited {slowest:?}"
    );
}

/// Tokens pass through the GreyCat-native architecture only if the bridge is set up for it; the refusal of an
/// outgoing call of the bridge does not say why; a SPARQL text that is too long is refused on its announced length,
/// without being read.
#[test]
fn greycat_native_tokens_are_opt_in_and_refusals_tell_little() {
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
    let token = token_command(
        &["issue", "--user", "bob", "--right", "read", "--days", "1"],
        &[("BRIDGE_BISCUIT_PRIVATE_KEY", private.as_str())],
    );
    let through = |bridge: &Bridge| {
        outcome(
            client::post(&format!("{}/greycat/sparql", bridge.url))
                .set("Authorization", &format!("Bearer {}", token.trim()))
                .set("Content-Type", "application/sparql-query")
                .send_string("ASK {}"),
        )
    };
    let closed = start(&[
        ("BRIDGE_BISCUIT_PUBLIC_KEY", &public),
        ("SPARQL_USER", "tester"),
        ("SPARQL_PASSWORD", "test-password-aaaaaaaaaaaaaaaaaaaaaa"),
    ]);
    let refused = through(&closed);
    assert_eq!(refused.status(), 403);
    assert!(
        refused
            .into_string()
            .unwrap()
            .contains("BRIDGE_TOKENS_GREYCAT_NATIVE")
    );
    // the same token passes through the embedded Oxigraph architecture, and through the GreyCat-native architecture
    // once the setting is set (here GreyCat is off: 400 or 502, not 403)
    assert_eq!(ask_with(&closed, &token, "ASK {}").status(), 200);
    let open = start(&[
        ("BRIDGE_BISCUIT_PUBLIC_KEY", &public),
        ("SPARQL_USER", "tester"),
        ("SPARQL_PASSWORD", "test-password-aaaaaaaaaaaaaaaaaaaaaa"),
        ("BRIDGE_TOKENS_GREYCAT_NATIVE", "1"),
    ]);
    assert_ne!(through(&open).status(), 403);
    // a SPARQL text of 2 MiB: refused at once, by its announced length
    let mut stream =
        std::net::TcpStream::connect(closed.url.trim_start_matches("http://")).unwrap();
    stream
        .set_read_timeout(Some(Duration::from_secs(3)))
        .unwrap();
    std::io::Write::write_all(&mut stream, b"POST /sparql HTTP/1.1\r\nHost: bridge\r\nAuthorization: Basic dGVzdGVyOnRlc3QtcGFzc3dvcmQtYWFhYWFhYWFhYWFhYWFhYWFhYWFhYQ==\r\nContent-Type: application/sparql-query\r\nContent-Length: 2097152\r\n\r\n").unwrap();
    let mut head = [0u8; 12];
    stream.read_exact(&mut head).unwrap();
    assert_eq!(&head, b"HTTP/1.1 413");
}

/// Each client holds only a quarter of the memory budget: a single client does not fill it for all the others. A 503
/// refusal is logged as 503.
#[test]
fn a_client_takes_only_its_share_of_the_memory_kept() {
    let bridge = start(&[
        ("BRIDGE_TRUSTED_PROXIES", "1"),
        ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
        ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
        ("BRIDGE_PENDING_MEMORY_MAX_MIB", "200"),
        ("BRIDGE_RESPONSE_MAX_MIB", "256"),
        ("BRIDGE_REQUEST_MEMORY_MAX_MIB", "0"),
        ("BRIDGE_CLIENT_CONCURRENCY_LIMIT", "0"),
        ("BRIDGE_METRICS_OPEN", "1"),
        ("BRIDGE_LOG_FORMAT", "json"),
    ]);
    let values: String = (1..=420)
        .map(|n| n.to_string())
        .collect::<Vec<_>>()
        .join(" ");
    let big = format!("SELECT * {{ VALUES ?a {{ {values} }} VALUES ?b {{ {values} }} }}");
    let address = bridge.url.trim_start_matches("http://").to_owned();
    // a client asks for six responses of about twenty mebibytes and reads none of them: its share is 50 MiB
    let mut deaf = Vec::new();
    for _ in 0..6 {
        let mut stream = std::net::TcpStream::connect(&address).unwrap();
        std::io::Write::write_all(&mut stream, format!("POST /sparql HTTP/1.1\r\nHost: x\r\nX-Forwarded-For: 10.1.1.1\r\nContent-Type: application/sparql-query\r\nContent-Length: {}\r\n\r\n{big}", big.len()).as_bytes()).unwrap();
        deaf.push(stream);
    }
    // the six requests of the deaf client have their response, held or refused: its share is taken
    until(
        "the six responses of the deaf client",
        Duration::from_secs(25),
        || {
            counted(
                &counters(&bridge, &[]),
                "bridge_requests_total",
                "architecture=\"oxigraph\"",
            ) >= 6
        },
    );
    // another client receives its large response whole
    let other = outcome(
        client::post(&format!("{}/sparql", bridge.url))
            .set("X-Forwarded-For", "10.2.2.2")
            .set("Content-Type", "application/sparql-query")
            .send_string(&big),
    );
    assert_eq!(other.status(), 200);
    let mut whole = Vec::new();
    other.into_reader().read_to_end(&mut whole).unwrap();
    let received = whole.len();
    assert!(
        received > 10 << 20 && received < 45 << 20,
        "{received} bytes"
    );
    // the deaf client is refused for its share, and its refusal is logged as a refusal
    let same = outcome(
        client::post(&format!("{}/sparql", bridge.url))
            .set("X-Forwarded-For", "10.1.1.1")
            .set("Content-Type", "application/sparql-query")
            .send_string(&big),
    );
    assert_eq!(same.status(), 503);
    let refused_id = same.header("X-Request-Id").unwrap().to_owned();
    drop(deaf);
    let mut bridge = bridge;
    Command::new("kill")
        .args(["-TERM", &bridge.child.id().to_string()])
        .status()
        .unwrap();
    let mut log = String::new();
    bridge
        .child
        .stdout
        .take()
        .unwrap()
        .read_to_string(&mut log)
        .unwrap();
    let line = log
        .lines()
        .find(|line| line.contains(&refused_id))
        .expect("the refusal is not in the log");
    assert!(line.contains("\"status\":503"), "{line}");
}

/// A half-set account stops start-up. Otherwise, it would protect nothing, without any warning: `SPARQL_WRITE_USER`
/// alone would let the read account write, `SPARQL_USER` alone or an empty list of accounts would leave access open.
#[test]
fn a_half_set_account_stops_the_start() {
    let run = |settings: &[(&str, &str)]| {
        let mut command = Command::new(env!("CARGO_BIN_EXE_oxigraph-bridge"));
        command
            .env_clear()
            .env("GREYCAT_URL", "http://127.0.0.1:9")
            .env("PORT", "0");
        for (name, value) in settings {
            command.env(name, value);
        }
        let output = command.output().unwrap();
        (
            output.status.code(),
            String::from_utf8_lossy(&output.stderr).into_owned(),
        )
    };
    let cases: [(&[(&str, &str)], &str); 6] = [
        (&[("SPARQL_USER", "tester")], "SPARQL_PASSWORD"),
        (&[("SPARQL_PASSWORD", "word")], "SPARQL_USER"),
        (
            &[
                ("SPARQL_USER", "tester"),
                ("SPARQL_PASSWORD", "word"),
                ("SPARQL_WRITE_USER", "author"),
            ],
            "SPARQL_WRITE_PASSWORD",
        ),
        (
            &[
                ("SPARQL_USER", "tester"),
                ("SPARQL_PASSWORD", "word"),
                ("SPARQL_WRITE_PASSWORD", "word"),
            ],
            "SPARQL_WRITE_USER",
        ),
        (
            &[("GREYCAT_WRITE_USER", "author")],
            "GREYCAT_WRITE_PASSWORD",
        ),
        (&[("SPARQL_ACCOUNTS", " ; ;")], "SPARQL_ACCOUNTS"),
    ];
    for (settings, named) in cases {
        let (code, message) = run(settings);
        assert_eq!(code, Some(2), "{settings:?}: {message}");
        assert!(message.contains(named), "{settings:?}: {message}");
    }
}

/// A token's check slot is held only during the check: four long requests with tokens do not shut the door on the
/// other holders. A token refused with 403 counts as a refusal, and is not replayed endlessly.
#[test]
fn a_token_place_is_held_for_the_check_only_and_refused_tokens_are_counted() {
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
    let issuer = [("BRIDGE_BISCUIT_PRIVATE_KEY", private.as_str())];
    let issued = |user: &str| {
        token_command(
            &["issue", "--user", user, "--right", "read", "--days", "1"],
            &issuer,
        )
    };
    let bridge = start(&[
        ("BRIDGE_BISCUIT_PUBLIC_KEY", &public),
        ("SPARQL_USER", "tester"),
        ("SPARQL_PASSWORD", "test-password-aaaaaaaaaaaaaaaaaaaaaa"),
        ("BRIDGE_TRUSTED_PROXIES", "1"),
        ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
        ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
        ("BRIDGE_REQUEST_TIMEOUT_SECONDS", "4"),
        ("BRIDGE_REFUSED_CREDENTIALS_PER_MINUTE", "3"),
    ]);
    let from = |token: &str, address: &str, text: &str| {
        outcome(
            client::post(&format!("{}/sparql", bridge.url))
                .set("Authorization", &format!("Bearer {}", token.trim()))
                .set("X-Forwarded-For", address)
                .set("Content-Type", "application/sparql-query")
                .send_string(text),
        )
        .status()
    };
    // four long requests, from two addresses: as many as there are check slots
    let values: String = (1..=400)
        .map(|n| n.to_string())
        .collect::<Vec<_>>()
        .join(" ");
    // a count: long, without keeping anything in memory
    let endless = format!(
        "SELECT (COUNT(*) AS ?n) {{ VALUES ?a {{ {values} }} VALUES ?b {{ {values} }} VALUES ?c {{ {values} }} VALUES ?d {{ {values} }} }}"
    );
    let long = issued("alice");
    let victim = issued("bob");
    std::thread::scope(|scope| {
        let running: Vec<_> = (0..4)
            .map(|n| {
                scope.spawn({
                    let (from, long, endless) = (&from, &long, &endless);
                    move || {
                        let began = std::time::Instant::now();
                        (
                            from(
                                long,
                                if n < 2 { "203.0.113.1" } else { "203.0.113.2" },
                                endless,
                            ),
                            began.elapsed(),
                        )
                    }
                })
            })
            .collect();
        // The four long requests are being handled, their token checked. The counters are read with the password
        // account, from another address: they take neither a token check slot nor a worker thread.
        let reader = [
            (
                "Authorization",
                "Basic dGVzdGVyOnRlc3QtcGFzc3dvcmQtYWFhYWFhYWFhYWFhYWFhYWFhYWFhYQ==",
            ),
            ("X-Forwarded-For", "203.0.113.50"),
        ];
        until(
            "the four long requests being handled",
            Duration::from_secs(3),
            || {
                counted(
                    &counters(&bridge, &reader),
                    "bridge_requests_processing",
                    "",
                ) >= 4
            },
        );
        // another holder is served meanwhile
        for _ in 0..3 {
            assert_eq!(from(&victim, "203.0.113.9", "ASK {}"), 200);
        }
        for request in running {
            // stopped by the timeout, hence still in progress during the other holder's calls
            let (status, lasted) = request.join().unwrap();
            assert_eq!(status, 504);
            assert!(lasted > Duration::from_millis(2500), "{lasted:?}");
        }
    });
    // a token that its own rules refuse: three refusals, then the address waits, without getting anything more computed
    let holder = [("BRIDGE_BISCUIT_PUBLIC_KEY", public.as_str())];
    let selects = token_command_on(
        victim.trim(),
        &["attenuate", "--rule", r#"check if form("select")"#],
        &holder,
    );
    let seen: Vec<u16> = (0..5)
        .map(|_| from(&selects, "203.0.113.7", "ASK {}"))
        .collect();
    assert_eq!(seen, [403, 403, 403, 429, 429]);
    // another address does not suffer from it
    assert_eq!(from(&victim, "203.0.113.9", "ASK {}"), 200);
}

/// A holder adds to its token facts and a rule with six joins. The library cannot stop a rule in the middle of a
/// round: without a cut-off, the request would hold its thread until the maximum duration (504, never counted), and
/// two tokens with different names would hold the eight threads. The check is cut off after one second, and at the
/// third overrun the origin token is suspended.
///
/// The cut-off follows the processor time of the compute process, one second, which does not depend on the load of
/// the others; the clock is only a second ceiling, at five seconds. What the test checks therefore does not depend on
/// the speed of the machine:
/// - the check is cut off: the refusal says "exceeds the bridge's limits", whereas the rule, left to itself, would run
///   for hours (forty facts, six joins: four billion combinations) and would end in 504 at the maximum duration of the
///   request, here ten minutes;
/// - it is cut off well before this maximum duration;
/// - after three cut-offs, the refusal says "suspended": nothing more is computed.
#[test]
fn a_token_made_heavy_by_its_holder_is_cut_short_then_suspended() {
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
    let issuer = [("BRIDGE_BISCUIT_PRIVATE_KEY", private.as_str())];
    let holder = [("BRIDGE_BISCUIT_PUBLIC_KEY", public.as_str())];
    let issued = |user: &str| {
        token_command(
            &["issue", "--user", user, "--right", "read", "--days", "1"],
            &issuer,
        )
    };
    // The maximum duration of a request: ten minutes (BRIDGE_REQUEST_TIMEOUT_SECONDS below). A check that was not cut off
    // would end there, in 504; the request of the test stops at `patience()` first, with its error.
    // What a cut-off takes at worst: the clock ceiling of the check (5 s), with a wide margin, under `patience()`.
    let cut_within = Duration::from_secs(20);
    let bridge = start(&[
        ("BRIDGE_BISCUIT_PUBLIC_KEY", &public),
        ("SPARQL_USER", "tester"),
        ("SPARQL_PASSWORD", "test-password-aaaaaaaaaaaaaaaaaaaaaa"),
        ("BRIDGE_TRUSTED_PROXIES", "1"),
        ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
        ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
        ("BRIDGE_REQUEST_TIMEOUT_SECONDS", "600"),
    ]);
    let from = |token: &str, address: &str| {
        let began = std::time::Instant::now();
        let answer = outcome(
            client::post(&format!("{}/sparql", bridge.url))
                .set("Authorization", &format!("Bearer {}", token.trim()))
                .set("X-Forwarded-For", address)
                .set("Content-Type", "application/sparql-query")
                .send_string("ASK {}"),
        );
        (
            answer.status(),
            answer.into_string().unwrap_or_default(),
            began.elapsed(),
        )
    };
    let facts = |size: u32| {
        (0..size)
            .map(|n| format!("n({n})"))
            .collect::<Vec<_>>()
            .join("; ")
    };
    let join = "n($a), n($b), n($c), n($d), n($e), n($f), $a + $b + $c + $d + $e + $f < 0";
    // a rule that costs only during the check of the request: reading the name stays fast
    let alice = issued("alice");
    let on_request = token_command_on(
        alice.trim(),
        &[
            "attenuate",
            "--rule",
            &format!("{}; heavy($a) <- operation($o), {join}", facts(40)),
        ],
        &holder,
    );
    let bob = issued("bob");
    for _ in 0..3 {
        let (status, text, took) = from(&on_request, "203.0.113.1");
        assert_eq!(status, 403, "{text}");
        assert!(text.contains("exceeds the bridge's limits"), "{text}");
        assert!(took < cut_within, "{took:?}");
        // meanwhile, another holder is served
        assert_eq!(from(&bob, "203.0.113.9").0, 200);
    }
    // at the third overrun, the origin token and its attenuated tokens are suspended: immediate refusal, wherever they
    // come from
    for token in [&on_request, &alice] {
        let (status, text, took) = from(token, "203.0.113.2");
        assert_eq!(status, 401, "{text}");
        // ("suspended": the refusal comes before any check, without a compute process)
        assert!(text.contains("suspended"), "{text}");
        assert!(took < cut_within, "{took:?}");
    }
    assert_eq!(from(&bob, "203.0.113.9").0, 200);
    // a rule that costs time as soon as the name is read: cut off as well, and counted
    let carol = issued("carol");
    let always = token_command_on(
        carol.trim(),
        &[
            "attenuate",
            "--rule",
            &format!("{}; heavy($a) <- {join}", facts(40)),
        ],
        &holder,
    );
    for _ in 0..3 {
        let (status, text, took) = from(&always, "203.0.113.3");
        assert_eq!(status, 401, "{text}");
        assert!(took < cut_within, "{took:?}");
    }
    let (status, text, _) = from(&carol, "203.0.113.4");
    assert_eq!(status, 401);
    assert!(text.contains("suspended"), "{text}");
}

/// The throttles of tokens are fair to their holders: a limit of 0 added by a holder does not lift the rate; several
/// requests at a time from the same holder are served; a refused token takes nothing from its holder's rate; token
/// refusals do not close the address to password accounts.
#[test]
fn the_throttles_of_tokens_are_fair_to_their_holders() {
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
    let issuer = [("BRIDGE_BISCUIT_PRIVATE_KEY", private.as_str())];
    let holder = [("BRIDGE_BISCUIT_PUBLIC_KEY", public.as_str())];
    let issued = |user: &str| {
        token_command(
            &["issue", "--user", user, "--right", "read", "--days", "1"],
            &issuer,
        )
    };
    let bridge = start(&[
        ("BRIDGE_BISCUIT_PUBLIC_KEY", &public),
        ("SPARQL_USER", "tester"),
        ("SPARQL_PASSWORD", "test-password-aaaaaaaaaaaaaaaaaaaaaa"),
        ("BRIDGE_TRUSTED_PROXIES", "1"),
        ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
        ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
        ("BRIDGE_CLIENT_REQUESTS_PER_MINUTE", "5"),
        ("BRIDGE_REFUSED_CREDENTIALS_PER_MINUTE", "12"),
        ("BRIDGE_CLIENT_CONCURRENCY_LIMIT", "0"),
    ]);
    let asked = |authorization: &str, address: &str| {
        outcome(
            client::post(&format!("{}/sparql", bridge.url))
                .set("Authorization", authorization)
                .set("X-Forwarded-For", address)
                .set("Content-Type", "application/sparql-query")
                .send_string("ASK {}"),
        )
        .status()
    };
    let from = |token: &str, address: &str| asked(&format!("Bearer {}", token.trim()), address);
    // a rate limit of 0 added by the holder lifts nothing. Only the issuer can set a rate: the token that adds one is
    // refused.
    let free = token_command_on(
        issued("alice").trim(),
        &["attenuate", "--rule", r#"limit("requests_per_minute", 0)"#],
        &holder,
    );
    assert_eq!(
        (from(&free, "203.0.113.1"), from(&free, "203.0.113.1")),
        (401, 401)
    );
    // five requests at a time from the same holder, all served
    let bob = issued("bob");
    let together: Vec<u16> = std::thread::scope(|scope| {
        let running: Vec<_> = (0..5)
            .map(|_| scope.spawn(|| from(&bob, "203.0.113.2")))
            .collect();
        running
            .into_iter()
            .map(|request| request.join().unwrap())
            .collect()
    });
    assert_eq!(together, [200; 5]);
    // nine refusals of carol's token, attenuated by someone else, take nothing from her rate
    let carol = issued("carol");
    let selects = token_command_on(
        carol.trim(),
        &["attenuate", "--rule", r#"check if form("select")"#],
        &holder,
    );
    for _ in 0..4 {
        assert_eq!(from(&selects, "203.0.113.3"), 403);
    }
    let kept: Vec<u16> = (0..5).map(|_| from(&carol, "203.0.113.4")).collect();
    assert_eq!(kept, [200; 5]);
    // the address with too many token refusals waits for its tokens, not for its password account
    let seen: Vec<u16> = (0..5).map(|_| from(&selects, "203.0.113.3")).collect();
    assert!(seen.contains(&429), "{seen:?}");
    assert_eq!(
        asked(
            "Basic dGVzdGVyOnRlc3QtcGFzc3dvcmQtYWFhYWFhYWFhYWFhYWFhYWFhYWFhYQ==",
            "203.0.113.3"
        ),
        200
    );
}

/// What a token costs is counted even when its client leaves. A client that closes its connection at once does not
/// give back its check slots while the check goes on: password accounts are not blocked. A client that left before
/// the cut-off of a heavy token gets the overrun counted, up to the suspension. Without a process per request, nothing
/// would cut off the computation of a token: tokens cannot be set up without it.
#[test]
fn what_a_token_costs_is_counted_even_when_its_client_leaves() {
    use std::io::Write;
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
    let issuer = [("BRIDGE_BISCUIT_PRIVATE_KEY", private.as_str())];
    let holder = [("BRIDGE_BISCUIT_PUBLIC_KEY", public.as_str())];
    let issued = |user: &str| {
        token_command(
            &["issue", "--user", user, "--right", "read", "--days", "1"],
            &issuer,
        )
    };
    let bridge = start(&[
        ("BRIDGE_BISCUIT_PUBLIC_KEY", &public),
        ("SPARQL_USER", "tester"),
        ("SPARQL_PASSWORD", "test-password-aaaaaaaaaaaaaaaaaaaaaa"),
        ("BRIDGE_REQUEST_TIMEOUT_SECONDS", "20"),
    ]);
    let address = bridge.url.trim_start_matches("http://").to_owned();
    let facts = |size: u32| {
        (0..size)
            .map(|n| format!("n({n})"))
            .collect::<Vec<_>>()
            .join("; ")
    };
    let join = "n($a), n($b), n($c), n($d), n($e), n($f), $a + $b + $c + $d + $e + $f < 0";
    let by_password = || {
        let began = std::time::Instant::now();
        let status = outcome(
            client::post(&format!("{}/sparql", bridge.url))
                .set(
                    "Authorization",
                    "Basic dGVzdGVyOnRlc3QtcGFzc3dvcmQtYWFhYWFhYWFhYWFhYWFhYWFhYWFhYQ==",
                )
                .set("Content-Type", "application/sparql-query")
                .send_string("ASK {}"),
        )
        .status();
        (status, began.elapsed())
    };
    let leave_after = |token: &str, stay: Duration| {
        let mut stream = std::net::TcpStream::connect(&address).unwrap();
        let text = format!(
            "POST /sparql HTTP/1.1\r\nHost: bridge\r\nAuthorization: Bearer {}\r\nContent-Type: application/sparql-query\r\nContent-Length: 6\r\n\r\nASK {{}}",
            token.trim()
        );
        stream.write_all(text.as_bytes()).unwrap();
        std::thread::sleep(stay);
    };
    // a rule that costs a little as soon as the name is read, 300 requests whose client leaves at once
    let light = token_command_on(
        issued("dave").trim(),
        &[
            "attenuate",
            "--rule",
            &format!("{}; heavy($a) <- {join}", facts(6)),
        ],
        &holder,
    );
    let mut slowest = Duration::ZERO;
    for round in 0..300 {
        leave_after(&light, Duration::from_millis(2));
        if round % 30 == 29 {
            let (status, took) = by_password();
            assert_eq!(status, 200);
            slowest = slowest.max(took);
        }
    }
    let (status, took) = by_password();
    assert_eq!(status, 200);
    assert!(
        slowest.max(took) < Duration::from_secs(2),
        "a password account waited {:?}",
        slowest.max(took)
    );
    assert!(alive(&bridge));

    // a heavy token whose client leaves before the cut-off is counted all the same, then suspended
    let erin = issued("erin");
    let heavy = token_command_on(
        erin.trim(),
        &[
            "attenuate",
            "--rule",
            &format!("{}; heavy($a) <- operation($o), {join}", facts(40)),
        ],
        &holder,
    );
    // (the client leaves at 0.9 s: the check has already taken far more than the quarter of a second that marks it as
    // heavy, and the cut-off, at one second of processor time, has not yet fallen or has just fallen: both cases count)
    // Three overruns to count. On a loaded machine, the computation advances more slowly than the clock, and a
    // departure can fall before the quarter of a second of processor time: it does not count. A fixed number of
    // departures is not enough on a loaded machine. The client therefore leaves until the suspension, twenty times at
    // most. Each departure falls before the cut-off (one second of processor time does not pass in 0.9 s of clock
    // time): only clients that left can get the token suspended.
    let mut departures = 0;
    let suspended = loop {
        leave_after(&heavy, Duration::from_millis(900));
        std::thread::sleep(Duration::from_millis(900));
        departures += 1;
        let answer = ask_with(&bridge, &erin, "ASK {}");
        if answer.status() != 200 || departures == 20 {
            break answer;
        }
    };
    assert_eq!(
        suspended.status(),
        401,
        "token still served after {departures} departures"
    );
    assert!(suspended.into_string().unwrap().contains("suspended"));
    // another holder does not suffer from it
    assert_eq!(ask_with(&bridge, &issued("frank"), "ASK {}").status(), 200);
}

/// Only the issuer can set a rate. A rate added by a holder could bring the bucket of the token's owner down to this
/// rate, or be bypassed by lowering the rate further from one attenuated token to the next. A token with an added
/// block that carries one is therefore refused at admission, with the reason, and the command refuses to write it.
#[test]
fn a_rate_added_by_a_holder_is_refused_and_takes_nothing_from_anyone() {
    let (private, public) = new_keys();
    let issuer = [("BRIDGE_BISCUIT_PRIVATE_KEY", private.as_str())];
    let holder = [("BRIDGE_BISCUIT_PUBLIC_KEY", public.as_str())];
    // the issuer bounds alice to 6 requests per minute
    let alice = token_command(
        &[
            "issue",
            "--user",
            "alice",
            "--right",
            "read",
            "--days",
            "1",
            "--limit",
            "requests_per_minute=6",
        ],
        &issuer,
    );
    let bridge = start(&[
        ("BRIDGE_BISCUIT_PUBLIC_KEY", &public),
        ("SPARQL_USER", "tester"),
        ("SPARQL_PASSWORD", "test-password-aaaaaaaaaaaaaaaaaaaaaa"),
        ("BRIDGE_TRUSTED_PROXIES", "1"),
        ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
        ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
        ("BRIDGE_CLIENT_CONCURRENCY_LIMIT", "0"),
    ]);
    let from = |token: &str, address: &str| {
        let response = outcome(
            client::post(&format!("{}/sparql", bridge.url))
                .set("Authorization", &format!("Bearer {}", token.trim()))
                .set("X-Forwarded-For", address)
                .set("Content-Type", "application/sparql-query")
                .send_string("ASK {}"),
        );
        (
            response.status(),
            response.into_string().unwrap_or_default(),
        )
    };
    // the command refuses to set a rate while attenuating a token, and says why
    let refused = Command::new(env!("CARGO_BIN_EXE_oxigraph-bridge"))
        .env_clear()
        .env("BRIDGE_BISCUIT_PUBLIC_KEY", &public)
        .env("BRIDGE_BISCUIT_TOKEN", alice.trim())
        .args(["token", "attenuate", "--limit", "requests_per_minute=3"])
        .output()
        .unwrap();
    assert!(
        !refused.status.success()
            && String::from_utf8_lossy(&refused.stderr).contains("can only be set by the issuer"),
        "{}",
        String::from_utf8_lossy(&refused.stderr)
    );
    // written by hand in an added block, lower or lower still, or derived from a rule that does not name it: refused
    let added = |token: &str, rule: &str| {
        token_command_on(token.trim(), &["attenuate", "--rule", rule], &holder)
    };
    let bob = added(&alice, r#"limit("requests_per_minute", 5)"#);
    for (number, token) in [
        bob.clone(),
        added(&bob, r#"limit("requests_per_minute", 4)"#),
        added(&alice, "limit($n, 1) <- limit($n, $v)"),
    ]
    .iter()
    .enumerate()
    {
        let (status, text) = from(token, &format!("203.0.113.{number}"));
        assert_eq!(status, 401, "{text}");
        assert!(text.contains("can only be set by the issuer"), "{text}");
    }
    // an attenuated token without an added rate passes, and shares the rate of its origin token: 6 in all, not one more
    let carol = added(&alice, r#"check if form("ask")"#);
    let served = (0..5)
        .filter(|_| from(&carol, "203.0.113.8").0 == 200)
        .count()
        + (0..5)
            .filter(|_| from(&alice, "203.0.113.9").0 == 200)
            .count();
    assert_eq!(served, 6);
}

/// A token whose check costs one second of processor time: it is refused with 403, and counted heavy.
fn heavy_token(issued: &str, holder: &[(&str, &str)]) -> String {
    let facts = (0..40)
        .map(|n| format!("n({n})"))
        .collect::<Vec<_>>()
        .join("; ");
    let join = "n($a), n($b), n($c), n($d), n($e), n($f), $a + $b + $c + $d + $e + $f < 0";
    token_command_on(
        issued.trim(),
        &[
            "attenuate",
            "--rule",
            &format!("{facts}; heavy($a) <- operation($o), {join}"),
        ],
        holder,
    )
}

/// A malformed query: refused with 400 for its shape, without computing anything.
fn nested() -> String {
    format!(
        "SELECT * {{ {}?s ?p{} }}",
        "{ ".repeat(250),
        " }".repeat(250)
    )
}

/// What a token costs is never read from another request of the same worker thread. A request refused before any
/// computation (400 for nesting, 429 from the throttle) costs nothing: alice's honest token is not counted heavy in
/// place of mallory's, nor suspended. A single worker thread here: all the requests go through it one after the other.
#[test]
fn a_token_is_never_counted_heavy_for_what_another_one_cost() {
    let (private, public) = new_keys();
    let issuer = [("BRIDGE_BISCUIT_PRIVATE_KEY", private.as_str())];
    let holder = [("BRIDGE_BISCUIT_PUBLIC_KEY", public.as_str())];
    let issued = |user: &str| {
        token_command(
            &["issue", "--user", user, "--right", "read", "--days", "1"],
            &issuer,
        )
    };
    let bridge = start(&[
        ("BRIDGE_BISCUIT_PUBLIC_KEY", &public),
        ("SPARQL_USER", "tester"),
        ("SPARQL_PASSWORD", "test-password-aaaaaaaaaaaaaaaaaaaaaa"),
        ("BRIDGE_TRUSTED_PROXIES", "1"),
        ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
        ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
        ("BRIDGE_CONCURRENT_REQUESTS", "1"),
        ("BRIDGE_REFUSED_CREDENTIALS_PER_MINUTE", "0"),
    ]);
    let from = |token: &str, address: &str, text: &str| {
        let response = outcome(
            client::post(&format!("{}/sparql", bridge.url))
                .set("Authorization", &format!("Bearer {}", token.trim()))
                .set("X-Forwarded-For", address)
                .set("Content-Type", "application/sparql-query")
                .send_string(text),
        );
        (
            response.status(),
            response.into_string().unwrap_or_default(),
        )
    };
    // mallory: a heavy token, cut off at one second of processor time
    let (status, text) = from(
        &heavy_token(&issued("mallory"), &holder),
        "203.0.113.66",
        "ASK {}",
    );
    assert!(
        status == 403 && text.contains("exceeds the bridge's limits"),
        "{status} {text}"
    );
    // alice: a token without rules. Four requests refused for their shape, before any computation
    let alice = issued("alice");
    for _ in 0..4 {
        assert_eq!(from(&alice, "203.0.113.1", &nested()).0, 400);
    }
    // her token is not suspended: none of her requests cost anything
    let (status, text) = from(&alice, "203.0.113.2", "ASK {}");
    assert_eq!(status, 200, "{text}");
}

/// A token has sixteen blocks at most, counted without checking any signature, and the refusal throttle comes before
/// any reading. Otherwise, all the signatures of a token of dozens of blocks would be checked at each request on the
/// single connection thread.
#[test]
fn a_token_of_many_blocks_is_refused_and_the_throttle_of_refusals_comes_before_any_reading() {
    let (private, public) = new_keys();
    let holder = [("BRIDGE_BISCUIT_PUBLIC_KEY", public.as_str())];
    let mut token = token_command(
        &["issue", "--user", "alice", "--right", "read", "--days", "1"],
        &[("BRIDGE_BISCUIT_PRIVATE_KEY", private.as_str())],
    );
    let bridge = start(&[
        ("BRIDGE_BISCUIT_PUBLIC_KEY", &public),
        ("SPARQL_USER", "tester"),
        ("SPARQL_PASSWORD", "test-password-aaaaaaaaaaaaaaaaaaaaaa"),
        ("BRIDGE_TRUSTED_PROXIES", "1"),
        ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
        ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
        ("BRIDGE_REFUSED_CREDENTIALS_PER_MINUTE", "5"),
        ("BRIDGE_LOG_FORMAT", "json"),
    ]);
    let from = |token: &str, address: &str| {
        let response = outcome(
            client::post(&format!("{}/sparql", bridge.url))
                .set("Authorization", &format!("Bearer {}", token.trim()))
                .set("X-Forwarded-For", address)
                .set("Content-Type", "application/sparql-query")
                .send_string("ASK {}"),
        );
        (
            response.status(),
            response.into_string().unwrap_or_default(),
        )
    };
    // fifteen blocks added: sixteen in all, the token passes
    for _ in 0..15 {
        token = token_command_on(token.trim(), &["attenuate", "--read-only"], &holder);
    }
    assert_eq!(from(&token, "203.0.113.1").0, 200);
    // one more: refused, with the reason
    let longer = token_command_on(token.trim(), &["attenuate", "--read-only"], &holder);
    let (status, text) = from(&longer, "203.0.113.2");
    assert!(
        status == 401 && text.contains("sixteen blocks"),
        "{status} {text}"
    );
    // its refusals count against its address: at the sixth, it waits, and nothing more of its token is read
    let seen: Vec<u16> = (0..8).map(|_| from(&longer, "203.0.113.2").0).collect();
    assert!(
        seen.iter().filter(|status| **status == 401).count() <= 4 && seen.ends_with(&[429, 429]),
        "{seen:?}"
    );
    // another address, and a password account from the same address, do not suffer from it
    assert_eq!(from(&token, "203.0.113.1").0, 200);
    let by_password = outcome(
        client::post(&format!("{}/sparql", bridge.url))
            .set(
                "Authorization",
                "Basic dGVzdGVyOnRlc3QtcGFzc3dvcmQtYWFhYWFhYWFhYWFhYWFhYWFhYWFhYQ==",
            )
            .set("X-Forwarded-For", "203.0.113.2")
            .set("Content-Type", "application/sparql-query")
            .send_string("ASK {}"),
    );
    assert_eq!(by_password.status(), 200);
}

/// An expired token is refused at admission, and every refusal of a request with a token counts against the address.
/// Otherwise, the holder of an expired attenuated token would hold the check slots of the origin token with requests
/// refused with 400 for their shape, never seen as expired nor counted.
#[test]
fn an_expired_token_is_refused_at_admission_and_every_refusal_of_a_token_counts() {
    let (private, public) = new_keys();
    let issuer = [("BRIDGE_BISCUIT_PRIVATE_KEY", private.as_str())];
    let holder = [("BRIDGE_BISCUIT_PUBLIC_KEY", public.as_str())];
    let alice = token_command(
        &["issue", "--user", "alice", "--right", "read", "--days", "1"],
        &issuer,
    );
    let expired = token_command_on(
        alice.trim(),
        &[
            "attenuate",
            "--rule",
            "check if time($t), $t < 2020-01-01T00:00:00Z",
        ],
        &holder,
    );
    let bridge = start(&[
        ("BRIDGE_BISCUIT_PUBLIC_KEY", &public),
        ("SPARQL_USER", "tester"),
        ("SPARQL_PASSWORD", "test-password-aaaaaaaaaaaaaaaaaaaaaa"),
        ("BRIDGE_TRUSTED_PROXIES", "1"),
        ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
        ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
        ("BRIDGE_REFUSED_CREDENTIALS_PER_MINUTE", "5"),
        ("BRIDGE_LOG_FORMAT", "json"),
    ]);
    let from = |token: &str, address: &str, text: &str| {
        let response = outcome(
            client::post(&format!("{}/sparql", bridge.url))
                .set("Authorization", &format!("Bearer {}", token.trim()))
                .set("X-Forwarded-For", address)
                .set("Content-Type", "application/sparql-query")
                .send_string(text),
        );
        (
            response.status(),
            response.into_string().unwrap_or_default(),
        )
    };
    // the expired token is refused for what it is, even with a query that its shape would get refused
    let (status, text) = from(&expired, "203.0.113.5", &nested());
    assert!(
        status == 401 && text.contains("token expired"),
        "{status} {text}"
    );
    // its refusals count: the address waits after five
    let seen: Vec<u16> = (0..8)
        .map(|_| from(&expired, "203.0.113.5", &nested()).0)
        .collect();
    assert!(
        seen.ends_with(&[429, 429]) && !seen.contains(&400),
        "{seen:?}"
    );
    // a valid token whose request is refused for its shape: counted too, wherever the refusal falls
    let seen: Vec<u16> = (0..8)
        .map(|_| from(&alice, "203.0.113.6", &nested()).0)
        .collect();
    assert!(
        seen.starts_with(&[400, 400]) && seen.ends_with(&[429, 429]),
        "{seen:?}"
    );
    // the holder of the origin token, from another address, is served as if nothing had happened
    assert_eq!(from(&alice, "203.0.113.7", "ASK {}").0, 200);
}

/// A revoked token never passes, even when GreyCat is unreachable at the bridge's start-up. The bridge refuses every
/// token, 503 with `Retry-After: 1`, as long as no read of the list of revoked tokens has succeeded, and retries it
/// every second.
#[test]
fn a_revoked_token_never_passes_before_the_list_was_read() {
    let (private, public) = new_keys();
    let token = token_command(
        &[
            "issue", "--user", "mallory", "--right", "read", "--days", "1",
        ],
        &[("BRIDGE_BISCUIT_PRIVATE_KEY", &private)],
    );
    let id = token_command_on(
        token.trim(),
        &["inspect"],
        &[("BRIDGE_BISCUIT_PUBLIC_KEY", &public)],
    )
    .lines()
    .last()
    .unwrap()
    .to_owned();
    let list = std::sync::Arc::new(std::sync::Mutex::new(None));
    let greycat = revocations_only(std::sync::Arc::clone(&list));
    let bridge = start(&[
        ("GREYCAT_URL", &greycat),
        ("BRIDGE_BISCUIT_PUBLIC_KEY", &public),
        ("SPARQL_USER", "tester"),
        ("SPARQL_PASSWORD", "test-password-aaaaaaaaaaaaaaaaaaaaaa"),
        ("BRIDGE_HEALTH_CHECK_TIMEOUT_SECONDS", "1"),
    ]);
    // GreyCat does not answer: refused, to retry in one second, never served
    for _ in 0..3 {
        let refused = ask_with(&bridge, &token, "ASK {}");
        assert_eq!(refused.status(), 503);
        assert_eq!(refused.header("Retry-After"), Some("1"));
        assert!(
            refused
                .into_string()
                .unwrap()
                .contains("has not yet been read")
        );
    }
    // GreyCat comes back with the token in its list: refused as revoked, from the next second, not 30 s later
    *list.lock().unwrap() = Some(format!("[\"{id}\"]"));
    // The token stays refused with 503 until the list is read again, never served; a request sent more than 1.1 s
    // after GreyCat came back is refused as revoked.
    let back = std::time::Instant::now();
    loop {
        let asked = back.elapsed();
        let status = ask_with(&bridge, &token, "ASK {}").status();
        if status == 401 {
            break;
        }
        assert_eq!(status, 503, "token served before the list was read again");
        assert!(
            asked < Duration::from_millis(1100),
            "list not read again {asked:?} after GreyCat came back"
        );
        // (ten requests at most: far from the threshold of refusals per address)
        std::thread::sleep(Duration::from_millis(100));
    }
    // a password account never waited for the list
    let by_password = outcome(
        client::post(&format!("{}/sparql", bridge.url))
            .set(
                "Authorization",
                "Basic dGVzdGVyOnRlc3QtcGFzc3dvcmQtYWFhYWFhYWFhYWFhYWFhYWFhYWFhYQ==",
            )
            .set("Content-Type", "application/sparql-query")
            .send_string("ASK {}"),
    );
    assert_eq!(by_password.status(), 200);
}

/// A token bridge without a password account does not start: a call without anything would read, write and delete
/// through it. Exception: the public read-only bridge (`BRIDGE_PUBLIC_READ=1`, without a GreyCat write account), where
/// nothing is written, write tokens included.
#[test]
fn a_bridge_with_tokens_and_no_account_does_not_start_unless_public_and_read_only() {
    let (private, public) = new_keys();
    let run = |settings: &[(&str, &str)]| {
        let mut command = Command::new(env!("CARGO_BIN_EXE_oxigraph-bridge"));
        command
            .env_clear()
            .env("GREYCAT_URL", "http://127.0.0.1:9")
            .env("PORT", "0")
            .env("BRIDGE_INSTANCE_NAME", "test");
        for (name, value) in settings {
            command.env(name, value);
        }
        // a bridge that starts does not stop by itself: after ten seconds, it is stopped, and that is reported
        let mut child = command
            .stdout(Stdio::null())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap();
        let deadline = std::time::Instant::now() + Duration::from_secs(10);
        while child.try_wait().unwrap().is_none() && std::time::Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(50));
        }
        let started = child.try_wait().unwrap().is_none();
        if started {
            let _ = child.kill();
        }
        let output = child.wait_with_output().unwrap();
        (
            if started { None } else { output.status.code() },
            String::from_utf8_lossy(&output.stderr).into_owned(),
        )
    };
    let writer = [
        ("GREYCAT_WRITE_USER", "writer"),
        ("GREYCAT_WRITE_PASSWORD", "x"),
    ];
    let (code, message) = run(&[
        &[("BRIDGE_BISCUIT_PUBLIC_KEY", public.as_str())][..],
        &writer,
    ]
    .concat());
    assert_eq!(code, Some(2), "{message}");
    assert!(
        message.contains("no password account") && message.contains("BRIDGE_PUBLIC_READ=1"),
        "{message}"
    );
    let (code, message) = run(&[("BRIDGE_BISCUIT_PUBLIC_KEY", public.as_str())]);
    assert_eq!(code, Some(2), "{message}");
    let (code, message) = run(&[
        &[
            ("BRIDGE_BISCUIT_PUBLIC_KEY", public.as_str()),
            ("BRIDGE_PUBLIC_READ", "1"),
        ][..],
        &writer,
    ]
    .concat());
    assert_eq!(code, Some(2), "{message}");
    assert!(message.contains("remove GREYCAT_WRITE_USER"), "{message}");
    // the setting without purpose also stops start-up
    let (code, message) = run(&[("BRIDGE_PUBLIC_READ", "1")]);
    assert_eq!(code, Some(2), "{message}");
    // the public read-only bridge: it reads without anything, and never writes, neither without anything nor with a
    // write token
    let bridge = start(&[
        ("BRIDGE_BISCUIT_PUBLIC_KEY", &public),
        ("BRIDGE_PUBLIC_READ", "1"),
    ]);
    assert_eq!(ask(&bridge).status(), 200);
    let writing = token_command(
        &["issue", "--user", "bob", "--right", "write", "--days", "1"],
        &[("BRIDGE_BISCUIT_PRIVATE_KEY", &private)],
    );
    let update = |text: &str, token: Option<&str>| {
        let request = client::post(&format!("{}/sparql", bridge.url))
            .set("Content-Type", "application/sparql-update");
        let request = match token {
            Some(token) => request.set("Authorization", &format!("Bearer {}", token.trim())),
            None => request,
        };
        outcome(request.send_string(text)).status()
    };
    for text in [
        "INSERT DATA { <http://example.org/a> <http://example.org/p> 1 }",
        "DROP GRAPH <http://example.org/g>",
        "CLEAR ALL",
    ] {
        assert_eq!(update(text, None), 403, "{text}");
        assert_eq!(update(text, Some(&writing)), 403, "{text}");
    }
    let put = outcome(
        client::put(&format!("{}/store?graph=http://example.org/g", bridge.url))
            .set("Content-Type", "application/n-triples")
            .send_string("<http://example.org/a> <http://example.org/p> <http://example.org/b> ."),
    );
    assert_eq!(put.status(), 403);
    // a bridge without tokens and without accounts (local bench, public federation) starts
    let open = start(&[]);
    assert_eq!(ask(&open).status(), 200);
}
