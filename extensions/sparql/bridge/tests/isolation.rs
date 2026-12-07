//! Integration tests of the computation in a separate process (the embedded Oxigraph architecture): the real bridge
//! program is started.
//!
//! The Oxigraph engine does not stop during a pure computation. These tests send the bridge queries that read nothing
//! in GreyCat and compute indefinitely (a sorted product of `VALUES`: 64 million rows). They check that the bridge
//! answers at the deadline or at the memory ceiling, stays alive, and leaves no process behind.

mod client;
mod common;

use std::io::{BufRead, BufReader, Read, Write};
use std::net::{TcpListener, TcpStream};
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

/// Starts the bridge on a port the system gives it (`PORT=0`), read from its "listening" line. Never a port drawn
/// then released, which another process could take in the meantime (see `common::listening_address`).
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
        .stderr(Stdio::piped())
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

/// An endless computation without reads: 64 million rows to sort.
fn endless() -> String {
    let values: String = (1..=400)
        .map(|n| n.to_string())
        .collect::<Vec<_>>()
        .join(" ");
    format!(
        "SELECT * {{ VALUES ?a {{ {values} }} VALUES ?b {{ {values} }} VALUES ?c {{ {values} }} }} ORDER BY ?c ?b ?a"
    )
}

fn asked(bridge: &Bridge, text: &str) -> (u16, String, Duration) {
    let started = Instant::now();
    let result = client::post(&format!("{}/sparql", bridge.url))
        .set("Content-Type", "application/sparql-query")
        .send_string(text);
    let response = match result {
        Ok(response) | Err(client::Error::Status(_, response)) => response,
        Err(e) => panic!("no response: {e}"),
    };
    (
        response.status(),
        response.into_string().unwrap_or_default(),
        started.elapsed(),
    )
}

/// The bridge's compute processes still alive.
fn children(bridge: &Bridge) -> Vec<String> {
    let listed = Command::new("pgrep")
        .args(["-P", &bridge.child.id().to_string()])
        .output()
        .unwrap();
    String::from_utf8_lossy(&listed.stdout)
        .split_whitespace()
        .map(str::to_owned)
        .collect()
}

fn resident_mib(pid: &str) -> u64 {
    let printed = Command::new("ps")
        .args(["-o", "rss=", "-p", pid])
        .output()
        .unwrap();
    String::from_utf8_lossy(&printed.stdout)
        .trim()
        .parse::<u64>()
        .unwrap_or(0)
        >> 10
}

fn none_left(bridge: &Bridge) {
    for _ in 0..40 {
        if children(bridge).is_empty() {
            return;
        }
        std::thread::sleep(Duration::from_millis(50));
    }
    panic!("compute processes remain: {:?}", children(bridge));
}

/// A pure computation is stopped at the deadline, even before its first result.
#[test]
fn a_pure_computation_is_stopped_at_the_time_limit() {
    let bridge = start(&[
        ("BRIDGE_REQUEST_TIMEOUT_SECONDS", "2"),
        ("BRIDGE_RESPONSE_MAX_MIB", "4096"),
        ("BRIDGE_REQUEST_MEMORY_MAX_MIB", "0"),
    ]);
    let (status, text, took) = asked(&bridge, &endless());
    assert_eq!(status, 504, "{text}");
    assert!(
        took >= Duration::from_secs(2) && took < Duration::from_secs(4),
        "{took:?}"
    );
    none_left(&bridge);
    // the bridge computed nothing itself: its memory did not move, and it answers
    assert!(resident_mib(&bridge.child.id().to_string()) < 100);
    assert_eq!(asked(&bridge, "ASK {}").0, 200);
}

