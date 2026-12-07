//! What the operations integration tests share: start the bridge, a fake GreyCat, read the log.
#![allow(dead_code)]

use crate::client;
use std::io::{BufRead, BufReader, Read, Write};
use std::net::{TcpListener, TcpStream};
use std::process::{Child, Command, Stdio};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

/// The longest a test waits for one step (see `client::patience`). Each test file compiles this module on its own,
/// and some of them do not use it: like the rest of the module (dead_code above), it is allowed to go unused there.
#[allow(unused_imports)]
pub use crate::client::patience;

pub struct Bridge {
    pub child: Child,
    pub address: String,
    pub url: String,
}

impl Drop for Bridge {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

/// The address the bridge really listens on, read from its first line of standard output ("SPARQL bridge listening
/// on …"). Read byte by byte up to the end of that line: nothing after it is taken, `log_of` reads it later.
/// `None` if the bridge stops before writing it. Any other first line stops the test: it would be lost.
///
/// The tests start the bridge with `PORT=0` and read here the port the system gave it. A free port drawn, released,
/// then handed to the bridge could be taken by another process on the machine in between, and the test would then
/// talk to a server other than its own.
pub fn listening_address(child: &mut Child) -> Option<String> {
    let out = child
        .stdout
        .as_mut()
        .expect("the bridge's standard output must be a pipe");
    let (mut line, mut byte) = (Vec::new(), [0u8; 1]);
    loop {
        match out.read(&mut byte) {
            Ok(0) | Err(_) => return None,
            Ok(_) if byte[0] == b'\n' => break,
            Ok(_) => line.push(byte[0]),
        }
    }
    let line = String::from_utf8_lossy(&line);
    let address = line
        .strip_prefix("SPARQL bridge listening on ")
        .and_then(|rest| rest.split(',').next());
    Some(
        address
            .unwrap_or_else(|| panic!("unexpected first line from the bridge: {line}"))
            .to_owned(),
    )
}

/// Starts the bridge with these settings and waits until it answers. `errors`: where its standard error goes.
pub fn start_with(settings: &[(&str, &str)], errors: fn() -> Stdio) -> Bridge {
    let mut command = Command::new(env!("CARGO_BIN_EXE_oxigraph-bridge"));
    command
        .env_clear()
        .env("GREYCAT_URL", accounts_only())
        .env("PORT", "0");
    // with tokens, the bridge asks for the name of its database: a test that does not give one names it "tester"
    let tokens = settings
        .iter()
        .any(|(name, _)| *name == "BRIDGE_BISCUIT_PUBLIC_KEY");
    if tokens
        && !settings
            .iter()
            .any(|(name, _)| *name == "BRIDGE_INSTANCE_NAME")
    {
        command.env("BRIDGE_INSTANCE_NAME", "tester");
    }
    // and it must have read the list of revoked tokens once: a GreyCat that holds only that list, empty
    if tokens && !settings.iter().any(|(name, _)| *name == "GREYCAT_URL") {
        command.env("GREYCAT_URL", revocations_only());
    }
    for (name, value) in settings {
        command.env(name, value);
    }
    let child = command
        .stdout(Stdio::piped())
        .stderr(errors())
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
    // the port belongs to this bridge: all that is left is to wait until it serves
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

pub fn start(settings: &[(&str, &str)]) -> Bridge {
    start_with(settings, Stdio::null)
}

/// Stops the bridge and returns its log and its exit code.
pub fn log_of(mut bridge: Bridge) -> (String, Option<i32>) {
    Command::new("kill")
        .args(["-TERM", &bridge.child.id().to_string()])
        .status()
        .unwrap();
    let mut written = String::new();
    bridge
        .child
        .stdout
        .take()
        .unwrap()
        .read_to_string(&mut written)
        .unwrap();
    let code = bridge.child.wait().unwrap().code();
    (written, code)
}

pub fn gauge(bridge: &Bridge, name: &str) -> u64 {
    let counters = client::get(&format!("{}/metrics", bridge.url))
        .call()
        .unwrap()
        .into_string()
        .unwrap();
    counters
        .lines()
        .find_map(|line| {
            line.strip_prefix(name)
                .and_then(|value| value.trim().parse().ok())
        })
        .unwrap_or_else(|| panic!("{name} missing from the metrics"))
}

pub fn open(bridge: &Bridge, sent: &[u8]) -> TcpStream {
    let mut stream = TcpStream::connect(&bridge.address).unwrap();
    stream.write_all(sent).unwrap();
    stream
}

/// The whole response of a connection that the bridge closes, or what has arrived of it within `most`.
pub fn answer_of(stream: &mut TcpStream, most: Duration) -> String {
    // (no effect on a connection the bridge has already closed: the read will report it)
    let _ = stream.set_read_timeout(Some(most));
    let mut read = Vec::new();
    let mut part = [0u8; 4096];
    let started = Instant::now();
    while started.elapsed() < most {
        match stream.read(&mut part) {
            Ok(0) | Err(_) => break,
            Ok(got) => read.extend_from_slice(&part[..got]),
        }
        // a short response is complete as soon as its announced body is there
        if let Some(end) = read.windows(4).position(|window| window == b"\r\n\r\n") {
            let head = String::from_utf8_lossy(&read[..end]).to_ascii_lowercase();
            let length: usize = head
                .lines()
                .find_map(|line| line.strip_prefix("content-length:"))
                .map_or(0, |value| value.trim().parse().unwrap());
            if read.len() >= end + 4 + length {
                break;
            }
        }
    }
    String::from_utf8_lossy(&read).into_owned()
}

/// What a fake GreyCat has received: the path of each call and the size of its body.
pub type Calls = Arc<Mutex<Vec<(String, usize)>>>;

/// The test write accounts: a fake GreyCat gives them the permissions of the `writer` role, and any other account
/// those of the `reader` role.
const WRITERS: [&str; 3] = ["w", "writer", "author"];

/// What a fake GreyCat answers to the calls of the bridge's account check, nothing for any other call. An account
/// login (`login`) returns a session that carries its name; reading the permissions
/// (`runtime::Identity::permissions`) returns those of its role. The bridge serves
/// nothing until it has read these permissions, so every fake GreyCat must state them.
pub fn accounts_answer(first: &str, authorization: Option<&str>, body: &[u8]) -> Option<String> {
    if first.contains("login") {
        let user = serde_json::from_slice::<Vec<serde_json::Value>>(body)
            .ok()
            .and_then(|args| {
                args.first()
                    .and_then(|user| user.as_str().map(str::to_owned))
            })
            .unwrap_or_default();
        return Some(serde_json::Value::String(format!("session:{user}")).to_string());
    }
    if first.contains("Identity::permissions") {
        let user = authorization
            .and_then(|value| value.strip_prefix("session:"))
            .unwrap_or_default();
        return Some(
            if WRITERS.contains(&user) {
                r#"["public","read","write"]"#
            } else {
                r#"["public","read"]"#
            }
            .to_owned(),
        );
    }
    None
}

/// Reads an HTTP request on `reader`: its first line, its `Authorization` header and its body. `None` at the end of
/// the connection.
pub fn read_request(
    reader: &mut BufReader<TcpStream>,
) -> Option<(String, Option<String>, Vec<u8>)> {
    let (mut first, mut length, mut authorization) = (String::new(), 0usize, None);
    if reader.read_line(&mut first).unwrap_or(0) == 0 {
        return None;
    }
    loop {
        let mut line = String::new();
        if reader.read_line(&mut line).unwrap_or(0) == 0 || line == "\r\n" {
            break;
        }
        let lower = line.to_ascii_lowercase();
        if let Some(value) = lower.strip_prefix("content-length:") {
            length = value.trim().parse().unwrap_or(0);
        }
        if lower.starts_with("authorization:") {
            authorization = Some(line["authorization:".len()..].trim().to_owned());
        }
    }
    let mut body = vec![0u8; length];
    reader.read_exact(&mut body).ok()?;
    Some((first, authorization, body))
}

/// A fake GreyCat that answers only the bridge's account check (`accounts_answer`): any other call finds the
/// connection closed, like a closed port. It is the tests' unreachable GreyCat, once the accounts are checked.
pub fn accounts_only() -> String {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let url = format!("http://{}", listener.local_addr().unwrap());
    std::thread::spawn(move || {
        for stream in listener.incoming() {
            let Ok(mut stream) = stream else { continue };
            std::thread::spawn(move || {
                let mut reader = BufReader::new(stream.try_clone().unwrap());
                while let Some((first, authorization, body)) = read_request(&mut reader) {
                    let Some(answer) = accounts_answer(&first, authorization.as_deref(), &body)
                    else {
                        break;
                    };
                    let _ = stream.write_all(format!("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{answer}", answer.len()).as_bytes());
                }
                let _ = stream.shutdown(std::net::Shutdown::Both);
            });
        }
    });
    url
}

/// A mute GreyCat: it answers the bridge's account check (`accounts_answer`), then keeps open, without ever
/// answering, any connection that asks for anything else, until the tests end.
pub fn mute_but_accounts() -> String {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let url = format!("http://{}", listener.local_addr().unwrap());
    std::thread::spawn(move || {
        for stream in listener.incoming() {
            let Ok(mut stream) = stream else { continue };
            std::thread::spawn(move || {
                let mut reader = BufReader::new(stream.try_clone().unwrap());
                while let Some((first, authorization, body)) = read_request(&mut reader) {
                    let Some(answer) = accounts_answer(&first, authorization.as_deref(), &body)
                    else {
                        break;
                    };
                    let _ = stream.write_all(format!("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{answer}", answer.len()).as_bytes());
                }
                // mute: the connection stays open, without a response
                loop {
                    std::thread::sleep(Duration::from_secs(3600));
                }
            });
        }
    });
    url
}

/// A fake GreyCat. It answers the bridge's account check (`accounts_answer`); any other call is handed to `answer`,
/// which receives the path of the call and writes the whole HTTP response. Returns its address and the list of calls
/// received.
pub fn fake_greycat(
    answer: impl Fn(&str, &mut TcpStream) + Send + Sync + 'static,
) -> (String, Calls) {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let url = format!("http://{}", listener.local_addr().unwrap());
    let calls: Calls = Arc::default();
    let (seen, answer) = (Arc::clone(&calls), Arc::new(answer));
    std::thread::spawn(move || {
        for stream in listener.incoming() {
            let Ok(mut stream) = stream else { continue };
            // responses a test writes in several pieces also leave without waiting (see `json`)
            let _ = stream.set_nodelay(true);
            let (seen, answer) = (Arc::clone(&seen), Arc::clone(&answer));
            std::thread::spawn(move || {
                let mut reader = BufReader::new(stream.try_clone().unwrap());
                loop {
                    let Some((first, authorization, body)) = read_request(&mut reader) else {
                        return;
                    };
                    let (path, length) =
                        (first.split(' ').nth(1).unwrap_or("").to_owned(), body.len());
                    // logging in to the account and reading its permissions, outside the counted calls
                    if let Some(answer) = accounts_answer(&first, authorization.as_deref(), &body) {
                        let _ = stream.write_all(format!("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{answer}", answer.len()).as_bytes());
                        continue;
                    }
                    seen.lock().unwrap().push((path.clone(), length));
                    if path.contains("triples_held") {
                        json(&mut stream, none_held(&body).as_bytes());
                        continue;
                    }
                    answer(&path, &mut stream);
                }
            });
        }
    });
    (url, calls)
}

/// A GreyCat that holds only the list of revoked tokens, empty: any other call finds the connection closed, like a
/// closed port. The bridge refuses every token until it has read this list once.
pub fn revocations_only() -> String {
    fake_greycat(|path, stream| {
        if path.contains("taken_back") {
            json(stream, b"[]");
        } else {
            let _ = stream.shutdown(std::net::Shutdown::Both);
        }
    })
    .0
}

/// The response leaves in a single write. In two (the header, then the body), Nagle's algorithm would hold the body
/// back until the header is acknowledged, which Linux delays by 40 ms: each call to the fake GreyCat would take
/// 40 ms, and an `INSERT DATA` of 1,900 graphs through `/sparql` (1,901 calls) 76 s. macOS does not delay this way.
pub fn json(stream: &mut TcpStream, body: &[u8]) {
    let mut answer = format!(
        "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n",
        body.len()
    )
    .into_bytes();
    answer.extend_from_slice(body);
    let _ = stream.write_all(&answer);
}

/// The answer of an empty GreyCat to `sparql_api::triples_held` (whether a batch of triples exists, `body` its
/// arguments): none is held, one false value per triple asked.
pub fn none_held(body: &[u8]) -> String {
    let asked = serde_json::from_slice::<serde_json::Value>(body)
        .ok()
        .and_then(|arguments| arguments[0].as_array().map(Vec::len))
        .unwrap_or(0);
    serde_json::json!(vec![false; asked]).to_string()
}

/// The ordinary answers of an empty GreyCat.
pub fn empty(path: &str, stream: &mut TcpStream) {
    if path.contains("scan") {
        json(stream, b"{\"rows\": [], \"next\": null}");
    } else if path.contains("graphs") || path.contains("taken_back") {
        json(stream, b"[]");
    } else if path.contains("sparql_api::update") {
        // an update through the GreyCat-native architecture returns the bytes of triples written: none in an empty GreyCat
        json(stream, b"0");
    } else {
        json(stream, b"null");
    }
}

pub fn status_and_text(result: Result<client::Response, client::Error>) -> (u16, String) {
    match result {
        Ok(response) | Err(client::Error::Status(_, response)) => (
            response.status(),
            response.into_string().unwrap_or_default(),
        ),
        Err(e) => panic!("no response: {e}"),
    }
}

pub fn applied(calls: &Calls) -> usize {
    calls
        .lock()
        .unwrap()
        .iter()
        .filter(|(path, _)| path.contains("load_api::apply"))
        .count()
}

/// A query that gives a response of `side` × `side` rows, computed without GreyCat.
pub fn square(side: usize) -> String {
    let values: String = (1..=side)
        .map(|n| n.to_string())
        .collect::<Vec<_>>()
        .join(" ");
    format!("SELECT * {{ VALUES ?a {{ {values} }} VALUES ?b {{ {values} }} }}")
}

pub fn post_from(address: &str, text: &str) -> Vec<u8> {
    format!("POST /sparql HTTP/1.1\r\nHost: x\r\nX-Forwarded-For: {address}\r\nContent-Type: application/sparql-query\r\nAccept: text/csv\r\nContent-Length: {}\r\n\r\n{text}", text.len()).into_bytes()
}