/// A pure computation is stopped at the memory ceiling.
#[test]
fn a_pure_computation_is_stopped_at_the_memory_ceiling() {
    let bridge = start(&[
        ("BRIDGE_REQUEST_TIMEOUT_SECONDS", "60"),
        ("BRIDGE_RESPONSE_MAX_MIB", "4096"),
        ("BRIDGE_REQUEST_MEMORY_MAX_MIB", "64"),
    ]);
    let query = endless();
    let url = format!("{}/sparql", bridge.url);
    let asking = std::thread::spawn(move || {
        let started = Instant::now();
        let result = client::post(&url)
            .set("Content-Type", "application/sparql-query")
            .send_string(&query);
        let response = match result {
            Ok(response) | Err(client::Error::Status(_, response)) => response,
            Err(e) => panic!("no response: {e}"),
        };
        (
            response.status(),
            response.into_string().unwrap_or_default(),
            started.elapsed(),
        )
    });
    // during the computation, the memory of the compute process is read: it does not exceed its ceiling by much
    let mut most = 0;
    while !asking.is_finished() {
        for pid in children(&bridge) {
            most = most.max(resident_mib(&pid));
        }
        std::thread::sleep(Duration::from_millis(20));
    }
    let (status, text, took) = asking.join().unwrap();
    assert_eq!(status, 500, "{text}");
    assert!(text.contains("BRIDGE_REQUEST_MEMORY_MAX_MIB"), "{text}");
    assert!(took < Duration::from_secs(20), "{took:?}");
    assert!(
        most < 160,
        "the compute process took {most} MiB under a ceiling of 64"
    );
    none_left(&bridge);
    assert_eq!(asked(&bridge, "ASK {}").0, 200);
}

/// A compute process that dies (fatal engine error, memory exhausted, signal) takes down only its own request.
#[test]
fn a_computation_that_dies_fails_its_own_request_only() {
    let bridge = start(&[
        ("BRIDGE_REQUEST_TIMEOUT_SECONDS", "30"),
        ("BRIDGE_RESPONSE_MAX_MIB", "4096"),
        ("BRIDGE_REQUEST_MEMORY_MAX_MIB", "0"),
        ("BRIDGE_LOG_FORMAT", "json"),
    ]);
    let query = endless();
    let url = format!("{}/sparql", bridge.url);
    let asking = std::thread::spawn(move || {
        match client::post(&url)
            .set("Content-Type", "application/sparql-query")
            .send_string(&query)
        {
            Ok(response) | Err(client::Error::Status(_, response)) => (
                response.status(),
                response.into_string().unwrap_or_default(),
            ),
            Err(e) => panic!("no response: {e}"),
        }
    });
    let mut killed = false;
    for _ in 0..100 {
        if let Some(pid) = children(&bridge).first() {
            Command::new("kill").args(["-KILL", pid]).status().unwrap();
            killed = true;
            break;
        }
        std::thread::sleep(Duration::from_millis(50));
    }
    assert!(killed, "no compute process seen");
    let (status, text) = asking.join().unwrap();
    assert_eq!(status, 500);
    assert!(text.contains("stopped abruptly"), "{text}");
    // the bridge lives, answers, and its log keeps the request
    assert_eq!(asked(&bridge, "ASK {}").0, 200);
    none_left(&bridge);
    let mut bridge = bridge;
    Command::new("kill")
        .args(["-TERM", &bridge.child.id().to_string()])
        .status()
        .unwrap();
    let (mut log, mut errors) = (String::new(), String::new());
    bridge
        .child
        .stdout
        .take()
        .unwrap()
        .read_to_string(&mut log)
        .unwrap();
    bridge
        .child
        .stderr
        .take()
        .unwrap()
        .read_to_string(&mut errors)
        .unwrap();
    assert!(
        log.lines().any(|line| line.contains("\"status\":500")
            && line.contains("\"architecture\":\"oxigraph\"")),
        "{log}"
    );
    assert!(errors.contains("stopped without a response"), "{errors}");
}

/// A client that leaves during the computation: its compute process is killed, it does not compute for nobody.
#[test]
fn a_client_gone_during_the_computation_frees_its_process() {
    let bridge = start(&[
        ("BRIDGE_REQUEST_TIMEOUT_SECONDS", "30"),
        ("BRIDGE_RESPONSE_MAX_MIB", "4096"),
        ("BRIDGE_REQUEST_MEMORY_MAX_MIB", "0"),
    ]);
    let query = endless();
    let mut stream = TcpStream::connect(&bridge.address).unwrap();
    stream.write_all(format!("POST /sparql HTTP/1.1\r\nHost: x\r\nContent-Type: application/sparql-query\r\nContent-Length: {}\r\n\r\n{query}", query.len()).as_bytes()).unwrap();
    let mut seen = false;
    for _ in 0..100 {
        seen = !children(&bridge).is_empty();
        if seen {
            break;
        }
        std::thread::sleep(Duration::from_millis(50));
    }
    assert!(seen, "no compute process seen");
    drop(stream);
    none_left(&bridge);
    assert_eq!(asked(&bridge, "ASK {}").0, 200);
}

/// A fake GreyCat that counts account logins, and returns an empty page to every search.
fn counting_greycat() -> (String, std::sync::Arc<std::sync::atomic::AtomicUsize>) {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let url = format!("http://{}", listener.local_addr().unwrap());
    let logins = std::sync::Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let count = std::sync::Arc::clone(&logins);
    std::thread::spawn(move || {
        for stream in listener.incoming() {
            let Ok(mut stream) = stream else { continue };
            let count = std::sync::Arc::clone(&count);
            std::thread::spawn(move || {
                let mut reader = BufReader::new(stream.try_clone().unwrap());
                loop {
                    let (mut first, mut length) = (String::new(), 0usize);
                    if reader.read_line(&mut first).unwrap_or(0) == 0 {
                        return;
                    }
                    loop {
                        let mut line = String::new();
                        if reader.read_line(&mut line).unwrap_or(0) == 0 || line == "\r\n" {
                            break;
                        }
                        if let Some(value) =
                            line.to_ascii_lowercase().strip_prefix("content-length:")
                        {
                            length = value.trim().parse().unwrap_or(0);
                        }
                    }
                    let mut body = vec![0u8; length];
                    if reader.read_exact(&mut body).is_err() {
                        return;
                    }
                    let answer = if first.contains("login") {
                        count.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
                        "\"session\"".to_owned()
                    } else if let Some(permissions) = first
                        .contains("Identity::permissions")
                        .then(|| common::accounts_answer(&first, None, &body))
                        .flatten()
                    {
                        // the permissions of the read account
                        permissions
                    } else {
                        "{\"rows\":[],\"next\":null}".to_owned()
                    };
                    let written = stream.write_all(format!("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{answer}", answer.len()).as_bytes());
                    if written.is_err() {
                        return;
                    }
                }
            });
        }
    });
    (url, logins)
}

/// The GreyCat session opened by a compute process comes back to the bridge: the next one does not log in again.
#[test]
fn the_session_of_greycat_is_kept_from_one_computation_to_the_next() {
    let (greycat, logins) = counting_greycat();
    let bridge = start(&[("GREYCAT_URL", &greycat)]);
    for _ in 0..5 {
        assert_eq!(asked(&bridge, "SELECT * { ?s ?p ?o } LIMIT 1").0, 200);
    }
    assert_eq!(logins.load(std::sync::atomic::Ordering::Relaxed), 1);
}

/// The GreyCat-native architecture never starts a compute process, and the cost of one process per request stays
/// low. The bridge never computes itself: the timed read needs a process that can be stopped (see `nesting.rs`).
#[test]
fn the_cost_of_a_process_per_request_stays_low() {
    let isolated = start(&[]);
    let (status, text, _) = asked(&isolated, "SELECT (1 + 1 AS ?x) {}");
    assert!(status == 200 && text.contains('2'), "{status} {text}");
    // the GreyCat-native architecture never starts a compute process: the bridge computes nothing
    let through = client::post(&format!("{}/greycat/sparql", isolated.url))
        .set("Content-Type", "application/sparql-query")
        .send_string("ASK {}");
    assert!(matches!(through, Err(client::Error::Status(502, _))));
    // the cost of one process per request, measured over 50 requests
    let started = Instant::now();
    for _ in 0..50 {
        assert_eq!(asked(&isolated, "ASK {}").0, 200);
    }
    let apart = started.elapsed().as_secs_f64() * 1000.0 / 50.0;
    println!("ASK {{}}: {apart:.1} ms in a separate process");
    assert!(apart < 200.0, "{apart} ms per request");
}

/// A compute process dies with its bridge, and only with it. A killed bridge leaves no computation running until its
/// deadline. A shutdown signal received by the computation alone does not cut a request the bridge lets finish.
#[test]
fn a_computation_dies_with_its_bridge_and_only_with_it() {
    let bridge = start(&[
        ("BRIDGE_REQUEST_TIMEOUT_SECONDS", "3"),
        ("BRIDGE_RESPONSE_MAX_MIB", "4096"),
        ("BRIDGE_REQUEST_MEMORY_MAX_MIB", "0"),
    ]);
    let query = endless();
    let mut stream = TcpStream::connect(&bridge.address).unwrap();
    stream
        .set_read_timeout(Some(Duration::from_secs(10)))
        .unwrap();
    stream.write_all(format!("POST /sparql HTTP/1.1\r\nHost: x\r\nContent-Type: application/sparql-query\r\nContent-Length: {}\r\n\r\n{query}", query.len()).as_bytes()).unwrap();
    let mut computing = Vec::new();
    for _ in 0..100 {
        computing = children(&bridge);
        if !computing.is_empty() {
            break;
        }
        std::thread::sleep(Duration::from_millis(50));
    }
    assert_eq!(computing.len(), 1);
    // a shutdown signal received by the compute process itself does not kill it: the request runs to its end (here 504)
    Command::new("kill")
        .args(["-TERM", &computing[0]])
        .status()
        .unwrap();
    let mut answer = [0u8; 12];
    stream.read_exact(&mut answer).unwrap();
    assert_eq!(&answer, b"HTTP/1.1 504");
    // the bridge killed outright: its compute process does not outlive it
    let mut bridge = start(&[
        ("BRIDGE_REQUEST_TIMEOUT_SECONDS", "60"),
        ("BRIDGE_RESPONSE_MAX_MIB", "4096"),
        ("BRIDGE_REQUEST_MEMORY_MAX_MIB", "0"),
    ]);
    let mut stream = TcpStream::connect(&bridge.address).unwrap();
    stream.write_all(format!("POST /sparql HTTP/1.1\r\nHost: x\r\nContent-Type: application/sparql-query\r\nContent-Length: {}\r\n\r\n{query}", query.len()).as_bytes()).unwrap();
    let mut computing = Vec::new();
    for _ in 0..100 {
        computing = children(&bridge);
        if !computing.is_empty() {
            break;
        }
        std::thread::sleep(Duration::from_millis(50));
    }
    assert_eq!(computing.len(), 1);
    bridge.child.kill().unwrap();
    bridge.child.wait().unwrap();
    let alive = |pid: &str| {
        Command::new("kill")
            .args(["-0", pid])
            .stderr(Stdio::null())
            .status()
            .unwrap()
            .success()
    };
    let started = Instant::now();
    while alive(&computing[0]) {
        assert!(
            started.elapsed() < Duration::from_secs(3),
            "the compute process outlives the bridge"
        );
        std::thread::sleep(Duration::from_millis(50));
    }
}

/// 25 successive doublings of a text (a 2.5 KB query) would take the compute process beyond a gigabyte. The memory
/// ceiling of the computation (here 64 MiB) stops it.
#[test]
fn a_computation_that_doubles_its_memory_stays_under_its_ceiling() {
    let bridge = start(&[
        ("BRIDGE_REQUEST_TIMEOUT_SECONDS", "30"),
        ("BRIDGE_REQUEST_MEMORY_MAX_MIB", "64"),
    ]);
    let doubles: String = (0..25)
        .map(|i| format!("BIND(CONCAT(?x{i}, ?x{i}) AS ?x{}) ", i + 1))
        .collect();
    let query = format!(
        "SELECT (STRLEN(?x25) AS ?n) {{ BIND(\"0123456789abcdef0123456789abcdef\" AS ?x0) {doubles} }}"
    );
    let url = format!("{}/sparql", bridge.url);
    let asking = std::thread::spawn(move || {
        match client::post(&url)
            .set("Content-Type", "application/sparql-query")
            .send_string(&query)
        {
            Ok(response) | Err(client::Error::Status(_, response)) => (
                response.status(),
                response.into_string().unwrap_or_default(),
            ),
            Err(e) => panic!("no response: {e}"),
        }
    });
    let mut most = 0;
    while !asking.is_finished() {
        for pid in children(&bridge) {
            most = most.max(resident_mib(&pid));
        }
        std::thread::sleep(Duration::from_millis(5));
    }
    let (status, text) = asking.join().unwrap();
    assert_eq!(status, 500, "{text}");
    assert!(text.contains("BRIDGE_REQUEST_MEMORY_MAX_MIB"), "{text}");
    assert!(
        most < 160,
        "the compute process took {most} MiB under a ceiling of 64"
    );
    none_left(&bridge);
}
