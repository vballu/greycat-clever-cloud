//! Integration tests of federated queries (`SERVICE`): the real bridge program is started, in front of a fake GreyCat
//! and fake remote endpoints, all on this machine.
//!
//! Through the embedded Oxigraph architecture (`/sparql`) and through the GreyCat-native architecture (`/greycat/sparql`):
//! - an address off the list of instances is refused without any network exit;
//! - the `Authorization` header the bridge receives never leaves; each instance receives only the identity the client
//!   gives it (`SPARQL-Service-Authorization`), which appears neither in a log, nor in `/metrics`, nor in `ps`;
//! - a called instance handles a relayed request like any other;
//! - a redirect is not followed, a loop is refused;
//! - the bounds: number of calls, response size, duration;
//! - `SERVICE SILENT`, the metrics;
//! - GreyCat-native architecture: the text sent to GreyCat carries the remote solutions as `VALUES`, and a query
//!   without `SERVICE` leaves unchanged, byte for byte.

mod client;
mod common;

use common::*;
use std::io::{BufRead, BufReader, Read, Write};
use std::net::TcpListener;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

/// A request received by a fake server: its first line, its headers in lower case, its body.
#[derive(Clone, Debug)]
struct Asked {
    line: String,
    headers: String,
    body: String,
}

impl Asked {
    fn header(&self, name: &str) -> Option<String> {
        self.headers.lines().find_map(|line| {
            line.strip_prefix(&format!("{name}:"))
                .map(|value| value.trim().to_owned())
        })
    }
}

type Seen = Arc<Mutex<Vec<Asked>>>;

/// A fake HTTP server: `answer` returns the whole response to each request. Returns its address and what it received.
fn served(answer: impl Fn(&Asked) -> Vec<u8> + Send + Sync + 'static) -> (String, Seen) {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let url = format!("http://{}", listener.local_addr().unwrap());
    let seen: Seen = Arc::default();
    let (kept, answer) = (Arc::clone(&seen), Arc::new(answer));
    std::thread::spawn(move || {
        for stream in listener.incoming() {
            let Ok(mut stream) = stream else { continue };
            let (kept, answer) = (Arc::clone(&kept), Arc::clone(&answer));
            std::thread::spawn(move || {
                let mut reader = BufReader::new(stream.try_clone().unwrap());
                loop {
                    let (mut line, mut headers, mut length) =
                        (String::new(), String::new(), 0usize);
                    if reader.read_line(&mut line).unwrap_or(0) == 0 {
                        return;
                    }
                    loop {
                        let mut header = String::new();
                        if reader.read_line(&mut header).unwrap_or(0) == 0 || header == "\r\n" {
                            break;
                        }
                        let (name, value) = header.split_once(':').unwrap_or((&header, ""));
                        let name = name.to_ascii_lowercase();
                        if name == "content-length" {
                            length = value.trim().parse().unwrap_or(0);
                        }
                        headers.push_str(&format!("{name}:{value}"));
                    }
                    let mut body = vec![0u8; length];
                    if reader.read_exact(&mut body).is_err() {
                        return;
                    }
                    // logging in to the bridge's accounts and reading their permissions, outside the calls
                    let authorization = headers
                        .lines()
                        .find_map(|header| header.strip_prefix("authorization:"))
                        .map(str::trim)
                        .map(str::to_owned);
                    if let Some(accounts) =
                        common::accounts_answer(&line, authorization.as_deref(), &body)
                    {
                        if stream
                            .write_all(&http("200 OK", "application/json", "", accounts.as_bytes()))
                            .is_err()
                        {
                            return;
                        }
                        continue;
                    }
                    let asked = Asked {
                        line: line.trim().to_owned(),
                        headers,
                        body: String::from_utf8_lossy(&body).into_owned(),
                    };
                    // (the bridge's login to GreyCat does not count among the calls)
                    if !asked.line.contains("login") {
                        kept.lock().unwrap().push(asked.clone());
                    }
                    if stream.write_all(&answer(&asked)).is_err() {
                        return;
                    }
                }
            });
        }
    });
    (url, seen)
}

fn http(status: &str, kind: &str, more: &str, body: &[u8]) -> Vec<u8> {
    let mut answer = format!(
        "HTTP/1.1 {status}\r\nContent-Type: {kind}\r\n{more}Content-Length: {}\r\n\r\n",
        body.len()
    )
    .into_bytes();
    answer.extend_from_slice(body);
    answer
}

fn results(body: &str) -> Vec<u8> {
    http(
        "200 OK",
        "application/sparql-results+json",
        "",
        body.as_bytes(),
    )
}

/// An empty fake GreyCat, whose engine always answers an empty table. The texts it is asked to evaluate can be read
/// in what it received (`sent_to_engine`).
fn greycat() -> (String, Seen) {
    served(|asked| {
        let body = if asked.line.contains("login") {
            "\"session\"".to_owned()
        } else if asked.line.contains("described") {
            // what GreyCat says about a text to a token (GreyCat-native architecture)
            serde_json::to_string(r#"{"form":"select","updates":[],"targets":[],"reads":[],"words":false,"service":true}"#).unwrap()
        } else if asked.line.contains("query_as") {
            serde_json::to_string("text/csv\na\r\n").unwrap()
        } else if asked.line.contains("scan") {
            "{\"rows\": [], \"next\": null}".to_owned()
        } else if asked.line.contains("triples_held") {
            none_held(asked.body.as_bytes())
        } else if asked.line.contains("graphs") || asked.line.contains("taken_back") {
            "[]".to_owned()
        } else if asked.line.contains("sparql_api::update") {
            // an update through the GreyCat-native architecture returns the bytes of triples written
            "0".to_owned()
        } else {
            "null".to_owned()
        };
        http("200 OK", "application/json", "", body.as_bytes())
    })
}

/// The SPARQL texts the fake GreyCat received for its engine.
fn sent_to_engine(seen: &Seen) -> Vec<String> {
    seen.lock()
        .unwrap()
        .iter()
        .filter(|asked| asked.line.contains("query_as"))
        .map(|asked| {
            serde_json::from_str::<serde_json::Value>(&asked.body).unwrap()[0]
                .as_str()
                .unwrap()
                .to_owned()
        })
        .collect()
}

const TWO: &str = r#"{"head":{"vars":["a","b"]},"results":{"bindings":[
    {"a":{"type":"uri","value":"http://example.org/nantes"},"b":{"type":"literal","value":"Nantes \"la belle\"","xml:lang":"fr"}},
    {"a":{"type":"uri","value":"http://example.org/brest"},"b":{"type":"literal","value":"139000","datatype":"http://www.w3.org/2001/XMLSchema#integer"}}]}}"#;

/// Waits until `done` is true, one minute at most: beyond that, the test fails by saying what did not happen.
fn until(what: &str, done: impl Fn() -> bool) {
    let started = Instant::now();
    while !done() {
        assert!(started.elapsed() < patience(), "never happened: {what}");
        std::thread::sleep(Duration::from_millis(10));
    }
}

/// A bridge in front of `greycat`, whose list of instances is `instances`.
fn bridge(greycat: &str, instances: &str, more: &[(&str, &str)]) -> Bridge {
    let mut settings = vec![
        ("GREYCAT_URL", greycat),
        ("BRIDGE_FEDERATION", "1"),
        ("BRIDGE_FEDERATION_INSTANCES", instances),
        ("BRIDGE_METRICS_OPEN", "1"),
    ];
    settings.extend_from_slice(more);
    start(&settings)
}

fn ask(bridge: &Bridge, route: &str, text: &str) -> (u16, String) {
    status_and_text(
        client::post(&format!("{}{route}", bridge.url))
            .set("Content-Type", "application/sparql-query")
            .set("Accept", "text/csv")
            .send_string(text),
    )
}

/// The name of the header through which the client gives the identity for a remote instance.
const GIVEN: &str = "SPARQL-Service-Authorization";
/// Alice's account on the test's bridge.
const ALICE: &str = "Basic YWxpY2U6YWxpY2UtcGFzc3dvcmQtYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWE=";
/// The settings of Alice's account. A client with neither an account nor a token gives an identity to
/// no instance; the tests that give one present this account.
const ACCOUNT: [(&str, &str); 2] = [
    ("SPARQL_USER", "alice"),
    ("SPARQL_PASSWORD", "alice-password-aaaaaaaaaaaaaaaaaaaaaaa"),
];

/// A request that presents `identity` to the bridge, and gives `given` (address, value) to the remote instances.
fn ask_giving(
    bridge: &Bridge,
    route: &str,
    identity: Option<&str>,
    given: &[(&str, &str)],
    text: &str,
) -> (u16, String) {
    let mut request = client::post(&format!("{}{route}", bridge.url))
        .set("Content-Type", "application/sparql-query")
        .set("Accept", "text/csv");
    if let Some(identity) = identity {
        request = request.set("Authorization", identity);
    }
    for (address, value) in given {
        request = request.set(GIVEN, &format!("{address} {value}"));
    }
    status_and_text(request.send_string(text))
}

/// The bridge started with these settings stops at start-up: its exit code and its message.
fn refused_at_start(settings: &[(&str, &str)]) -> (Option<i32>, String) {
    let mut command = std::process::Command::new(env!("CARGO_BIN_EXE_oxigraph-bridge"));
    command
        .env_clear()
        .env("GREYCAT_URL", common::accounts_only())
        .env("PORT", "0");
    for (name, value) in settings {
        command.env(name, value);
    }
    let output = command.output().unwrap();
    (
        output.status.code(),
        String::from_utf8_lossy(&output.stderr).into_owned(),
    )
}

const ROUTES: [&str; 2] = ["/sparql", "/greycat/sparql"];

#[test]
fn federation_without_a_list_of_instances_does_not_start() {
    let run = refused_at_start;
    let (code, said) = run(&[("BRIDGE_FEDERATION", "1")]);
    assert_eq!(code, Some(2));
    assert!(said.contains("BRIDGE_FEDERATION_INSTANCES"), "{said}");
    let (code, said) = run(&[("BRIDGE_FEDERATION_INSTANCES", "http://127.0.0.1:1/sparql")]);
    assert!(
        code == Some(2) && said.contains("BRIDGE_FEDERATION=1"),
        "{said}"
    );
    let (code, said) = run(&[
        ("BRIDGE_FEDERATION", "1"),
        (
            "BRIDGE_FEDERATION_INSTANCES",
            "http://127.0.0.1:1/sparql?x=1",
        ),
    ]);
    assert!(
        code == Some(2) && said.contains("BRIDGE_FEDERATION_INSTANCES"),
        "{said}"
    );
    // outside the private network (IPv4 in 10/8, 172.16/12, 192.168/16, 127/8, or a name in BRIDGE_FEDERATION_PRIVATE_SUFFIXES),
    // an instance uses https, unless a test setting says otherwise
    let suffixes = ("BRIDGE_FEDERATION_PRIVATE_SUFFIXES", ".private.example");
    for open in [
        "http://sparql.example.org/sparql",
        "http://172.32.0.1/sparql",
        "http://11.0.0.1/sparql",
        "http://private.example/sparql",
        "http://b.private.example.elsewhere.example/sparql",
        "http://[::1]:81/sparql",
        "http://[fd00::1]/sparql",
    ] {
        let (code, said) = run(&[
            ("BRIDGE_FEDERATION", "1"),
            ("BRIDGE_FEDERATION_INSTANCES", open),
            suffixes,
        ]);
        assert!(code == Some(2) && said.contains("https"), "{open}: {said}");
    }
    // without a private suffix, no name is private: an http instance named by a name stops the start
    let (code, said) = run(&[
        ("BRIDGE_FEDERATION", "1"),
        (
            "BRIDGE_FEDERATION_INSTANCES",
            "http://app-b.private.example/sparql",
        ),
    ]);
    assert!(
        code == Some(2)
            && said.contains("BRIDGE_FEDERATION_PRIVATE_SUFFIXES")
            && said.contains("https"),
        "{said}"
    );
    // strict form of the setting, and no suffix without federation
    for wrong in [
        "private.example",
        ".example",
        ".Private.example",
        ".private.example,",
        ".private..example",
    ] {
        let (code, said) = run(&[
            ("BRIDGE_FEDERATION", "1"),
            ("BRIDGE_FEDERATION_INSTANCES", "https://a.example/sparql"),
            ("BRIDGE_FEDERATION_PRIVATE_SUFFIXES", wrong),
        ]);
        assert!(
            code == Some(2) && said.contains("BRIDGE_FEDERATION_PRIVATE_SUFFIXES"),
            "{wrong}: {said}"
        );
    }
    let (code, said) = run(&[suffixes]);
    assert!(
        code == Some(2) && said.contains("BRIDGE_FEDERATION=1"),
        "{said}"
    );
    let private = "http://10.2.0.5:8080/sparql,http://172.31.0.1/sparql,http://192.168.1.2/sparql,http://127.0.0.1:81/sparql,http://app-b.private.example/sparql,http://APP-B.PRIVATE.EXAMPLE:81/sparql";
    start(&[
        ("GREYCAT_URL", "http://127.0.0.1:9"),
        ("BRIDGE_FEDERATION", "1"),
        ("BRIDGE_FEDERATION_INSTANCES", private),
        suffixes,
    ]);
    let (greycat, _) = greycat();
    start(&[
        ("GREYCAT_URL", &greycat),
        ("BRIDGE_FEDERATION", "1"),
        (
            "BRIDGE_FEDERATION_INSTANCES",
            "http://sparql.public.example/sparql",
        ),
        ("BRIDGE_TEST_FEDERATION_HTTP", "1"),
    ]);
    // a bridge without an account federates: it sends only the identities the client gives
    start(&[
        ("GREYCAT_URL", &greycat),
        ("BRIDGE_FEDERATION", "1"),
        (
            "BRIDGE_FEDERATION_INSTANCES",
            "https://sparql.example.org/sparql,http://app-b.private.example:8080/sparql",
        ),
        suffixes,
    ]);
}

/// Without the setting, nothing changes: `SERVICE` fails through the embedded Oxigraph architecture, and goes as is
/// to GreyCat through the GreyCat-native architecture.
#[test]
fn without_the_setting_nothing_goes_out() {
    let (remote, asked) = served(|_| results(TWO));
    let (greycat, seen) = greycat();
    let bridge = start(&[
        ("GREYCAT_URL", &greycat),
        ("BRIDGE_TEST_PRIVATE_LOAD_TARGETS", "1"),
    ]);
    let text = format!("SELECT * {{ SERVICE <{remote}/sparql> {{ ?a ?p ?b }} }}");
    // a refused query, 400
    let (status, said) = ask(&bridge, "/sparql", &text);
    assert!(
        status == 400 && said.contains("BRIDGE_FEDERATION"),
        "{status} {said}"
    );
    assert_eq!(ask(&bridge, "/greycat/sparql", &text).0, 200);
    assert_eq!(sent_to_engine(&seen), [text]);
    assert!(asked.lock().unwrap().is_empty());
}

#[test]
fn an_address_off_the_list_is_refused_without_any_network_exit() {
    let (listed, asked_listed) = served(|_| results(TWO));
    let (other, asked_other) = served(|_| results(TWO));
    let (greycat, seen) = greycat();
    let bridge = bridge(&greycat, &format!("{listed}/greycat/sparql"), &[]);
    for route in ROUTES {
        // another machine, another path, the same path made longer, parameters, a name added: nothing gets through
        for address in [
            format!("{other}/greycat/sparql"),
            format!("{listed}/sparql"),
            format!("{listed}/greycat/sparql/"),
            format!("{listed}/greycat/sparql?x=1"),
            format!("{listed}/greycat/../greycat/sparql"),
            listed.replace("http://", "http://u:p@") + "/greycat/sparql",
        ] {
            let (status, said) = ask(
                &bridge,
                route,
                &format!("SELECT * {{ SERVICE <{address}> {{ ?a ?p ?b }} }}"),
            );
            // the query is refused, 400, with the same message
            assert_eq!(status, 400, "{route} {address}: {said}");
            assert!(said.contains("SERVICE refused"), "{said}");
            // with SILENT, the refusal is silenced, and nothing leaves either
            assert_eq!(
                ask(
                    &bridge,
                    route,
                    &format!("SELECT * {{ SERVICE SILENT <{address}> {{ ?a ?p ?b }} }}")
                )
                .0,
                200,
                "{route} {address}"
            );
        }
        // SERVICE ?variable is refused, even bound to an instance on the list
        let (status, said) = ask(
            &bridge,
            route,
            &format!(
                "SELECT * {{ VALUES ?where {{ <{listed}/greycat/sparql> }} SERVICE ?where {{ ?a ?p ?b }} }}"
            ),
        );
        assert!(
            status == 400 && said.contains("SERVICE ?variable"),
            "{route}: {status} {said}"
        );
        // a block inside EXISTS too: Oxigraph's engine would count an error there as a solution found
        for test in ["EXISTS", "NOT EXISTS"] {
            let (status, said) = ask(
                &bridge,
                route,
                &format!(
                    "SELECT * {{ VALUES ?a {{ 1 }} FILTER {test} {{ SERVICE <{listed}/greycat/sparql> {{ ?a ?p ?b }} }} }}"
                ),
            );
            assert!(
                status == 400 && said.contains("EXISTS"),
                "{route}: {status} {said}"
            );
        }
        // a block inside GRAPH likewise: the two architectures would not evaluate it in the same place
        let (status, said) = ask(
            &bridge,
            route,
            &format!(
                "SELECT * {{ GRAPH <http://example.org/g> {{ ?a ?p ?c . SERVICE <{listed}/greycat/sparql> {{ ?a ?p ?b }} }} }}"
            ),
        );
        assert!(
            status == 400 && said.contains("GRAPH"),
            "{route}: {status} {said}"
        );
    }
    // the refusal is reported wherever the block is: it is never taken for an absence of solutions
    for route in ROUTES {
        for place in ["OPTIONAL", "MINUS", "{ ?a ?p ?b } UNION"] {
            let (status, said) = ask(
                &bridge,
                route,
                &format!(
                    "SELECT * {{ VALUES ?a {{ 1 }} {place} {{ SERVICE <{other}/greycat/sparql> {{ ?a ?p ?b }} }} }}"
                ),
            );
            assert!(
                status == 400 && said.contains("SERVICE refused"),
                "{route} {place}: {status} {said}"
            );
        }
    }
    assert!(asked_listed.lock().unwrap().is_empty() && asked_other.lock().unwrap().is_empty());
    // through the GreyCat-native architecture, only SILENT gives GreyCat a query: the block is an empty group there
    assert!(
        sent_to_engine(&seen)
            .iter()
            .all(|text| text == "SELECT * {  { }  }"),
        "{:?}",
        sent_to_engine(&seen)
    );
    assert_eq!(gauge(&bridge, "bridge_federation_calls_total"), 30);
    assert_eq!(gauge(&bridge, "bridge_federation_failures_total"), 30);
}

/// Zero trust: the `Authorization` header the bridge receives never goes to an instance, through any form of query
/// of either architecture. Each instance receives only the identity the client gives it, an instance without an
/// identity receives none. The given identity is written neither in the log, nor in `/metrics`, nor in a message.
/// Only a `SELECT` leaves, by `POST`.
#[test]
fn the_identity_of_the_bridge_never_goes_out_and_each_instance_gets_its_own() {
    let (first, asked_first) = served(|_| results(TWO));
    let (second, asked_second) = served(|_| results(TWO));
    let (failing, _) = served(|_| http("403 Forbidden", "text/plain", "", b"no"));
    let (greycat, _) = greycat();
    let (first_at, second_at, failing_at) = (
        format!("{first}/greycat/sparql"),
        format!("{second}/sparql"),
        format!("{failing}/sparql"),
    );
    // (a test with more than ten sends from the same client: above the default ceiling)
    let bridge = bridge(
        &greycat,
        &format!("{first_at},{second_at},{failing_at}"),
        &[
            ("SPARQL_USER", "alice"),
            ("SPARQL_PASSWORD", "alice-password-aaaaaaaaaaaaaaaaaaaaaaa"),
            ("BRIDGE_FEDERATION_CALLS_PER_MINUTE", "1000"),
        ],
    );
    let (for_first, for_failing) = (
        "Basic Zmlyc3QtaW5zdGFuY2U=",
        "Bearer token-for-the-refusing-one",
    );
    let block = |at: &str| format!("SERVICE <{at}> {{ ?a <http://example.org/name> ?b }}");
    let both = format!("{} {}", block(&first_at), block(&second_at));
    let forms = [
        format!(
            "PREFIX e: <http://example.org/>\nSELECT * {{ SERVICE <{first_at}> {{ ?a e:name ?b }} }}"
        ),
        format!("SELECT * {{ {both} }}"),
        format!("ASK {{ {both} }}"),
        format!("CONSTRUCT {{ ?a <http://example.org/name> ?b }} WHERE {{ {both} }}"),
        format!("DESCRIBE ?a WHERE {{ {both} }}"),
        format!(
            "SELECT * {{ {{ {} }} UNION {{ {} }} }}",
            block(&first_at),
            block(&second_at)
        ),
        format!(
            "SELECT * {{ VALUES ?z {{ 1 }} OPTIONAL {{ {} }} MINUS {{ {} }} }}",
            block(&first_at),
            block(&second_at)
        ),
        format!(
            "SELECT * {{ {{ SELECT ?a ?b {{ {} }} }} {} }}",
            block(&first_at),
            block(&second_at)
        ),
    ];
    for route in ROUTES {
        for text in &forms {
            let request = client::post(&format!("{}{route}", bridge.url))
                .set("Authorization", ALICE)
                .set(GIVEN, &format!("{first_at} {for_first}"))
                .set("Content-Type", "application/sparql-query")
                .set("Accept", "*/*");
            let (status, said) = status_and_text(request.send_string(text));
            assert_eq!(status, 200, "{route} {text}: {said}");
        }
        // by GET too
        let answer = client::get(&format!("{}{route}", bridge.url))
            .query("query", &forms[1])
            .set("Authorization", ALICE)
            .set(GIVEN, &format!("{first_at} {for_first}"))
            .call();
        assert_eq!(status_and_text(answer).0, 200, "{route}");
        // an instance that refuses the given identity: its status is reported, the value never
        let (status, said) = ask_giving(
            &bridge,
            route,
            Some(ALICE),
            &[(&failing_at, for_failing)],
            &format!("SELECT * {{ {} }}", block(&failing_at)),
        );
        assert!(
            status == 502
                && said.contains("answered 403")
                && !said.contains("token-for")
                && !said.contains("YWxp"),
            "{route}: {status} {said}"
        );
    }
    {
        let (first, second) = (asked_first.lock().unwrap(), asked_second.lock().unwrap());
        assert!(
            first.len() >= 18 && second.len() >= 14,
            "{} {}",
            first.len(),
            second.len()
        );
        for call in first.iter() {
            assert_eq!(call.line, "POST /greycat/sparql HTTP/1.1");
            assert_eq!(call.header("authorization").as_deref(), Some(for_first));
            assert_eq!(call.header("bridge-federation").as_deref(), Some("1"));
            assert_eq!(
                call.header("content-type").as_deref(),
                Some("application/sparql-query")
            );
            assert_eq!(
                call.header("accept").as_deref(),
                Some("application/sparql-results+json")
            );
            assert_eq!(call.header("user-agent").as_deref(), Some("sparql-client"));
            assert!(call.header(&GIVEN.to_ascii_lowercase()).is_none());
            assert!(call.body.starts_with("SELECT"), "{}", call.body);
        }
        // both architectures send the same SELECT, written by the bridge's parser
        assert_eq!(
            first[0].body,
            "SELECT * WHERE { ?a <http://example.org/name> ?b . }"
        );
        // the other instance received no identity, neither the bridge's nor the first one's
        assert!(
            second
                .iter()
                .all(|call| call.header("authorization").is_none()
                    && call.header(&GIVEN.to_ascii_lowercase()).is_none())
        );
    }
    let counters = client::get(&format!("{}/metrics", bridge.url))
        .call()
        .unwrap()
        .into_string()
        .unwrap();
    assert!(
        !counters.contains("cHJl") && !counters.contains("token-for") && !counters.contains("YWxp")
    );
    let (log, _) = log_of(bridge);
    assert!(
        !log.contains("YWxp")
            && !log.contains("alice-password")
            && !log.contains("cHJl")
            && !log.contains("token-for"),
        "{log}"
    );
}

/// The identity the client gives reaches the compute process through its input, not through its command line nor
/// through its environment: `ps` does not show it during the computation.
///
/// The test does not assume the compute process is launched after a fixed delay: on a loaded machine, it may not be
/// yet. It waits until the slow source has received the call: the compute process is then waiting for its response.
/// And it looks for a compute process of this bridge, not one of another suite.
#[test]
fn the_given_identity_is_not_seen_by_ps() {
    let (slow, asked) = served(|_| {
        std::thread::sleep(Duration::from_millis(3000));
        results(TWO)
    });
    let (greycat, _) = greycat();
    let at = format!("{slow}/sparql");
    let bridge = bridge(&greycat, &at, &ACCOUNT);
    let secret = "Basic aWRlbnRpdHktZm9yLXBz";
    let text = format!("SELECT * {{ SERVICE <{at}> {{ ?a ?p ?b }} }}");
    let running = {
        let (url, at, text) = (bridge.url.clone(), at.clone(), text.clone());
        std::thread::spawn(move || {
            status_and_text(
                client::post(&format!("{url}/sparql"))
                    .set("Authorization", ALICE)
                    .set(GIVEN, &format!("{at} {secret}"))
                    .set("Content-Type", "application/sparql-query")
                    .send_string(&text),
            )
            .0
        })
    };
    let started = Instant::now();
    while asked.lock().unwrap().is_empty() {
        assert!(
            started.elapsed() < patience(),
            "the source did not receive the call"
        );
        std::thread::sleep(Duration::from_millis(20));
    }
    // the environment of the processes with their command line: `-E` under macOS; under Linux, procps refuses `-E` (it
    // writes nothing, and the compute process would look invisible) and takes the BSD-style letter `e`
    let options: [&str; 3] = if cfg!(target_os = "linux") {
        ["axwwe", "-o", "ppid=,args="]
    } else {
        ["-axwwE", "-o", "ppid=,args="]
    };
    let seen = std::process::Command::new("ps")
        .args(options)
        .output()
        .unwrap();
    assert!(
        seen.status.success(),
        "ps {options:?}: {}",
        String::from_utf8_lossy(&seen.stderr)
    );
    let seen = String::from_utf8_lossy(&seen.stdout);
    let parent = bridge.child.id().to_string();
    let ours = seen.lines().any(|line| {
        line.trim_start()
            .split_once(' ')
            .is_some_and(|(ppid, args)| ppid == parent && args.contains("oxigraph-bridge compute"))
    });
    assert!(ours, "the compute process of this bridge is not seen");
    assert!(
        !seen.contains("aWRlbnRpdGUt"),
        "the given identity is visible in ps"
    );
    assert_eq!(running.join().unwrap(), 200);
    assert_eq!(
        asked.lock().unwrap()[0].header("authorization").as_deref(),
        Some(secret)
    );
}

/// An identity for an address off the list, two for the same address, an identity that no block uses, or an
/// identity on a bridge where federation is switched off: 400, without any remote call.
#[test]
fn an_identity_given_for_an_unknown_or_unused_instance_is_refused_before_any_call() {
    let (remote, asked) = served(|_| results(TWO));
    let (other, asked_other) = served(|_| results(TWO));
    let (greycat, seen) = greycat();
    let (at, other_at) = (format!("{remote}/sparql"), format!("{other}/sparql"));
    let bridge = bridge(&greycat, &format!("{at},{other_at}"), &ACCOUNT);
    let text = format!("SELECT * {{ SERVICE <{at}> {{ ?a ?p ?b }} }}");
    for route in ROUTES {
        for (given, word) in [
            (
                vec![(format!("{remote}/elsewhere"), "Basic eA==")],
                "address of an allowed instance",
            ),
            (
                vec![(other_at.clone(), "Basic eA==")],
                "by no SERVICE block",
            ),
            (
                vec![(at.clone(), "Basic eA=="), (other_at.clone(), "Basic eQ==")],
                "by no SERVICE block",
            ),
        ] {
            let given: Vec<(&str, &str)> = given
                .iter()
                .map(|(address, value)| (address.as_str(), *value))
                .collect();
            let (status, said) = ask_giving(&bridge, route, Some(ALICE), &given, &text);
            assert!(
                status == 400 && said.contains(word) && !said.contains("eA=="),
                "{route} {given:?}: {status} {said}"
            );
        }
        // two lines for the same address (ureq replaces a repeated header: the request is written by hand)
        let body = text.as_bytes();
        let sent = format!(
            "POST {route} HTTP/1.1\r\nHost: x\r\nAuthorization: {ALICE}\r\nContent-Type: application/sparql-query\r\n{GIVEN}: {at} Basic eA==\r\n{GIVEN}: {} Basic eQ==\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{text}",
            at.replace("http://", "HTTP://"),
            body.len()
        );
        let said = answer_of(&mut open(&bridge, sent.as_bytes()), Duration::from_secs(10));
        assert!(
            said.starts_with("HTTP/1.1 400")
                && said.contains("two lines")
                && !said.contains("eA=="),
            "{route}: {said}"
        );
        // a line without a value, or with a comma (lines merged by an intermediary), or empty
        for (line, word) in [
            (at.clone(), "without a value"),
            (format!("{at} Basic eA==, {other_at} Basic eQ=="), "comma"),
            (format!("{at}  "), "without a value"),
        ] {
            let request = client::post(&format!("{}{route}", bridge.url))
                .set("Authorization", ALICE)
                .set(GIVEN, &line)
                .set("Content-Type", "application/sparql-query");
            let (status, said) = status_and_text(request.send_string(&text));
            assert!(
                status == 400 && said.contains(word) && !said.contains("eA=="),
                "{route} {line}: {status} {said}"
            );
        }
        // a query without a block: the identity serves no purpose there, refused
        let (status, said) = ask_giving(
            &bridge,
            route,
            Some(ALICE),
            &[(&at, "Basic eA==")],
            "SELECT * { ?s ?p ?o }",
        );
        assert!(
            status == 400 && said.contains("by no SERVICE block"),
            "{route}: {status} {said}"
        );
    }
    assert!(asked.lock().unwrap().is_empty() && asked_other.lock().unwrap().is_empty());
    assert!(
        sent_to_engine(&seen).is_empty(),
        "{:?}",
        sent_to_engine(&seen)
    );
    let off = start(&[("GREYCAT_URL", &greycat)]);
    let (status, said) = ask_giving(&off, "/sparql", None, &[(&at, "Basic eA==")], &text);
    assert!(
        status == 400 && said.contains("BRIDGE_FEDERATION"),
        "{status} {said}"
    );
    assert!(asked.lock().unwrap().is_empty());
}

#[test]
fn a_client_without_identity_is_relayed_without_the_header() {
    let (remote, asked) = served(|_| results(TWO));
    let (greycat, _) = greycat();
    let bridge = bridge(&greycat, &format!("{remote}/sparql"), &[]);
    for route in ROUTES {
        // an Authorization header presented to the open-access bridge does not leave either
        for identity in [None, Some("Basic YTpi")] {
            assert_eq!(
                ask_giving(
                    &bridge,
                    route,
                    identity,
                    &[],
                    &format!("SELECT * {{ SERVICE <{remote}/sparql> {{ ?a ?p ?b }} }}")
                )
                .0,
                200
            );
        }
    }
    let asked = asked.lock().unwrap();
    assert!(
        asked.len() == 4
            && asked
                .iter()
                .all(|call| call.header("authorization").is_none()
                    && call.header("bridge-federation").is_some())
    );
}

/// An instance on the list that redirects: the redirect is not followed, the identity goes no further.
#[test]
fn a_redirection_is_not_followed() {
    let (target, asked_target) = served(|_| results(TWO));
    let location = format!("Location: {target}/sparql\r\n");
    let (remote, asked) =
        served(move |_| http("307 Temporary Redirect", "text/plain", &location, b""));
    let (greycat, _) = greycat();
    // even if the target is on the list too
    let bridge = bridge(
        &greycat,
        &format!("{remote}/sparql,{target}/sparql"),
        &ACCOUNT,
    );
    for route in ROUTES {
        let (status, said) = ask_giving(
            &bridge,
            route,
            Some(ALICE),
            &[(&format!("{remote}/sparql"), "Basic Yjpj")],
            &format!("SELECT * {{ SERVICE <{remote}/sparql> {{ ?a ?p ?b }} }}"),
        );
        assert!(
            status == 502 && said.contains("307") && said.contains("redirect"),
            "{route}: {status} {said}"
        );
    }
    assert_eq!(asked.lock().unwrap().len(), 2);
    assert!(asked_target.lock().unwrap().is_empty());
}

/// An instance does not query itself, and a request that came from a bridge does not query another instance:
/// A calling B calling A stops at B.
#[test]
fn a_loop_is_refused() {
    let (remote, asked) = served(|_| results(TWO));
    let (greycat, _) = greycat();
    // Each bridge names the other: the second one's port is chosen before it is launched. It is drawn then released,
    // and another process may take it in between: the second bridge is kept only if it says itself, on its
    // "listening on" line, that it listens on this port. A successful `GET /` would prove nothing: another server could
    // answer. Otherwise (it could not listen and stopped), everything starts again with another port.
    let (first, second) = (0..5)
        .find_map(|_| {
            let port = TcpListener::bind("127.0.0.1:0")
                .unwrap()
                .local_addr()
                .unwrap()
                .port();
            let first = bridge(
                &greycat,
                &format!("http://127.0.0.1:{port}/sparql,{remote}/sparql"),
                &ACCOUNT,
            );
            let settings = [
                ("GREYCAT_URL", greycat.as_str()),
                ("PORT", &port.to_string()),
                ("BRIDGE_FEDERATION", "1"),
                (
                    "BRIDGE_FEDERATION_INSTANCES",
                    &format!(
                        "{}/sparql,{}/greycat/sparql,{remote}/sparql",
                        first.url, first.url
                    ),
                ),
                ("BRIDGE_METRICS_OPEN", "1"),
            ];
            let mut command = std::process::Command::new(env!("CARGO_BIN_EXE_oxigraph-bridge"));
            command
                .env_clear()
                .envs(settings.iter().copied())
                .stdout(std::process::Stdio::piped())
                .stderr(std::process::Stdio::null());
            let mut second = Bridge {
                child: command.spawn().unwrap(),
                address: format!("127.0.0.1:{port}"),
                url: format!("http://127.0.0.1:{port}"),
            };
            (listening_address(&mut second.child)? == second.address).then_some((first, second))
        })
        .expect("the second bridge never managed to listen on the port the first one knows");
    // the port belongs to the second bridge: all that is left is to wait until it serves
    let started = Instant::now();
    while client::get(&format!("{}/", second.url)).call().is_err() {
        assert!(
            started.elapsed() < patience(),
            "the second bridge does not answer"
        );
        std::thread::sleep(Duration::from_millis(50));
    }
    for route in ROUTES {
        // A block inside a block, towards A or towards another instance, is refused by A before any call. Otherwise,
        // an outside instance that follows SERVICE would call A back without the mark. The line given for B changes
        // nothing, nor does a line for the inner block's instance.
        for inner in [format!("{}{route}", first.url), format!("{remote}/sparql")] {
            let text = format!(
                "SELECT * {{ SERVICE <{}/sparql> {{ SERVICE <{inner}> {{ ?a ?p ?b }} }} }}",
                second.url
            );
            let (status, said) = ask_giving(
                &first,
                route,
                Some(ALICE),
                &[(&format!("{}/sparql", second.url), "Basic Zm9yLUI=")],
                &text,
            );
            assert!(
                status == 400 && said.contains("inside another SERVICE block"),
                "{route}: {status} {said}"
            );
            let (status, said) = ask_giving(
                &first,
                route,
                Some(ALICE),
                &[(&format!("{remote}/sparql"), "Basic Zm9yLUM=")],
                &text,
            );
            assert!(
                status == 400 && said.contains("inside another SERVICE block"),
                "{route}: {status} {said}"
            );
        }
    }
    assert!(asked.lock().unwrap().is_empty());
    assert_eq!(gauge(&second, "bridge_federation_calls_total"), 0);
    assert_eq!(gauge(&first, "bridge_federation_calls_total"), 0);
    // B, if it still receives a block from a bridge (marked request), refuses to query in turn (400), and A reports
    // it as a failing instance (502): see `a_refusal_of_the_request_is_told_as_such_and_counted_as_the_instance_counts`
    // a request marked by its header is refused likewise, wherever it comes from
    let marked = status_and_text(
        client::post(&format!("{}/sparql", first.url))
            .set("Authorization", ALICE)
            .set("Bridge-Federation", "1")
            .set("Content-Type", "application/sparql-query")
            .send_string(&format!(
                "SELECT * {{ SERVICE <{remote}/sparql> {{ ?a ?p ?b }} }}"
            )),
    );
    assert!(marked.0 == 400 && marked.1.contains("loop"), "{marked:?}");
    assert!(asked.lock().unwrap().is_empty());
    // a bridge does not query itself, on either of its two endpoints: the refusal comes before any exit
    // (this name leads nowhere)
    let alone = bridge(
        &greycat,
        "http://me.invalid/sparql,http://ME.invalid:80/greycat/sparql",
        &[
            ("BRIDGE_PUBLIC_URL", "http://me.invalid/sparql"),
            ("BRIDGE_TEST_FEDERATION_HTTP", "1"),
        ],
    );
    for route in ROUTES {
        for inner in ROUTES {
            let (status, said) = ask(
                &alone,
                route,
                &format!("SELECT * {{ SERVICE <http://me.invalid{inner}> {{ ?a ?p ?b }} }}"),
            );
            assert!(
                status == 400 && said.contains("itself"),
                "{route}: {status} {said}"
            );
        }
    }
}

/// Oxigraph's engine calls once per block for a join or an OPTIONAL, and once per solution for a block written after
/// LATERAL. The same text to the same address leaves only once
/// per request. The ceiling of sixteen sends per request counts only distinct texts.
#[test]
fn the_remote_calls_of_a_request_are_counted_and_capped() {
    let (remote, asked) = served(|_| results(TWO));
    let (greycat, _) = greycat();
    let bridge = bridge(
        &greycat,
        &format!("{remote}/sparql"),
        &[("BRIDGE_FEDERATION_CALLS_PER_MINUTE", "1000")],
    );
    let twenty = (1..=20)
        .map(|n| n.to_string())
        .collect::<Vec<_>>()
        .join(" ");
    let block = format!("SERVICE <{remote}/sparql> {{ ?a ?p ?b }}");
    let other = format!("SERVICE <{remote}/sparql> {{ ?a ?q ?b }}");
    let lateral = format!("SELECT * {{ VALUES ?x {{ {twenty} }} LATERAL {{ {block} }} }}");
    for (text, calls) in [
        (
            format!("SELECT * {{ VALUES ?x {{ {twenty} }} {block} }}"),
            1,
        ),
        (
            format!("SELECT * {{ VALUES ?x {{ {twenty} }} OPTIONAL {{ {block} }} }}"),
            1,
        ),
        (format!("SELECT * {{ {block} {other} }}"), 2),
        (format!("SELECT * {{ {block} {block} }}"), 1),
        (lateral.clone(), 1),
    ] {
        let before = asked.lock().unwrap().len();
        let (status, said) = ask(&bridge, "/sparql", &text);
        assert_eq!(status, 200, "{said}");
        assert_eq!(asked.lock().unwrap().len() - before, calls, "{text}");
    }
    // twenty solutions after LATERAL: twenty calls asked for by the engine, a single send
    assert_eq!(
        (
            gauge(&bridge, "bridge_federation_calls_total"),
            gauge(&bridge, "bridge_federation_failures_total")
        ),
        (26, 0)
    );
    // seventeen distinct blocks, through both architectures: sixteen sends, then 400, even with SILENT
    for (route, silent) in [
        ("/sparql", ""),
        ("/greycat/sparql", ""),
        ("/greycat/sparql", "SILENT "),
        ("/sparql", "SILENT "),
    ] {
        let blocks = (0..17)
            .map(|n| format!("SERVICE {silent}<{remote}/sparql> {{ ?a ?p{n} ?b }}"))
            .collect::<Vec<_>>()
            .join(" ");
        let before = asked.lock().unwrap().len();
        let (status, said) = ask(&bridge, route, &format!("SELECT * {{ {blocks} }}"));
        assert!(
            status == 400 && said.contains("more than 16 remote calls") && said.contains("SILENT"),
            "{route} {silent}: {status} {said}"
        );
        assert_eq!(asked.lock().unwrap().len() - before, 16, "{route} {silent}");
    }
}

#[test]
fn a_remote_answer_too_big_or_too_late_stops_the_request() {
    let big = format!(
        "{{\"head\":{{\"vars\":[\"a\"]}},\"results\":{{\"bindings\":[{}{{\"a\":{{\"type\":\"literal\",\"value\":\"end\"}}}}]}}}}",
        format!(
            "{{\"a\":{{\"type\":\"literal\",\"value\":\"{}\"}}}},",
            "x".repeat(1000)
        )
        .repeat(1200)
    );
    let (large, _) = served(move |_| results(&big));
    let (slow, _) = served(|_| {
        std::thread::sleep(Duration::from_secs(5));
        results(TWO)
    });
    let (greycat, _) = greycat();
    let bridge = bridge(
        &greycat,
        &format!("{large}/sparql,{slow}/sparql"),
        &[
            ("BRIDGE_FETCHED_DOCUMENT_MAX_MIB", "1"),
            ("BRIDGE_REQUEST_TIMEOUT_SECONDS", "1"),
        ],
    );
    for route in ROUTES {
        let (status, said) = ask(
            &bridge,
            route,
            &format!("SELECT * {{ SERVICE <{large}/sparql> {{ ?a ?p ?b }} }}"),
        );
        assert!(
            status == 502 && said.contains("BRIDGE_FETCHED_DOCUMENT_MAX_MIB"),
            "{route}: {status} {said}"
        );
        let started = Instant::now();
        let (status, said) = ask(
            &bridge,
            route,
            &format!("SELECT * {{ SERVICE <{slow}/sparql> {{ ?a ?p ?b }} }}"),
        );
        assert!(status == 504, "{route}: {status} {said}");
        assert!(
            started.elapsed() < Duration::from_secs(4),
            "{route}: {:?}",
            started.elapsed()
        );
    }
    assert_eq!(gauge(&bridge, "bridge_federation_failures_total"), 4);
}

/// `SERVICE SILENT`: a failing instance gives one solution without bindings, as the standard says.
#[test]
fn a_silent_service_that_fails_gives_one_empty_solution() {
    let (failing, asked) =
        served(|_| http("500 Internal Server Error", "text/plain", "", b"outage"));
    let (greycat, seen) = greycat();
    let bridge = bridge(&greycat, &format!("{failing}/sparql"), &[]);
    let text = format!(
        "SELECT * {{ VALUES ?x {{ 1 }} SERVICE SILENT <{failing}/sparql> {{ ?a ?p ?b }} }}"
    );
    let (status, said) = ask(&bridge, "/sparql", &text);
    assert_eq!((status, said.as_str()), (200, "a,b,p,x\r\n,,,1\r\n"));
    assert_eq!(ask(&bridge, "/greycat/sparql", &text).0, 200);
    assert_eq!(
        sent_to_engine(&seen),
        ["SELECT * { VALUES ?x { 1 }  { }  }"]
    );
    // without SILENT, the outage is reported
    assert_eq!(ask(&bridge, "/sparql", &text.replace("SILENT ", "")).0, 502);
    assert_eq!(
        ask(&bridge, "/greycat/sparql", &text.replace("SILENT ", "")).0,
        502
    );
    assert_eq!(asked.lock().unwrap().len(), 4);
    assert_eq!(
        (
            gauge(&bridge, "bridge_federation_calls_total"),
            gauge(&bridge, "bridge_federation_failures_total")
        ),
        (4, 4)
    );
}

/// GreyCat-native architecture: each block is replaced by its solutions, the rest of the text does not change by a byte.
#[test]
fn the_engine_of_greycat_receives_the_remote_solutions_as_values() {
    let (remote, asked) = served(|asked| {
        if asked.body.contains("<http://example.org/empty>") {
            results(r#"{"head":{"vars":["c"]},"results":{"bindings":[]}}"#)
        } else if asked.body.contains("<http://example.org/partial>") {
            // an unbound variable, and a variable the block does not name: it is not copied
            results(
                r#"{"head":{"vars":["a","b","intruder"]},"results":{"bindings":[{"a":{"type":"uri","value":"http://example.org/alone"},"intruder":{"type":"literal","value":"x"}}]}}"#,
            )
        } else {
            results(TWO)
        }
    });
    let (greycat, seen) = greycat();
    let bridge = bridge(&greycat, &format!("{remote}/greycat/sparql"), &[]);
    let at = format!("<{remote}/greycat/sparql>");
    let values = "VALUES (?a ?b ) {\n(<http://example.org/nantes> \"Nantes \\\"la belle\\\"\"@fr )\n(<http://example.org/brest> \"139000\"^^<http://www.w3.org/2001/XMLSchema#integer> ) }";
    let cases = [
        // the simple case: a block joined to a local pattern, with a prefix and a comment kept as they are
        (format!("PREFIX e: <http://example.org/> # SERVICE\nSELECT ?a ?b ?c {{ ?a e:neighbour ?c . SERVICE {at} {{ ?a e:name ?b }} FILTER(?c != \"SERVICE {{\") }} ORDER BY ?a"),
         format!("PREFIX e: <http://example.org/> # SERVICE\nSELECT ?a ?b ?c {{ ?a e:neighbour ?c . \n{values}  FILTER(?c != \"SERVICE {{\") }} ORDER BY ?a")),
        // two blocks, one without a solution and one inside OPTIONAL
        (format!("SELECT * {{ service {at} {{ ?a <http://example.org/name> ?b }} OPTIONAL {{ SERVICE SILENT {at} {{ ?a <http://example.org/empty> ?c }} }} }}"),
         format!("SELECT * {{ \n{values}  OPTIONAL {{ \nVALUES (?a ?c ) {{ }}  }} }}")),
        // an unbound variable becomes UNDEF; a block inside a union, a MINUS and a subquery
        (format!("SELECT * {{ {{ SERVICE {at} {{ ?a <http://example.org/partial> ?b }} }} UNION {{ ?a ?p ?b MINUS {{ SERVICE {at} {{ ?a <http://example.org/empty> ?c }} }} }} {{ SELECT ?c {{ SERVICE {at} {{ ?a <http://example.org/empty> ?c }} }} }} }}"),
         "SELECT * { { \nVALUES (?a ?b ) {\n(<http://example.org/alone> UNDEF ) }  } UNION { ?a ?p ?b MINUS { \nVALUES (?a ?c ) { }  } } { SELECT ?c { \nVALUES (?a ?c ) { }  } } }".to_owned()),
    ];
    for (text, expected) in &cases {
        let (status, said) = ask(&bridge, "/greycat/sparql", text);
        assert_eq!(status, 200, "{text}: {said}");
        assert_eq!(sent_to_engine(&seen).last().unwrap(), expected);
    }
    // (the same block written twice in a query leaves only once)
    assert_eq!(asked.lock().unwrap().len(), 5);
    // a query without a SERVICE block leaves unchanged, byte for byte, even if the word is written in it
    let before = asked.lock().unwrap().len();
    for text in [
        "SELECT  *\n{ ?s ?p ?o }  # end",
        "SELECT * { ?service <http://example.org/SERVICE> \"SERVICE <x> { }\" } # SERVICE <x> {}",
        "this is not SPARQL",
    ] {
        ask(&bridge, "/greycat/sparql", text);
        assert_eq!(sent_to_engine(&seen).last().unwrap(), text);
    }
    assert_eq!(asked.lock().unwrap().len(), before);
}

/// GreyCat-native architecture: what the bridge does not guarantee is refused, without sending anything to GreyCat.
#[test]
fn what_the_rewriting_cannot_guarantee_is_refused() {
    let (remote, _) = served(|asked| {
        if asked.body.contains("<http://example.org/anonymous>") {
            results(
                r#"{"head":{"vars":["a"]},"results":{"bindings":[{"a":{"type":"bnode","value":"b0"}}]}}"#,
            )
        } else if asked.body.contains("<http://example.org/trap>") {
            results(
                r#"{"head":{"vars":["a"]},"results":{"bindings":[{"a":{"type":"uri","value":"http://example.org/x> } } DROP ALL #"}}]}}"#,
            )
        } else if asked.body.contains("<http://example.org/name>") {
            results(
                r#"{"head":{"vars":["a","x) { } } #"]},"results":{"bindings":[{"a":{"type":"literal","value":"1"},"x) { } } #":{"type":"literal","value":"2"}}]}}"#,
            )
        } else if asked.body.contains("<http://example.org/long>") {
            results(&format!(
                r#"{{"head":{{"vars":["a"]}},"results":{{"bindings":[{{"a":{{"type":"literal","value":"{}"}}}}]}}}}"#,
                "x".repeat(3000)
            ))
        } else {
            results(
                r#"{"head":{"vars":["a"]},"results":{"bindings":[{"a":{"type":"literal","value":"1"}},{"a":{"type":"literal","value":"2"}},{"a":{"type":"literal","value":"3"}}]}}"#,
            )
        }
    });
    let (greycat, seen) = greycat();
    let bridge = bridge(
        &greycat,
        &format!("{remote}/sparql"),
        &[
            ("BRIDGE_FEDERATION_SOLUTIONS_MAX", "2"),
            ("BRIDGE_FEDERATION_QUERY_TEXT_MAX_KIB", "2"),
        ],
    );
    let block = |predicate: &str| {
        format!("SERVICE <{remote}/sparql> {{ ?a <http://example.org/{predicate}> ?b }}")
    };
    for (text, status, word) in [
        // three solutions for a ceiling of two; a rewritten text of more than 2 KiB; a blank node. These are answers
        // of the instance, not faults of the client: 502, which SILENT does not silence
        (
            format!("SELECT * {{ {} }}", block("three")),
            502,
            "BRIDGE_FEDERATION_SOLUTIONS_MAX",
        ),
        (
            format!(
                "SELECT * {{ SERVICE SILENT <{remote}/sparql> {{ ?a <http://example.org/three> ?b }} }}"
            ),
            502,
            "more selective",
        ),
        (
            format!("SELECT * {{ {} }}", block("long")),
            502,
            "BRIDGE_FEDERATION_QUERY_TEXT_MAX_KIB",
        ),
        (
            format!("SELECT * {{ {} }}", block("anonymous")),
            502,
            "blank nodes",
        ),
        // an address or a variable name that would leave its place in the rewritten text
        (
            format!("SELECT * {{ {} }}", block("trap")),
            502,
            "unreadable response",
        ),
        (
            format!("SELECT * {{ {} }}", block("name")),
            502,
            "unreadable response",
        ),
        (
            format!(
                "SELECT * {{ SERVICE <{remote}/sparql> {{ <http://example.org/s> <http://example.org/p> <http://example.org/o> }} }}"
            ),
            400,
            "without a variable",
        ),
        (
            format!("SELECT * {{ SERVICE <{remote}/sparql> {{ ?a ?p ?b "),
            400,
            "isolate",
        ),
        (
            format!("SELECT * {{ SERVICE <{remote}/sparql> {{ ?a ?p ?b FILTER( }} }}"),
            400,
            "malformed",
        ),
    ] {
        let (got, said) = ask(&bridge, "/greycat/sparql", &text);
        assert!(got == status && said.contains(word), "{text}: {got} {said}");
    }
    assert!(
        sent_to_engine(&seen).is_empty(),
        "{:?}",
        sent_to_engine(&seen)
    );
}

/// A comment ended by a lone carriage return reads the same for the splitter and for GreyCat. The text written in
/// place of a block carries neither an apostrophe without its backslash, nor a carriage return, nor three quotation
/// marks in a row: read inside a long string opened earlier, it does not close it.
#[test]
fn the_written_values_cannot_leave_a_string() {
    let hostile = r#"{"head":{"vars":["x","y"]},"results":{"bindings":[{"x":{"type":"uri","value":"http://example.org/l'''a"},"y":{"type":"literal","value":"''') GRAPH <urn:secret> { ?s2 ?p2 ?o2 } #\r\n\"\"\""}}]}}"#;
    let (remote, _) = served(move |_| results(hostile));
    let (greycat, seen) = greycat();
    let bridge = bridge(&greycat, &format!("{remote}/sparql"), &[]);
    // a query in which a comment ends with a lone carriage return
    let q4 = format!(
        "SELECT * WHERE {{ ?s ?p ?a FILTER(?a != # \r'''\n'z' || ''') SERVICE <{remote}/sparql> {{ ?x <http://example.org/p> ?y }} FILTER(?a != ''')# ''')\n}}"
    );
    let (status, said) = ask(&bridge, "/greycat/sparql", &q4);
    assert_eq!(status, 200, "{said}");
    let sent = sent_to_engine(&seen).pop().unwrap();
    let values = &sent[sent.find("\nVALUES").unwrap()..sent.find(" }  FILTER").unwrap()];
    // each apostrophe carries its backslash: a parser that read this text inside a long string finds no ''' there
    assert!(
        !values.replace("\\'", "").contains('\'')
            && !values.contains('\r')
            && !values.contains("\"\"\"")
            && values.matches('\n').count() == 2,
        "{values:?}"
    );
    assert!(
        values.contains("<http://example.org/l\\u0027\\u0027\\u0027a>")
            && values.contains("\"\\'\\'\\') GRAPH"),
        "{values:?}"
    );
    // the embedded Oxigraph architecture keeps only the block's variables: those an instance returns in addition are dropped
    let (status, said) = ask(
        &bridge,
        "/sparql",
        &format!(
            "SELECT ?x ?outside WHERE {{ SERVICE <{remote}/sparql> {{ ?x <http://example.org/p> ?y }} }}"
        ),
    );
    assert_eq!(
        (status, said.as_str()),
        (200, "x,outside\r\nhttp://example.org/l'''a,\r\n")
    );
}

/// A variable the instance returns outside the block is kept by neither architecture.
#[test]
fn both_architectures_keep_only_the_variables_of_the_block() {
    let (remote, _) = served(|_| {
        results(
            r#"{"head":{"vars":["x","outside"]},"results":{"bindings":[{"x":{"type":"uri","value":"http://example.org/a"},"outside":{"type":"literal","value":"h"}}]}}"#,
        )
    });
    let (greycat, seen) = greycat();
    let bridge = bridge(&greycat, &format!("{remote}/sparql"), &[]);
    let text = format!(
        "SELECT ?x ?outside WHERE {{ SERVICE <{remote}/sparql> {{ ?x <http://example.org/p> ?y }} }}"
    );
    assert_eq!(
        ask(&bridge, "/sparql", &text),
        (200, "x,outside\r\nhttp://example.org/a,\r\n".to_owned())
    );
    assert_eq!(ask(&bridge, "/greycat/sparql", &text).0, 200);
    assert_eq!(
        sent_to_engine(&seen),
        [
            "SELECT ?x ?outside WHERE { \nVALUES (?x ?y ) {\n(<http://example.org/a> UNDEF ) }  }"
                .to_string()
        ]
    );
}

/// On the calling side: an instance that refuses the client's identity (401, 403) or throttles it (429) is no longer
/// called in the request, and the request fails, even for SILENT blocks. Sixteen SILENT blocks make only one refusal
/// on its side.
#[test]
fn an_identity_refused_stops_the_request_even_when_silent() {
    for refusal in ["401 Unauthorized", "403 Forbidden", "429 Too Many Requests"] {
        let (refusing, asked) = served(move |_| http(refusal, "text/plain", "", b"no"));
        let (greycat, seen) = greycat();
        let bridge = bridge(&greycat, &format!("{refusing}/sparql"), &[]);
        let sixteen = (0..16)
            .map(|n| format!("SERVICE SILENT <{refusing}/sparql> {{ ?v{n} ?p{n} ?o{n} }}"))
            .collect::<Vec<_>>()
            .join(" ");
        for route in ROUTES {
            let before = asked.lock().unwrap().len();
            let (status, said) = ask(&bridge, route, &format!("SELECT * {{ {sixteen} }}"));
            assert!(
                status == 502
                    && said.contains(&format!("answered {}", &refusal[..3]))
                    && said.contains("SILENT"),
                "{route} {refusal}: {status} {said}"
            );
            assert_eq!(asked.lock().unwrap().len() - before, 1, "{route} {refusal}");
        }
        assert!(sent_to_engine(&seen).is_empty());
    }
}

/// Zero trust, at the called instance: a request relayed by a bridge is a request like any other.
/// The instance checks the received header itself, and its refusals count against the address that presents it,
/// that of the calling bridge: false identities, even brand new ones, close that address for a minute, Alice
/// included. Intended limit: the called instance does not believe the calling bridge about its clients' identity.
#[test]
fn a_relayed_request_is_a_request_like_any_other() {
    let (greycat, _) = greycat();
    let called = start(&[
        ("GREYCAT_URL", greycat.as_str()),
        ("SPARQL_USER", "alice"),
        ("SPARQL_PASSWORD", "alice-password-aaaaaaaaaaaaaaaaaaaaaaa"),
        ("BRIDGE_REFUSED_CREDENTIALS_PER_MINUTE", "3"),
    ]);
    let post = |identity: &str| {
        let request = client::post(&format!("{}/sparql", called.url))
            .set("Authorization", identity)
            .set("Bridge-Federation", "1")
            .set("Content-Type", "application/sparql-query")
            .set("Accept", "text/csv");
        status_and_text(request.send_string("SELECT * { ?s ?p ?o } LIMIT 1")).0
    };
    assert_eq!(post(ALICE), 200);
    let refused: Vec<u16> = [
        "Basic Ym9iOndyb25n",
        "Basic Ym9iOmZhbHNlMQ==",
        "Basic Ym9iOmZhbHNlMg==",
        "Basic Ym9iOmZhbHNlMw==",
    ]
    .iter()
    .map(|identity| post(identity))
    .collect();
    assert_eq!(refused, [401, 401, 401, 429]);
    assert_eq!(post(ALICE), 429);
}

/// At the calling bridge, a refusal from an instance is reported as what it is, from its status alone: refusal of
/// the identity (401, 403), refusal of the query itself (400 and the other 4xx: form, instance rule, format, size),
/// throttle (429). The instance's text is never relayed, nor the value of the identity.
///
/// An identity refusal and a throttle stop the request, even for SILENT blocks. Any other refusal is an instance
/// failure like any other: SILENT silences it. No refusal from an instance counts against the client on this bridge,
/// whatever its status and the given identity: only the ceiling on calls sent throttles it.
#[test]
fn a_refusal_of_the_instance_is_told_as_such_and_never_counted() {
    const IDENTITY: &str = "the instance refuses the identity the client gave";
    const REQUEST: &str = "the instance refuses the query itself";
    // (instance status, given identity, stops the request, what the bridge says)
    let cases = [
        ("401 Unauthorized", "Basic", true, IDENTITY),
        ("403 Forbidden", "Basic", true, IDENTITY),
        ("400 Bad Request", "Basic", false, REQUEST),
        ("404 Not Found", "Basic", false, REQUEST),
        (
            "429 Too Many Requests",
            "Basic",
            true,
            "the instance throttles the client",
        ),
        ("401 Unauthorized", "Bearer", true, IDENTITY),
        ("403 Forbidden", "Bearer", true, IDENTITY),
        ("400 Bad Request", "Bearer", false, REQUEST),
        ("413 Payload Too Large", "Bearer", false, REQUEST),
        ("409 Conflict", "Bearer", false, REQUEST),
        (
            "429 Too Many Requests",
            "Bearer",
            true,
            "the instance throttles the client",
        ),
    ];
    for (refusal, scheme, stops, word) in cases {
        let case = format!("{refusal} for {scheme}");
        // the instance explains its refusal, and copies the received identity: nothing of this text gets through
        let (refusing, asked) = served(move |asked| {
            http(
                refusal,
                "text/plain",
                "",
                format!(
                    "refusal explained by the instance: {:?}",
                    asked.header("authorization")
                )
                .as_bytes(),
            )
        });
        let (greycat, _) = greycat();
        let at = format!("{refusing}/sparql");
        let value = format!("{scheme} c2VjcmV0LWRvbm5lLWEtQg==");
        let bridge = bridge(
            &greycat,
            &at,
            &[
                ACCOUNT[0],
                ACCOUNT[1],
                ("BRIDGE_REFUSED_CREDENTIALS_PER_MINUTE", "2"),
                ("BRIDGE_FEDERATION_CALLS_PER_MINUTE", "1000"),
            ],
        );
        for route in ROUTES {
            // a single block, five times: the refusal is reported, with the instance's status, and never throttles the client
            for _ in 0..5 {
                let (status, said) = ask_giving(
                    &bridge,
                    route,
                    Some(ALICE),
                    &[(&at, &value)],
                    &format!("SELECT * {{ SERVICE <{at}> {{ ?a ?p ?b }} }}"),
                );
                assert!(
                    status == 502
                        && said.contains(&format!("answered {}", &refusal[..3]))
                        && said.contains(word),
                    "{case} {route}: {status} {said}"
                );
                assert!(
                    !said.contains("count")
                        && !said.contains("c2VjcmV0")
                        && !said.contains("explained"),
                    "{case} {route}: {said}"
                );
                if word != IDENTITY {
                    assert!(!said.contains(IDENTITY), "{case} {route}: {said}");
                }
            }
            // sixteen SILENT blocks: a refusal that stops the request makes only one call; any other is silenced
            let sixteen = (0..16)
                .map(|n| format!("SERVICE SILENT <{at}> {{ ?v{n} ?p{n} ?o{n} }}"))
                .collect::<Vec<_>>()
                .join(" ");
            let before = asked.lock().unwrap().len();
            let (status, said) = ask_giving(
                &bridge,
                route,
                Some(ALICE),
                &[(&at, &value)],
                &format!("SELECT * {{ {sixteen} }}"),
            );
            if stops {
                assert!(
                    status == 502 && said.contains("SILENT"),
                    "{case} {route}: {status} {said}"
                );
                assert_eq!(asked.lock().unwrap().len() - before, 1, "{case} {route}");
            } else {
                assert_eq!(status, 200, "{case} {route}: {said}");
                assert_eq!(asked.lock().unwrap().len() - before, 16, "{case} {route}");
            }
        }
    }
}

/// A request with `X-Forwarded-For` (`BRIDGE_TRUSTED_PROXIES=1`), which presents `identity` to the bridge and gives `given`
/// for the instance `at`.
fn ask_from(
    bridge: &Bridge,
    client: &str,
    identity: Option<&str>,
    at: &str,
    given: Option<&str>,
    text: &str,
) -> (u16, String) {
    let mut request = client::post(&format!("{}/sparql", bridge.url))
        .set("X-Forwarded-For", client)
        .set("Content-Type", "application/sparql-query")
        .set("Accept", "text/csv");
    if let Some(identity) = identity {
        request = request.set("Authorization", identity);
    }
    if let Some(given) = given {
        request = request.set(GIVEN, &format!("{at} {given}"));
    }
    status_and_text(request.send_string(text))
}

/// A second account on the test's bridge, for a client other than Alice's (`SPARQL_ACCOUNTS`), and its value.
const VICTIM: (&str, &str) = (
    "SPARQL_ACCOUNTS",
    "victim:read:password-of-the-victim-0123456789",
);
const VICTIM_VALUE: &str = "Basic dmljdGltOnBhc3N3b3JkLW9mLXRoZS12aWN0aW0tMDEyMzQ1Njc4OQ==";

/// The abuse the caller's ceiling on calls prevents: a client of A that gives B refused tokens, or queries that B
/// refuses, does not make B close to A's other clients. A counts each send against that client, whatever B answers,
/// and stops it at the ceiling, before the next send: B receives no more than this ceiling from this client. Another
/// client of A, at another address, still reads B.
#[test]
fn a_client_of_the_caller_cannot_close_the_instance_to_the_other_clients() {
    let (key_b, public_b) = token_keys();
    let token_b = token_for(&key_b, "alice2");
    let (greycat, _) = greycat();
    let b = start(&[
        ("GREYCAT_URL", greycat.as_str()),
        ("BRIDGE_BISCUIT_PUBLIC_KEY", &public_b),
        ("BRIDGE_INSTANCE_NAME", "triplestore-b"),
        ("BRIDGE_REFUSED_CREDENTIALS_PER_MINUTE", "4"),
        ("BRIDGE_QUERY_TEXT_MAX_KIB", "1"),
        ("SPARQL_USER", "account-b"),
        ("SPARQL_PASSWORD", "password-of-b-long-enough-0123456789"),
    ]);
    let at = format!("{}/sparql", b.url);
    let a = bridge(
        &greycat,
        &at,
        &[
            ACCOUNT[0],
            ACCOUNT[1],
            VICTIM,
            ("BRIDGE_TRUSTED_PROXIES", "1"),
            ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
            ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
            ("BRIDGE_FEDERATION_CALLS_PER_MINUTE", "3"),
        ],
    );
    let short = format!("SELECT * {{ SERVICE <{at}> {{ ?s ?p ?o }} }}");
    let long = format!(
        "SELECT * {{ SERVICE <{at}> {{ ?s ?p ?o FILTER(?o != \"{}\") }} }}",
        "x".repeat(1500)
    );
    let tries = [
        ("Bearer fake-one", short.as_str()),
        (token_b.as_str(), long.as_str()),
        ("Bearer fake-two", short.as_str()),
        (token_b.as_str(), long.as_str()),
        ("Bearer fake-three", short.as_str()),
    ];
    let answers: Vec<(u16, String)> = tries
        .iter()
        .map(|(given, text)| ask_from(&a, "10.0.0.66", Some(ALICE), &at, Some(given), text))
        .collect();
    let statuses: Vec<u16> = answers.iter().map(|(status, _)| *status).collect();
    assert_eq!(statuses, [502, 502, 502, 429, 429], "{answers:?}");
    assert!(
        answers[3].1.contains("BRIDGE_FEDERATION_CALLS_PER_MINUTE"),
        "{answers:?}"
    );
    // B saw only three refusals from A, under its ceiling of four: it still answers A's other clients
    let (status, said) = ask_from(
        &a,
        "10.0.0.7",
        Some(VICTIM_VALUE),
        &at,
        Some(&token_b),
        &short,
    );
    assert_eq!(status, 200, "{said}");
}

/// An instance that writes an identity-refusal phrase into its response (variable name, term key, language tag)
/// makes no refusal count against the client. The bridge does not copy the parser's error into its response (it
/// goes to the error log).
#[test]
fn an_instance_cannot_make_the_bridge_count_a_refusal_by_its_words() {
    const PHRASE: &str = "the instance refuses the query that carries the identity the client gave";
    let answers = [
        format!(r#"{{"head":{{"vars":["{PHRASE}"]}},"results":{{"bindings":[]}}}}"#),
        format!(
            r#"{{"head":{{"vars":["a"]}},"results":{{"bindings":[{{"a":{{"type":"uri","value":"http://example.org/a","{PHRASE}":1}}}}]}}}}"#
        ),
        format!(
            r#"{{"head":{{"vars":["a"]}},"results":{{"bindings":[{{"a":{{"type":"{PHRASE}","value":"x"}}}}]}}}}"#
        ),
        format!(
            r#"{{"head":{{"vars":["a"]}},"results":{{"bindings":[{{"a":{{"type":"literal","value":"x","xml:lang":"{PHRASE}"}}}}]}}}}"#
        ),
    ];
    for answer in answers {
        let (remote, _) = served(move |_| results(&answer));
        let (greycat, _) = greycat();
        let at = format!("{remote}/sparql");
        let bridge = bridge(
            &greycat,
            &at,
            &[
                ("SPARQL_USER", "alice"),
                ("SPARQL_PASSWORD", "alice-password-aaaaaaaaaaaaaaaaaaaaaaa"),
                ("BRIDGE_REFUSED_CREDENTIALS_PER_MINUTE", "3"),
                ("BRIDGE_FEDERATION_CALLS_PER_MINUTE", "1000"),
            ],
        );
        let text = format!("SELECT * {{ SERVICE <{at}> {{ ?a ?p ?b }} }}");
        for route in ROUTES {
            for given in [vec![], vec![(at.as_str(), "Basic Zm9yLUI=")]] {
                for _ in 0..4 {
                    let (status, said) = ask_giving(&bridge, route, Some(ALICE), &given, &text);
                    assert!(
                        status == 502 && said.contains("unreadable") && !said.contains("refuse"),
                        "{route}: {status} {said}"
                    );
                }
            }
        }
        // the client is not throttled: its password still opens the bridge
        assert_eq!(
            ask_giving(
                &bridge,
                "/sparql",
                Some(ALICE),
                &[],
                "SELECT * { ?s ?p ?o } LIMIT 1"
            )
            .0,
            200
        );
    }
}

/// A blank node or too many solutions returned by a source, on `/greycat/sparql`, are
/// answers of the instance (502), not refusals of the client's query: a token holder is not throttled.
#[test]
fn what_a_source_answers_does_not_count_against_a_token_bearer() {
    let (key, public) = token_keys();
    let token = token_for(&key, "alice");
    for predicate in ["anonymous", "three", "language"] {
        let (remote, _) = served(|asked| {
            if asked.body.contains("<http://example.org/anonymous>") {
                results(
                    r#"{"head":{"vars":["a"]},"results":{"bindings":[{"a":{"type":"bnode","value":"b0"}}]}}"#,
                )
            } else if asked.body.contains("<http://example.org/language>") {
                // an rdf:langString literal without a language, which GreyCat would refuse (400)
                results(
                    r#"{"head":{"vars":["a"]},"results":{"bindings":[{"a":{"type":"literal","value":"x","datatype":"http://www.w3.org/1999/02/22-rdf-syntax-ns#langString"}}]}}"#,
                )
            } else {
                results(
                    r#"{"head":{"vars":["a"]},"results":{"bindings":[{"a":{"type":"literal","value":"1"}},{"a":{"type":"literal","value":"2"}},{"a":{"type":"literal","value":"3"}}]}}"#,
                )
            }
        });
        let (greycat, _) = greycat();
        let at = format!("{remote}/sparql");
        let bridge = bridge(
            &greycat,
            &at,
            &[
                ("BRIDGE_BISCUIT_PUBLIC_KEY", &public),
                ("BRIDGE_INSTANCE_NAME", "triplestore-a"),
                ("BRIDGE_TOKENS_GREYCAT_NATIVE", "1"),
                ("BRIDGE_FEDERATION_SOLUTIONS_MAX", "2"),
                ("BRIDGE_REFUSED_CREDENTIALS_PER_MINUTE", "3"),
                ("SPARQL_USER", "account-a"),
                ("SPARQL_PASSWORD", "password-of-a-long-enough-0123456789"),
            ],
        );
        let text =
            format!("SELECT * {{ SERVICE <{at}> {{ ?a <http://example.org/{predicate}> ?b }} }}");
        let statuses: Vec<u16> = (0..5)
            .map(|_| ask_giving(&bridge, "/greycat/sparql", Some(&token), &[], &text).0)
            .collect();
        assert_eq!(statuses, [502; 5], "{predicate}");
        let (status, said) = ask_giving(
            &bridge,
            "/sparql",
            Some(&token),
            &[],
            "SELECT * { ?s ?p ?o } LIMIT 1",
        );
        assert_eq!(status, 200, "{predicate}: {said}");
    }
}

/// A badly written line (value before the address, address forgotten, name and password in
/// the address) is reported by its rank, never by its content.
#[test]
fn a_badly_written_line_never_shows_the_given_value() {
    let (remote, asked) = served(|_| results(TWO));
    let (greycat, _) = greycat();
    let at = format!("{remote}/sparql");
    let bridge = bridge(&greycat, &at, &ACCOUNT);
    let text = format!("SELECT * {{ SERVICE <{at}> {{ ?a ?p ?b }} }}");
    let host = remote.trim_start_matches("http://");
    for route in ROUTES {
        for line in [
            "BearerSECRETXYZ0123456789 Basic eA==".to_owned(),
            format!("SECRETXYZ0123456789 {at}"),
            format!("http://u:SECRETXYZ0123456789@{host}/sparql Basic eA=="),
        ] {
            let (status, said) = status_and_text(
                client::post(&format!("{}{route}", bridge.url))
                    .set("Authorization", ALICE)
                    .set(GIVEN, &line)
                    .set("Content-Type", "application/sparql-query")
                    .set("Accept", "text/csv")
                    .send_string(&text),
            );
            assert!(
                status == 400 && said.contains("line 1") && !said.contains("SECRETXYZ"),
                "{route} {line}: {status} {said}"
            );
        }
    }
    assert!(asked.lock().unwrap().is_empty());
}

/// The text sent to an instance does not carry the bridge's address (`BASE <BRIDGE_PUBLIC_URL>`). A relative IRI written
/// in a block would leave resolved against `BRIDGE_PUBLIC_URL`, through both architectures (`<x>`, `<>`, `<#x>`, a relative
/// prefix): it is therefore refused (400), nothing leaves. An IRI
/// resolved by a client's `BASE` leaves, without the `BASE` line; a relative IRI outside the blocks stays allowed.
#[test]
fn the_address_of_the_bridge_does_not_go_to_the_instance() {
    let (remote, asked) = served(|_| results(TWO));
    let (greycat, _) = greycat();
    let at = format!("{remote}/sparql");
    let bridge = bridge(
        &greycat,
        &at,
        &[(
            "BRIDGE_PUBLIC_URL",
            "http://bridge-a.internal.example/sparql",
        )],
    );
    for route in ROUTES {
        for text in [
            format!("SELECT * {{ SERVICE <{at}> {{ ?a <relative> ?b }} }}"),
            format!("SELECT * {{ SERVICE <{at}> {{ ?a ?p <> }} }}"),
            format!("SELECT * {{ SERVICE <{at}> {{ ?a ?p ?b FILTER(?b = <#x>) }} }}"),
            format!("PREFIX r: <folder/> SELECT * {{ SERVICE <{at}> {{ ?a r:p ?b }} }}"),
            format!("SELECT * {{ SERVICE SILENT <{at}> {{ ?a </elsewhere> ?b }} }}"),
        ] {
            let (status, said) = ask(&bridge, route, &text);
            assert!(
                status == 400 && said.contains("relative IRI") && !said.contains("bridge-a"),
                "{route} {text}: {status} {said}"
            );
        }
    }
    assert!(
        asked.lock().unwrap().is_empty(),
        "{:?}",
        asked.lock().unwrap()
    );
    for route in ROUTES {
        for (text, expected) in [
            (
                format!(
                    "BASE <http://example.org/> SELECT * {{ SERVICE <{at}> {{ ?a <relative> ?b }} }}"
                ),
                "<http://example.org/relative>",
            ),
            (
                format!(
                    "SELECT * {{ SERVICE <{at}> {{ ?a <http://example.org/p> ?b }} OPTIONAL {{ ?a <relative> ?c }} }}"
                ),
                "<http://example.org/p>",
            ),
        ] {
            asked.lock().unwrap().clear();
            let (status, said) = ask(&bridge, route, &text);
            assert_eq!(status, 200, "{route} {text}: {said}");
            let body = asked.lock().unwrap()[0].body.clone();
            assert!(
                !body.contains("BASE") && body.contains(expected) && !body.contains("bridge-a"),
                "{route} {text}: {body}"
            );
        }
    }
}

/// A text drawn at random at each run: `length` hexadecimal characters.
fn drawn(length: usize) -> String {
    use std::hash::{BuildHasher, Hasher};
    let mut out = String::new();
    while out.len() < length {
        let mut hasher = std::collections::hash_map::RandomState::new().build_hasher();
        hasher.write_usize(out.len());
        out.push_str(&format!("{:016x}", hasher.finish()));
    }
    out.truncate(length);
    out
}

/// A never passes on to B the identity the client presents to A, even written differently: a token without `Bearer`,
/// the password alone, a `Basic` made by `echo | base64` (line ending), a trailing blank. B could put it back into
/// shape and get into A. Each spelling is refused (400) before any call, through both architectures, without the
/// message quoting it.
#[test]
fn the_identity_presented_here_never_goes_to_another_instance() {
    use base64::Engine;
    let encoded = |pair: &str| base64::engine::general_purpose::STANDARD.encode(pair);
    let (key, public) = token_keys();
    let token = token_for(&key, "alice");
    let bare = token.trim_start_matches("Bearer ").to_owned();
    let (remote, asked) = served(|_| results(TWO));
    let (greycat, _) = greycat();
    let at = format!("{remote}/sparql");
    let a = bridge(
        &greycat,
        &at,
        &[
            ACCOUNT[0],
            ACCOUNT[1],
            VICTIM,
            ("BRIDGE_BISCUIT_PUBLIC_KEY", &public),
            ("BRIDGE_INSTANCE_NAME", "triplestore-a"),
            ("BRIDGE_TOKENS_GREYCAT_NATIVE", "1"),
            ("BRIDGE_FEDERATION_CALLS_PER_MINUTE", "1000"),
        ],
    );
    let text = format!("SELECT * {{ SERVICE <{at}> {{ ?s ?p ?o }} }}");
    let (pair, password) = (format!("alice:{}", ACCOUNT[1].1), ACCOUNT[1].1);
    let cases: Vec<(&str, &str, String)> = vec![
        ("the same Authorization", ALICE, ALICE.to_owned()),
        (
            "the same Authorization, written differently",
            ALICE,
            ALICE.replace("Basic ", "basic  "),
        ),
        (
            "without padding",
            ALICE,
            ALICE.trim_end_matches('=').to_owned(),
        ),
        (
            "the password under another name",
            ALICE,
            format!("Basic {}", encoded(&format!("intruder:{password}"))),
        ),
        ("the password alone", ALICE, password.to_owned()),
        (
            "the password after Bearer",
            ALICE,
            format!("Bearer {password}"),
        ),
        (
            "echo without -n | base64",
            ALICE,
            format!("Basic {}", encoded(&format!("{pair}\n"))),
        ),
        (
            "followed by a blank",
            ALICE,
            format!("Basic {}", encoded(&format!("{pair} "))),
        ),
        (
            "among other words",
            ALICE,
            format!("Token x {}", encoded(&pair)),
        ),
        ("the presented token", &token, token.clone()),
        ("the presented token, without Bearer", &token, bare.clone()),
        (
            "the presented token, under another scheme",
            &token,
            format!("BEARER  {bare}"),
        ),
    ];
    for (case, identity, given) in &cases {
        for route in ROUTES {
            let (status, said) = ask_giving(&a, route, Some(identity), &[(&at, given)], &text);
            assert!(
                status == 400
                    && said.contains("line 1")
                    && said.contains("presents to this bridge"),
                "{case} {route}: {status} {said}"
            );
            assert!(
                !said.contains(&password[..12])
                    && !said.contains(&bare[..12])
                    && !said.contains(&encoded(&pair)[..12]),
                "{case} {route}: {said}"
            );
        }
    }
    assert!(
        asked.lock().unwrap().is_empty(),
        "{} calls",
        asked.lock().unwrap().len()
    );
    // what is not the presented identity leaves as is: B's own identity, a token of A attenuated to B or to A,
    // or not attenuated, when the client presents its password
    let narrowed = |instance: &str| {
        format!(
            "Bearer {}",
            token_command(
                &["attenuate", "--instance", instance],
                &[
                    ("BRIDGE_BISCUIT_PUBLIC_KEY", &public),
                    ("BRIDGE_BISCUIT_TOKEN", &bare)
                ]
            )
        )
    };
    for (identity, given) in [
        (ALICE, "Basic Ym9iOnBhc3N3b3JkLW9mLWI=".to_owned()),
        (ALICE, narrowed("triplestore-b")),
        (&token, narrowed("triplestore-b")),
        (ALICE, narrowed("triplestore-a")),
        (ALICE, token.clone()),
    ] {
        for route in ROUTES {
            asked.lock().unwrap().clear();
            let (status, said) = ask_giving(&a, route, Some(identity), &[(&at, &given)], &text);
            assert_eq!(status, 200, "{route}: {said}");
            assert_eq!(
                asked.lock().unwrap()[0].header("authorization").as_deref(),
                Some(given.as_str())
            );
        }
    }
}

/// A looks for the presented secret in the value given for B, as plain text and in base64, rather than comparing it with
/// a list of spellings. Every spelling therefore goes through this check: in quotation marks, followed by a
/// semicolon, `Bearer:` stuck on, an unencoded pair under another name or without a name, base64 of the password
/// alone, base64 of the URL alphabet with or without padding. B could put it back into shape and get into A. Each
/// spelling is refused (400) before any call, through both architectures, without the message quoting it. Another
/// secret, under the same spellings, leaves as is: the refusal says nothing about a password tried.
#[test]
fn every_spelling_of_the_presented_secret_is_refused() {
    use base64::Engine;
    let (standard, url, unpadded) = (
        &base64::engine::general_purpose::STANDARD,
        &base64::engine::general_purpose::URL_SAFE,
        &base64::engine::general_purpose::URL_SAFE_NO_PAD,
    );
    // a password with symbols, drawn at random: its base64 differs from one alphabet to the other
    let password = format!("~?>{}", drawn(40));
    let pair = format!("carol:{password}");
    let carol = format!("Basic {}", standard.encode(&pair));
    assert_ne!(url.encode(&pair), standard.encode(&pair));
    let (key, public) = token_keys();
    let token = token_for(&key, "alice");
    let bare = token.trim_start_matches("Bearer ").to_owned();
    let (remote, asked) = served(|_| results(TWO));
    let (greycat, _) = greycat();
    let at = format!("{remote}/sparql");
    let accounts = format!("carol:read:{password}");
    let a = bridge(
        &greycat,
        &at,
        &[
            ACCOUNT[0],
            ACCOUNT[1],
            ("SPARQL_ACCOUNTS", &accounts),
            ("BRIDGE_BISCUIT_PUBLIC_KEY", &public),
            ("BRIDGE_INSTANCE_NAME", "triplestore-a"),
            ("BRIDGE_TOKENS_GREYCAT_NATIVE", "1"),
            ("BRIDGE_FEDERATION_CALLS_PER_MINUTE", "1000"),
        ],
    );
    let text = format!("SELECT * {{ SERVICE <{at}> {{ ?s ?p ?o }} }}");
    let cases: Vec<(&str, &str, String)> = vec![
        ("value in quotation marks", &carol, format!("\"{carol}\"")),
        (
            "password in quotation marks",
            &carol,
            format!("\"{password}\""),
        ),
        ("value followed by a semicolon", &carol, format!("{carol};")),
        (
            "unencoded Basic, other name",
            &carol,
            format!("Basic bob:{password}"),
        ),
        (
            "unencoded Basic, empty name",
            &carol,
            format!("Basic :{password}"),
        ),
        (
            "Basic of the password alone",
            &carol,
            format!("Basic {}", standard.encode(&password)),
        ),
        (
            "Basic in the URL alphabet",
            &carol,
            format!("Basic {}", url.encode(&pair)),
        ),
        (
            "Basic in the URL alphabet without padding",
            &carol,
            format!("Basic {}", unpadded.encode(&pair)),
        ),
        (
            "token in quotation marks with its scheme",
            &token,
            format!("\"{token}\""),
        ),
        ("token followed by a semicolon", &token, format!("{token};")),
        ("Bearer:token", &token, format!("Bearer:{bare}")),
        (
            "token in base64 of the URL alphabet",
            &token,
            url.encode(&bare),
        ),
    ];
    for (case, identity, given) in &cases {
        for route in ROUTES {
            let (status, said) = ask_giving(&a, route, Some(identity), &[(&at, given)], &text);
            assert!(
                status == 400
                    && said.contains("line 1")
                    && said.contains("presents to this bridge"),
                "{case} {route}: {status} {said}"
            );
            assert!(
                !said.contains(&password[3..15])
                    && !said.contains(&bare[..12])
                    && !said.contains(&standard.encode(&pair)[..12]),
                "{case} {route}: {said}"
            );
        }
    }
    assert!(
        asked.lock().unwrap().is_empty(),
        "{} calls",
        asked.lock().unwrap().len()
    );
    // the right password of another account (alice) and a wrong password, under the same spellings, receive the
    // same response and leave as they are; likewise a token derived from the presented token, another secret
    let derived = format!(
        "Bearer {}",
        token_command(
            &["attenuate", "--read-only"],
            &[
                ("BRIDGE_BISCUIT_PUBLIC_KEY", &public),
                ("BRIDGE_BISCUIT_TOKEN", &bare)
            ]
        )
    );
    let wrong = drawn(ACCOUNT[1].1.len());
    for route in ROUTES {
        let mut answers = Vec::new();
        for candidate in [ACCOUNT[1].1, wrong.as_str()] {
            for given in [
                format!("\"{candidate}\""),
                format!("Basic bob:{candidate}"),
                format!("Basic {}", unpadded.encode(format!("alice:{candidate}"))),
            ] {
                asked.lock().unwrap().clear();
                let answer = ask_giving(&a, route, Some(&carol), &[(&at, &given)], &text);
                assert_eq!(
                    asked.lock().unwrap()[0].header("authorization").as_deref(),
                    Some(given.as_str()),
                    "{route}: {answer:?}"
                );
                answers.push(answer);
            }
        }
        assert!(
            answers
                .iter()
                .all(|answer| answer.0 == 200 && *answer == answers[0]),
            "{route}: {answers:?}"
        );
        asked.lock().unwrap().clear();
        assert_eq!(
            ask_giving(&a, route, Some(&token), &[(&at, &derived)], &text).0,
            200,
            "{route}"
        );
        assert_eq!(
            asked.lock().unwrap()[0].header("authorization").as_deref(),
            Some(derived.as_str())
        );
    }
}

/// A compares a `Basic` value given for B only with the presented identity, never with the passwords of all its
/// accounts: otherwise, a client of A would try the other accounts' passwords without any throttle. The right password
/// of another account and a wrong password receive the same response, and both leave for B.
#[test]
fn a_password_of_another_account_tells_nothing() {
    let (remote, asked) = served(|_| results(TWO));
    let (greycat, _) = greycat();
    let at = format!("{remote}/sparql");
    let a = bridge(
        &greycat,
        &at,
        &[
            ACCOUNT[0],
            ACCOUNT[1],
            VICTIM,
            ("BRIDGE_FEDERATION_CALLS_PER_MINUTE", "1000"),
        ],
    );
    let text = format!("SELECT * {{ SERVICE <{at}> {{ ?s ?p ?o }} }}");
    let right = VICTIM.1.rsplit(':').next().unwrap();
    let wrong = drawn(right.len());
    assert_eq!(
        format!("Basic {}", base64_pair("victim", right)),
        VICTIM_VALUE
    );
    for route in ROUTES {
        let mut answers = Vec::new();
        for candidate in [right, wrong.as_str()] {
            for given in [
                format!("Basic {}", base64_pair("victim", candidate)),
                format!("Basic {}", base64_pair("someone", candidate)),
                candidate.to_owned(),
            ] {
                asked.lock().unwrap().clear();
                let answer = ask_giving(&a, route, Some(ALICE), &[(&at, &given)], &text);
                assert_eq!(asked.lock().unwrap().len(), 1, "{route}: {answer:?}");
                assert_eq!(
                    asked.lock().unwrap()[0].header("authorization").as_deref(),
                    Some(given.as_str())
                );
                answers.push(answer);
            }
        }
        assert!(
            answers
                .iter()
                .all(|answer| answer.0 == 200 && *answer == answers[0]),
            "{route}: {answers:?}"
        );
    }
}

/// `name:password` in base64.
fn base64_pair(name: &str, password: &str) -> String {
    use base64::Engine;
    base64::engine::general_purpose::STANDARD.encode(format!("{name}:{password}"))
}

/// A client with neither an account nor a token (open-access bridge, or `BRIDGE_PUBLIC_READ=1`) carries no identity
/// to another instance: 400 before any call, through both architectures. It is counted only by its address: four
/// IPv4 addresses would make the bridge send B enough false identities for B to close A to all its clients. It still
/// queries the instances that ask for no identity.
#[test]
fn a_client_without_account_carries_no_identity_to_another_instance() {
    let (remote, asked) = served(|_| results(TWO));
    let (greycat, _) = greycat();
    let at = format!("{remote}/sparql");
    let a = bridge(
        &greycat,
        &at,
        &[
            ("BRIDGE_TRUSTED_PROXIES", "1"),
            ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
            ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
        ],
    );
    let text = format!("SELECT * {{ SERVICE <{at}> {{ ?s ?p ?o }} }}");
    for route in ROUTES {
        // an Authorization presented to the open-access bridge is not checked: the client stays without an account
        for identity in [None, Some(ALICE)] {
            let (status, said) =
                ask_giving(&a, route, identity, &[(&at, "Basic d3JvbmctMDE=")], &text);
            assert!(
                status == 400
                    && said.contains("neither an account nor a token")
                    && !said.contains("d3JvbmctMDE"),
                "{route} {identity:?}: {status} {said}"
            );
        }
    }
    // four IPv4 addresses in turn, one false identity each; nothing leaves
    let refused: Vec<u16> = (0..40)
        .map(|n| {
            ask_from(
                &a,
                &format!("198.51.100.{}", n % 4 + 1),
                None,
                &at,
                Some(&format!("Basic ZmF1eC0{n:02}")),
                &text,
            )
            .0
        })
        .collect();
    assert!(refused.iter().all(|status| *status == 400), "{refused:?}");
    assert!(
        asked.lock().unwrap().is_empty(),
        "{} calls",
        asked.lock().unwrap().len()
    );
    // without an identity, it federates
    for route in ROUTES {
        assert_eq!(ask_giving(&a, route, None, &[], &text).0, 200, "{route}");
    }
    assert!(
        asked
            .lock()
            .unwrap()
            .iter()
            .all(|call| call.header("authorization").is_none())
    );
}

/// A block inside a block is refused by both routes, before any call, even deep inside an
/// OPTIONAL of the outer block. A SILENT inner block is silenced: it becomes an empty group, which the standard
/// returns when its instance does not answer (W3C test `service6`), and never leaves. An instance that follows
/// SERVICE therefore never has a block to follow.
#[test]
fn a_block_in_a_block_is_refused_before_any_call() {
    let (remote, asked) = served(|_| results(TWO));
    let (other, other_asked) = served(|_| results(TWO));
    let (greycat, seen) = greycat();
    let (at, inner) = (format!("{remote}/sparql"), format!("{other}/sparql"));
    let bridge = bridge(&greycat, &format!("{at},{inner}"), &ACCOUNT);
    for route in ROUTES {
        for text in [
            format!("SELECT * {{ SERVICE <{at}> {{ SERVICE <{inner}> {{ ?a ?p ?b }} }} }}"),
            format!(
                "SELECT * {{ SERVICE SILENT <{at}> {{ ?a ?p ?b OPTIONAL {{ SERVICE <{inner}> {{ ?b ?q ?c }} }} }} }}"
            ),
            format!(
                "SELECT * {{ SERVICE <{at}> {{ ?a ?p ?b FILTER EXISTS {{ SERVICE SILENT <{inner}> {{ ?b ?q ?c }} }} }} }}"
            ),
            format!(
                "SELECT * {{ SERVICE <{at}> {{ SERVICE SILENT <{inner}> {{ SERVICE <{at}> {{ ?a ?p ?b }} }} }} }}"
            ),
        ] {
            let (status, said) = ask_giving(
                &bridge,
                route,
                Some(ALICE),
                &[(&inner, "Basic eA==")],
                &text,
            );
            assert!(
                status == 400 && said.contains("inside another SERVICE block"),
                "{route} {text}: {status} {said}"
            );
        }
    }
    assert!(
        asked.lock().unwrap().is_empty()
            && other_asked.lock().unwrap().is_empty()
            && sent_to_engine(&seen).is_empty()
    );
    // a SILENT inner block: the outer block leaves without it, the inner instance is never called
    for route in ROUTES {
        let (status, said) = ask_giving(
            &bridge,
            route,
            Some(ALICE),
            &[],
            &format!(
                "SELECT * {{ SERVICE <{at}> {{ ?a ?p ?b OPTIONAL {{ SERVICE SILENT <{inner}> {{ ?b ?q ?c }} }} }} }}"
            ),
        );
        assert_eq!(status, 200, "{route}: {said}");
        let body = asked.lock().unwrap().pop().unwrap().body;
        assert!(
            !body.to_ascii_uppercase().contains("SERVICE") && body.contains("OPTIONAL"),
            "{route}: {body}"
        );
    }
    assert!(other_asked.lock().unwrap().is_empty());
}

/// What is decided before the remote call is decided before it. A refused response format
/// (406), a refused method, content type, size, password or right: nothing leaves for
/// the instance, through either architecture.
#[test]
fn a_request_refused_anyway_makes_no_remote_call() {
    let (remote, asked) = served(|_| results(TWO));
    let (greycat, seen) = greycat();
    let at = format!("{remote}/sparql");
    let bridge = bridge(
        &greycat,
        &at,
        &[
            ("BRIDGE_QUERY_TEXT_MAX_KIB", "1"),
            (
                "SPARQL_ACCOUNTS",
                "alice:read:alice-password-aaaaaaaaaaaaaaaaaaaaaaa",
            ),
        ],
    );
    let select = format!("SELECT * {{ SERVICE <{at}> {{ ?a ?p ?b }} }}");
    let construct = format!("CONSTRUCT {{ ?a ?p ?b }} WHERE {{ SERVICE <{at}> {{ ?a ?p ?b }} }}");
    let send = |route: &str, method: &str, kind: &str, accept: &str, identity: &str, body: &str| {
        status_and_text(
            client::request(method, &format!("{}{route}", bridge.url))
                .set("Authorization", identity)
                .set(GIVEN, &format!("{at} Basic Zm9yLUI="))
                .set("Content-Type", kind)
                .set("Accept", accept)
                .send_string(body),
        )
        .0
    };
    for route in ROUTES {
        // no results format, or no graph format for a CONSTRUCT
        assert_eq!(
            send(
                route,
                "POST",
                "application/sparql-query",
                "image/png",
                ALICE,
                &select
            ),
            406,
            "{route}"
        );
        assert_eq!(
            send(
                route,
                "POST",
                "application/sparql-query",
                "application/sparql-results+json",
                ALICE,
                &construct
            ),
            406,
            "{route}"
        );
        // a method, a content type, a text too long, an update by an account that only reads
        assert_eq!(
            send(
                route,
                "PUT",
                "application/sparql-query",
                "text/csv",
                ALICE,
                &select
            ),
            405,
            "{route}"
        );
        assert_eq!(
            send(route, "POST", "text/plain", "text/csv", ALICE, &select),
            415,
            "{route}"
        );
        assert_eq!(
            send(
                route,
                "POST",
                "application/sparql-query",
                "text/csv",
                ALICE,
                &format!("{select} # {}", "x".repeat(2000))
            ),
            413,
            "{route}"
        );
        let update = format!("INSERT {{ ?a ?p ?b }} WHERE {{ SERVICE <{at}> {{ ?a ?p ?b }} }}");
        assert!(
            matches!(
                send(
                    route,
                    "POST",
                    "application/sparql-update",
                    "text/csv",
                    ALICE,
                    &update
                ),
                400 | 403
            ),
            "{route}"
        );
        // a wrong password
        assert_eq!(
            send(
                route,
                "POST",
                "application/sparql-query",
                "text/csv",
                "Basic YWxpY2U6d3Jvbmc=",
                &select
            ),
            401,
            "{route}"
        );
    }
    assert!(
        asked.lock().unwrap().is_empty(),
        "{:?}",
        asked.lock().unwrap()
    );
    assert!(sent_to_engine(&seen).is_empty());
    // the same query, in the right format, calls the instance once per architecture
    for route in ROUTES {
        assert_eq!(
            send(
                route,
                "POST",
                "application/sparql-query",
                "text/csv",
                ALICE,
                &select
            ),
            200,
            "{route}"
        );
    }
    assert_eq!(asked.lock().unwrap().len(), 2);
}

/// An IRI with an apostrophe is read as an IRI by GreyCat, not by the splitter. A fake block in a long string, with
/// the same address as the real one, would fool the comparison of the blocks; without a fake block, the text would
/// leave with no block split out. Refused before any call, through the GreyCat-native architecture.
#[test]
fn a_federated_query_with_an_odd_address_is_refused_before_any_call() {
    let (remote, asked) = served(|_| {
        results(
            r#"{"head":{"vars":["x","y"]},"results":{"bindings":[{"x":{"type":"uri","value":"http://example.org/R1"}}]}}"#,
        )
    });
    let (greycat, seen) = greycat();
    let bridge = bridge(&greycat, &format!("{remote}/sparql"), &[]);
    let r = format!("{remote}/sparql");
    for text in [
        format!(
            "SELECT * WHERE {{ ?s <http://example.org/a'b> ?o . SERVICE SILENT <{r}> {{ ?x <http://example.org/p> ?y }} FILTER(?o != '''SERVICE SILENT <{r}> {{ ?q ?w ?e }}''') }} # '''"
        ),
        format!(
            "SELECT * WHERE {{ ?s <http://example.org/a'b> ?o . SERVICE SILENT <{r}> {{ ?x <http://example.org/p> ?y }} }} # '"
        ),
        format!(
            "SELECT * WHERE {{ ?s <http://example.org/a\\u0062> ?o . SERVICE <{r}> {{ ?x <http://example.org/p> ?y }} }}"
        ),
    ] {
        let (status, said) = ask(&bridge, "/greycat/sparql", &text);
        assert!(
            status == 400 && said.contains("apostrophe"),
            "{text}: {status} {said}"
        );
    }
    assert!(asked.lock().unwrap().is_empty());
    assert!(
        sent_to_engine(&seen).is_empty(),
        "{:?}",
        sent_to_engine(&seen)
    );
    // a comparison that is not an IRI, or a query without SERVICE, pass
    let text = format!(
        "SELECT * WHERE {{ SERVICE <{r}> {{ ?x <http://example.org/p> ?y }} FILTER(?x < 'b' || ?x > 'a') }}"
    );
    assert_eq!(ask(&bridge, "/greycat/sparql", &text).0, 200);
    let text = "SELECT * WHERE { ?s <http://example.org/a'b> ?o } # service '";
    assert_eq!(ask(&bridge, "/greycat/sparql", text).0, 200);
    assert_eq!(sent_to_engine(&seen).last().unwrap(), text);
}

/// Through the embedded Oxigraph architecture too, an unreadable remote term is a failure of the instance (502), and
/// SILENT silences it, as through the GreyCat-native architecture.
#[test]
fn an_unreadable_remote_term_is_a_failure_of_the_instance_in_both_architectures() {
    let (remote, _) = served(|_| {
        results(
            r#"{"head":{"vars":["x","y"]},"results":{"bindings":[{"x":{"type":"uri","value":"http://example.org/a'\n"},"y":{"type":"literal","value":"v"}}]}}"#,
        )
    });
    let (greycat, _) = greycat();
    let bridge = bridge(&greycat, &format!("{remote}/sparql"), &[]);
    let text = format!(
        "SELECT * WHERE {{ SERVICE <{remote}/sparql> {{ ?x <http://example.org/p> ?y }} }}"
    );
    for route in ROUTES {
        let (status, said) = ask(&bridge, route, &text);
        assert!(
            status == 502 && said.contains("unreadable"),
            "{route}: {status} {said}"
        );
        assert_eq!(
            ask(&bridge, route, &text.replace("SERVICE", "SERVICE SILENT")).0,
            200,
            "{route}"
        );
    }
    assert_eq!(
        ask(
            &bridge,
            "/sparql",
            &text.replace("SERVICE", "SERVICE SILENT")
        ),
        (200, "x,y\r\n,\r\n".to_owned())
    );
}

/// The instance's response takes its room in memory while it is read. A query that may federate is computed
/// in a separate process: the response counts towards the
/// memory ceiling of its request (`BRIDGE_REQUEST_MEMORY_MAX_MIB`), through both architectures.
#[test]
fn a_remote_answer_takes_its_room_in_the_memory_of_the_request() {
    let big = format!(
        r#"{{"head":{{"vars":["a"]}},"results":{{"bindings":[{{"a":{{"type":"literal","value":"{}"}}}}]}}}}"#,
        "x".repeat(40 << 20)
    );
    let (remote, _) = served(move |_| results(&big));
    let (greycat, seen) = greycat();
    let bridge = bridge(
        &greycat,
        &format!("{remote}/sparql"),
        &[
            ("BRIDGE_REQUEST_MEMORY_MAX_MIB", "24"),
            ("BRIDGE_FEDERATION_QUERY_TEXT_MAX_KIB", "1048576"),
        ],
    );
    for route in ROUTES {
        let (status, said) = ask(
            &bridge,
            route,
            &format!("SELECT * {{ SERVICE <{remote}/sparql> {{ ?a ?p ?b }} }}"),
        );
        assert!(
            status == 500 && said.contains("BRIDGE_REQUEST_MEMORY_MAX_MIB"),
            "{route}: {status} {said}"
        );
    }
    assert!(sent_to_engine(&seen).is_empty());
}

/// The bridge's `token` command, keys passed through the environment. Returns its output.
fn token_command(arguments: &[&str], keys: &[(&str, &str)]) -> String {
    let output = std::process::Command::new(env!("CARGO_BIN_EXE_oxigraph-bridge"))
        .arg("token")
        .args(arguments)
        .env_clear()
        .envs(keys.iter().copied())
        .output()
        .unwrap();
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    String::from_utf8(output.stdout).unwrap().trim().to_owned()
}

/// A key pair drawn in memory: (private, public).
fn token_keys() -> (String, String) {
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

/// A read token for `user`, issued by the private key `private`.
fn token_for(private: &str, user: &str) -> String {
    format!(
        "Bearer {}",
        token_command(
            &["issue", "--user", user, "--right", "read", "--days", "1"],
            &[("BRIDGE_BISCUIT_PRIVATE_KEY", private)]
        )
    )
}

/// A relay in front of a real bridge: it notes each call received, then passes it as is to the bridge `target`.
fn relayed_to(target: String) -> (String, Seen) {
    served(move |asked| {
        let path = asked.line.split(' ').nth(1).unwrap_or("/sparql").to_owned();
        let mut request = client::post(&format!("{target}{path}"))
            .set("Content-Type", "application/sparql-query")
            .set("Accept", "application/sparql-results+json")
            .set("Bridge-Federation", "1");
        if let Some(identity) = asked.header("authorization") {
            request = request.set("Authorization", &identity);
        }
        let (status, body) = status_and_text(request.send_string(&asked.body));
        http(
            &format!("{status} X"),
            "application/sparql-results+json",
            "",
            body.as_bytes(),
        )
    })
}

/// Every combination of identities, for the database that receives the request (A) and for the remote source (B),
/// each database with its own accounts and its own token key (zero trust). The source receives exactly the identity
/// given for it, never A's, and admits it under the expected name.
#[test]
fn every_pair_of_identities_reaches_only_its_own_instance() {
    let (key_a, public_a) = token_keys();
    let (key_b, public_b) = token_keys();
    let (token_a, token_b) = (token_for(&key_a, "alice"), token_for(&key_b, "alice2"));
    let (password_a, password_b) = (
        "Basic YWxpY2U6Zmlyc3QtcGFzc3dvcmQtYWFhYWFhYWFhYWFhYWFhYWFhYWFhYQ==",
        "Basic YWxpY2UyOnNlY29uZC1wYXNzd29yZC1hYWFhYWFhYWFhYWFhYWFhYWFhYWE=",
    );
    let account_a = [
        ("SPARQL_USER", "alice"),
        ("SPARQL_PASSWORD", "first-password-aaaaaaaaaaaaaaaaaaaaaa"),
    ];
    let account_b = [
        ("SPARQL_USER", "alice2"),
        ("SPARQL_PASSWORD", "second-password-aaaaaaaaaaaaaaaaaaaaa"),
    ];
    let (greycat, _) = greycat();
    // (case, A's settings, identity presented to A, B's settings, identity given for B, name under which B admits it)
    type Case<'a> = (
        &'a str,
        Vec<(&'a str, &'a str)>,
        &'a str,
        Vec<(&'a str, &'a str)>,
        Option<&'a str>,
        Option<&'a str>,
    );
    let cases: [Case<'_>; 5] = [
        (
            "A by password, B by token",
            account_a.to_vec(),
            password_a,
            vec![
                ("BRIDGE_BISCUIT_PUBLIC_KEY", &public_b),
                ("SPARQL_USER", "alice2"),
                ("SPARQL_PASSWORD", "second-password-aaaaaaaaaaaaaaaaaaaaa"),
            ],
            Some(&token_b),
            Some("token:alice2"),
        ),
        (
            "A by token, B by password",
            vec![
                ("BRIDGE_BISCUIT_PUBLIC_KEY", &public_a),
                ("BRIDGE_TOKENS_GREYCAT_NATIVE", "1"),
                ("SPARQL_USER", "alice"),
                ("SPARQL_PASSWORD", "first-password-aaaaaaaaaaaaaaaaaaaaaa"),
            ],
            &token_a,
            account_b.to_vec(),
            Some(password_b),
            Some("alice2"),
        ),
        (
            "A and B by token, different keys",
            vec![
                ("BRIDGE_BISCUIT_PUBLIC_KEY", &public_a),
                ("BRIDGE_TOKENS_GREYCAT_NATIVE", "1"),
                ("SPARQL_USER", "alice"),
                ("SPARQL_PASSWORD", "first-password-aaaaaaaaaaaaaaaaaaaaaa"),
            ],
            &token_a,
            vec![
                ("BRIDGE_BISCUIT_PUBLIC_KEY", &public_b),
                ("SPARQL_USER", "alice2"),
                ("SPARQL_PASSWORD", "second-password-aaaaaaaaaaaaaaaaaaaaa"),
            ],
            Some(&token_b),
            Some("token:alice2"),
        ),
        (
            "A and B by password, different accounts",
            account_a.to_vec(),
            password_a,
            account_b.to_vec(),
            Some(password_b),
            Some("alice2"),
        ),
        (
            "source without an identity (public triplestore)",
            account_a.to_vec(),
            password_a,
            vec![],
            None,
            None,
        ),
    ];
    for (case, settings_a, identity_a, settings_b, given, admitted_as) in cases {
        let mut with_b = vec![("GREYCAT_URL", greycat.as_str())];
        with_b.extend_from_slice(&settings_b);
        let b = start(&with_b);
        let (relay, seen) = relayed_to(b.url.clone());
        let at = format!("{relay}/sparql");
        let mut with_a = vec![
            ("GREYCAT_URL", greycat.as_str()),
            ("BRIDGE_FEDERATION", "1"),
            ("BRIDGE_FEDERATION_INSTANCES", at.as_str()),
        ];
        with_a.extend_from_slice(&settings_a);
        let a = start(&with_a);
        let given_lines: Vec<(&str, &str)> = given
            .map(|value| (at.as_str(), value))
            .into_iter()
            .collect();
        for route in ROUTES {
            let (status, said) = ask_giving(
                &a,
                route,
                Some(identity_a),
                &given_lines,
                &format!("SELECT * {{ SERVICE <{at}> {{ ?s ?p ?o }} }}"),
            );
            assert_eq!(status, 200, "{case} {route}: {said}");
        }
        {
            let seen = seen.lock().unwrap();
            assert_eq!(seen.len(), 2, "{case}");
            for call in seen.iter() {
                assert_eq!(call.header("authorization").as_deref(), given, "{case}");
                assert_ne!(
                    call.header("authorization").as_deref(),
                    Some(identity_a),
                    "{case}"
                );
            }
        }
        let (log, _) = log_of(b);
        if let Some(name) = admitted_as {
            assert_eq!(
                log.matches(&format!("\"account\":\"{name}\"")).count(),
                2,
                "{case}: {log}"
            );
        }
        assert!(
            !log.contains("\"account\":\"alice\"") && !log.contains("token:alice\""),
            "{case}: {log}"
        );
    }
}

/// The client attenuates itself, without a private key, a token valid on A and on B (same key, a test case) so that
/// it is valid only on B: `token attenuate --instance triplestore-b`. Presented directly to A, it is refused; given
/// for B in a federated query received by A, it goes through A and opens B.
#[test]
fn a_token_narrowed_by_the_client_for_the_source_is_accepted_by_it_only() {
    let (key, public) = token_keys();
    let token = token_for(&key, "alice");
    let narrowed = format!(
        "Bearer {}",
        token_command(
            &["attenuate", "--days", "1", "--instance", "triplestore-b"],
            &[
                ("BRIDGE_BISCUIT_PUBLIC_KEY", &public),
                ("BRIDGE_BISCUIT_TOKEN", token.trim_start_matches("Bearer "))
            ]
        )
    );
    let (greycat, _) = greycat();
    let b = start(&[
        ("GREYCAT_URL", &greycat),
        ("BRIDGE_BISCUIT_PUBLIC_KEY", &public),
        ("BRIDGE_INSTANCE_NAME", "triplestore-b"),
        ("SPARQL_USER", "alice2"),
        ("SPARQL_PASSWORD", "second-password-aaaaaaaaaaaaaaaaaaaaa"),
    ]);
    let (relay, seen) = relayed_to(b.url.clone());
    let at = format!("{relay}/sparql");
    let a = start(&[
        ("GREYCAT_URL", &greycat),
        ("BRIDGE_FEDERATION", "1"),
        ("BRIDGE_FEDERATION_INSTANCES", &at),
        ("BRIDGE_BISCUIT_PUBLIC_KEY", &public),
        ("BRIDGE_INSTANCE_NAME", "triplestore-a"),
        ("BRIDGE_TOKENS_GREYCAT_NATIVE", "1"),
        ("SPARQL_USER", "alice"),
        ("SPARQL_PASSWORD", "first-password-aaaaaaaaaaaaaaaaaaaaaa"),
    ]);
    // A refuses the token attenuated to B, through both architectures
    for route in ROUTES {
        let (status, said) = ask_giving(
            &a,
            route,
            Some(&narrowed),
            &[],
            "SELECT * { ?s ?p ?o } LIMIT 1",
        );
        assert_eq!(status, 403, "{route}: {said}");
    }
    // the whole token opens A, the attenuated token opens B
    let (status, said) = ask_giving(
        &a,
        "/sparql",
        Some(&token),
        &[(&at, &narrowed)],
        &format!("SELECT * {{ SERVICE <{at}> {{ ?s ?p ?o }} }}"),
    );
    assert_eq!(status, 200, "{said}");
    assert_eq!(
        seen.lock().unwrap()[0].header("authorization").as_deref(),
        Some(narrowed.as_str())
    );
    // given for B but attenuated to A, it is refused by B, and the request stops
    let for_a = format!(
        "Bearer {}",
        token_command(
            &["attenuate", "--instance", "triplestore-a"],
            &[
                ("BRIDGE_BISCUIT_PUBLIC_KEY", &public),
                ("BRIDGE_BISCUIT_TOKEN", token.trim_start_matches("Bearer "))
            ]
        )
    );
    let (status, said) = ask_giving(
        &a,
        "/sparql",
        Some(&token),
        &[(&at, &for_a)],
        &format!("SELECT * {{ SERVICE <{at}> {{ ?s ?p ?o }} }}"),
    );
    assert_ne!(status, 200, "{said}");
    let (log, _) = log_of(b);
    assert!(log.contains("\"account\":\"token:alice\""), "{log}");
}

/// Tokens switched on without an instance name: the bridge does not start, and says what to set. Nor does it with a
/// malformed name.
#[test]
fn tokens_without_the_name_of_the_instance_do_not_start() {
    let (_, public) = token_keys();
    let (status, said) = refused_at_start(&[("BRIDGE_BISCUIT_PUBLIC_KEY", &public)]);
    assert_eq!(status, Some(2), "{said}");
    assert!(
        said.contains("BRIDGE_INSTANCE_NAME missing")
            && said.contains("BRIDGE_INSTANCE_NAME=triplestore-a"),
        "{said}"
    );
    let (status, said) = refused_at_start(&[
        ("BRIDGE_BISCUIT_PUBLIC_KEY", &public),
        ("BRIDGE_INSTANCE_NAME", "Triplestore A"),
    ]);
    assert_eq!(status, Some(2), "{said}");
    assert!(
        said.contains("BRIDGE_INSTANCE_NAME: ") && said.contains("is not an instance name"),
        "{said}"
    );
}

/// The ceiling on federated calls per client and per minute (`BRIDGE_FEDERATION_CALLS_PER_MINUTE`): each send counts,
/// before it leaves, whatever the instance answers. Beyond it, 429 before the next send, even in a SILENT block,
/// with the time to wait. A query without `SERVICE` takes nothing from this ceiling, and what a request has not
/// sent comes back to the client. Another client has its own ceiling.
#[test]
fn the_calls_of_a_client_are_capped_by_the_minute() {
    let (remote, asked) = served(|_| results(TWO));
    let (greycat, _) = greycat();
    let at = format!("{remote}/sparql");
    let a = bridge(
        &greycat,
        &at,
        &[
            ("BRIDGE_TRUSTED_PROXIES", "1"),
            ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
            ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
            ("BRIDGE_FEDERATION_CALLS_PER_MINUTE", "5"),
        ],
    );
    let sent = || asked.lock().unwrap().len();
    let from = |client: &str, route: &str, text: &str| {
        let request = client::post(&format!("{}{route}", a.url))
            .set("X-Forwarded-For", client)
            .set("Content-Type", "application/sparql-query")
            .set("Accept", "text/csv");
        match request.send_string(text) {
            Ok(response) | Err(client::Error::Status(_, response)) => (
                response.status(),
                response.header("Retry-After").map(str::to_owned),
                response.into_string().unwrap(),
            ),
            Err(e) => panic!("{e}"),
        }
    };
    let blocks = |range: std::ops::Range<usize>, silent: &str| {
        range
            .map(|n| format!("SERVICE {silent}<{at}> {{ ?a ?p{n} ?b }}"))
            .collect::<Vec<_>>()
            .join(" ")
    };
    // without SERVICE: nothing is taken
    for _ in 0..10 {
        assert_eq!(
            from("10.0.0.1", "/sparql", "SELECT * { ?s ?p ?o } LIMIT 1").0,
            200
        );
    }
    // twenty solutions after LATERAL: a single send
    let twenty = (1..=20)
        .map(|n| n.to_string())
        .collect::<Vec<_>>()
        .join(" ");
    let (status, _, said) = from(
        "10.0.0.1",
        "/sparql",
        &format!(
            "SELECT * {{ VALUES ?x {{ {twenty} }} LATERAL {{ SERVICE <{at}> {{ ?a ?p ?b }} }} }}"
        ),
    );
    assert_eq!((status, sent()), (200, 1), "{said}");
    // three blocks through the GreyCat-native architecture: three sends, four in all
    let (status, _, said) = from(
        "10.0.0.1",
        "/greycat/sparql",
        &format!("SELECT * {{ {} }}", blocks(0..3, "")),
    );
    assert_eq!((status, sent()), (200, 4), "{said}");
    // two SILENT blocks: the first leaves (the fifth send), the second is refused before it leaves
    for route in ROUTES {
        let (status, retry, said) = from(
            "10.0.0.1",
            route,
            &format!("SELECT * {{ {} }}", blocks(10..12, "SILENT ")),
        );
        // (a call comes back only one minute after it was sent; the message says what the request has sent)
        let retry: u64 = retry.as_deref().unwrap_or("0").parse().unwrap();
        assert!(
            status == 429
                && said.contains("BRIDGE_FEDERATION_CALLS_PER_MINUTE")
                && said.contains("SILENT")
                && (50..=60).contains(&retry),
            "{route}: {status} {retry:?} {said}"
        );
        assert!(
            said.contains(&format!(
                "has sent {}",
                if route == "/sparql" { 1 } else { 0 }
            )),
            "{route}: {said}"
        );
    }
    assert_eq!(sent(), 5);
    // the same client, one more request: nothing leaves
    let (status, _, _) = from(
        "10.0.0.1",
        "/sparql",
        &format!("SELECT * {{ {} }}", blocks(20..21, "")),
    );
    assert_eq!((status, sent()), (429, 5));
    // another client, another address: its own ceiling
    let (status, _, said) = from(
        "10.0.0.2",
        "/sparql",
        &format!("SELECT * {{ {} }}", blocks(30..35, "")),
    );
    assert_eq!((status, sent()), (200, 10), "{said}");
}

/// A client does not make the bridge send the instance more than the per-minute ceiling, whether
/// the computation of its request is cut (client gone) or not. A send is counted before it leaves; a stopped compute
/// process gives back only what it has not sent.
#[test]
fn a_cut_request_does_not_escape_the_ceiling() {
    let (remote, asked) = served(|_| {
        std::thread::sleep(Duration::from_secs(2));
        results(TWO)
    });
    let (greycat, _) = greycat();
    let at = format!("{remote}/sparql");
    let a = bridge(
        &greycat,
        &at,
        &[
            ("BRIDGE_TRUSTED_PROXIES", "1"),
            ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
            ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
            ("BRIDGE_FEDERATION_CALLS_PER_MINUTE", "3"),
        ],
    );
    for n in 0..6 {
        let text = format!("SELECT * {{ SERVICE <{at}> {{ ?a ?p{n} ?b }} }}");
        let raw = format!(
            "POST /sparql HTTP/1.1\r\nHost: x\r\nX-Forwarded-For: 10.0.0.9\r\nContent-Type: application/sparql-query\r\nAccept: text/csv\r\nContent-Length: {}\r\n\r\n{text}",
            text.len()
        );
        let mut stream = open(&a, raw.as_bytes());
        if n < 3 {
            // under the ceiling: the call leaves, and the request is cut while the source keeps it waiting
            until(
                &format!("the call of request {n} reaches the source"),
                || asked.lock().unwrap().len() == n + 1,
            );
            drop(stream);
            until(&format!("the cut request {n} ends"), || {
                gauge(&a, "bridge_requests_processing") == 0
            });
        } else {
            // beyond the ceiling: refused before any send
            let answer = answer_of(&mut stream, Duration::from_secs(10));
            assert!(
                answer.starts_with("HTTP/1.1 429")
                    && answer.contains("BRIDGE_FEDERATION_CALLS_PER_MINUTE"),
                "request {n}: {answer}"
            );
        }
    }
    // (measured silence: a send leaving after the fact would reach the source within these two seconds)
    std::thread::sleep(Duration::from_secs(2));
    assert_eq!(asked.lock().unwrap().len(), 3);
    let (status, said) = ask_from(
        &a,
        "10.0.0.9",
        None,
        &at,
        None,
        &format!("SELECT * {{ SERVICE <{at}> {{ ?a ?q ?b }} }}"),
    );
    assert!(
        status == 429 && said.contains("BRIDGE_FEDERATION_CALLS_PER_MINUTE"),
        "{status} {said}"
    );
    assert_eq!(asked.lock().unwrap().len(), 3);
}

/// The MINUS case: Oxigraph's engine takes a block's failure there for an absence of solutions, and would compute the
/// rest until the deadline (504, the instance's refusal hidden). The refusal therefore stops the computation: 502 at
/// once, with what the instance answered.
#[test]
fn a_refusal_in_minus_stops_the_computation() {
    let (refusing, asked) = served(|_| http("401 Unauthorized", "text/plain", "", b"no"));
    let (greycat, _) = greycat();
    let at = format!("{refusing}/sparql");
    let bridge = bridge(
        &greycat,
        &at,
        &[
            ACCOUNT[0],
            ACCOUNT[1],
            ("BRIDGE_REQUEST_TIMEOUT_SECONDS", "30"),
        ],
    );
    let values = (0..1500)
        .map(|n| n.to_string())
        .collect::<Vec<_>>()
        .join(" ");
    let heavy = format!(
        "{{ VALUES ?x {{ {values} }} VALUES ?y {{ {values} }} VALUES ?z {{ {values} }} FILTER(?x + ?y + ?z < 0) }}"
    );
    let text = format!(
        "SELECT * {{ {{ {{ VALUES ?a {{ 1 }} }} UNION {heavy} }} MINUS {{ SERVICE <{at}> {{ ?a ?p ?q }} }} }}"
    );
    let started = Instant::now();
    let (status, said) = ask_giving(
        &bridge,
        "/sparql",
        Some(ALICE),
        &[(&at, "Basic Ym9iOndyb25n")],
        &text,
    );
    assert!(
        status == 502 && said.contains("answered 401") && said.contains("refuses the identity"),
        "{status} {said}"
    );
    assert!(
        started.elapsed() < Duration::from_secs(10),
        "{:?}",
        started.elapsed()
    );
    assert_eq!(asked.lock().unwrap().len(), 1);
}

/// An identity outside visible ASCII and the space is refused (400) before any call, through both architectures,
/// even for a SILENT block. It ends neither as "unreachable instance" (502), nor as a 200 silenced by SILENT.
#[test]
fn an_identity_outside_visible_ascii_is_refused_before_any_call() {
    let (remote, asked) = served(|_| results(TWO));
    let (greycat, _) = greycat();
    let at = format!("{remote}/sparql");
    let bridge = bridge(&greycat, &at, &ACCOUNT);
    for value in ["Basic YmFkLXBhc3N3b3Jk-é", "Basic a\tb", "Bearer \u{a0}x"] {
        for route in ROUTES {
            for silent in ["", "SILENT "] {
                let (status, said) = ask_giving(
                    &bridge,
                    route,
                    Some(ALICE),
                    &[(&at, value)],
                    &format!("SELECT * {{ SERVICE {silent}<{at}> {{ ?a ?p ?b }} }}"),
                );
                assert!(
                    status == 400 && said.contains("ASCII") && !said.contains("bW90"),
                    "{value:?} {route} {silent}: {status} {said}"
                );
            }
        }
    }
    assert!(asked.lock().unwrap().is_empty());
}

/// A block goes as is to the instance. An extension function is refused there
/// (400) before any call, through both architectures: an instance that offers one that goes out over the network
/// would bounce back towards this bridge or its private network. The standard's functions, the xsd: conversions and
/// the word search pass.
#[test]
fn an_extension_function_in_a_block_is_refused_before_any_call() {
    let (remote, asked) = served(|_| results(TWO));
    let (greycat, _) = greycat();
    let at = format!("{remote}/sparql");
    let bridge = bridge(&greycat, &at, &[]);
    for route in ROUTES {
        // (a made-up name in the xsd: namespace too)
        for odd in [
            "BIND(<http://www.openlinksw.com/schemas/bif#http_get>(\"http://10.0.0.1/admin\") AS ?r)",
            "FILTER(<bif:http_get>(?b))",
            "BIND(<http://www.w3.org/2001/XMLSchema#http_get>(\"http://10.0.0.1/\") AS ?r)",
            "BIND(<http://www.w3.org/2001/XMLSchema#date>(?b) AS ?r)",
        ] {
            let (status, said) = ask(
                &bridge,
                route,
                &format!("SELECT * {{ SERVICE <{at}> {{ ?a ?p ?b {odd} }} }}"),
            );
            assert!(
                status == 400 && said.contains("function"),
                "{route} {odd}: {status} {said}"
            );
        }
    }
    assert!(asked.lock().unwrap().is_empty());
    for route in ROUTES {
        let (status, said) = ask(
            &bridge,
            route,
            &format!(
                "SELECT * {{ SERVICE <{at}> {{ ?a ?p ?b FILTER(STRLEN(STR(?b)) > 0 || <http://www.w3.org/2001/XMLSchema#integer>(?b) > 1 || STR(<http://www.w3.org/2001/XMLSchema#dateTime>(?b)) = \"x\") }} }}"
            ),
        );
        assert_eq!(status, 200, "{route}: {said}");
    }
}

/// An update that carries a SERVICE block: a refused request (400), not an engine failure (500), with the same
/// message through both architectures. Through `/greycat/sparql`, GreyCat would read a `SERVICE SILENT` block as an
/// empty group and apply the update (200), without ever calling the instance: the bridge refuses it first.
#[test]
fn an_update_with_a_service_block_is_refused_as_a_request() {
    let (remote, asked) = served(|_| results(TWO));
    let (greycat, seen) = greycat();
    let at = format!("{remote}/sparql");
    let bridge = bridge(
        &greycat,
        &at,
        &[("GREYCAT_WRITE_USER", "w"), ("GREYCAT_WRITE_PASSWORD", "x")],
    );
    let updated = || {
        seen.lock()
            .unwrap()
            .iter()
            .filter(|asked| asked.line.contains("sparql_api::update"))
            .count()
    };
    for route in ROUTES {
        for silent in ["", "SILENT ", "silent "] {
            for update in [
                format!(
                    "INSERT {{ <http://example.org/s> <http://example.org/p> 1 }} WHERE {{ SERVICE {silent}<{at}> {{ ?a ?p ?b }} }}"
                ),
                format!(
                    "INSERT DATA {{ <http://example.org/s> <http://example.org/p> 2 }} ; INSERT {{ ?a <http://example.org/p> ?b }} WHERE {{ OPTIONAL {{ service {silent}<{at}> {{ ?a ?p ?b }} }} }}"
                ),
            ] {
                let (status, said) = status_and_text(
                    client::post(&format!("{}{route}", bridge.url))
                        .set("Content-Type", "application/sparql-update")
                        .send_string(&update),
                );
                assert!(
                    status == 400 && said.contains("a SERVICE block is not allowed in an update"),
                    "{route} {update}: {status} {said}"
                );
            }
        }
    }
    assert!(asked.lock().unwrap().is_empty());
    assert_eq!(updated(), 0);
    // the word in a string, an IRI, a name or a comment is not a block: the update goes to GreyCat
    let update = "PREFIX service: <http://example.org/service/> INSERT DATA { <http://example.org/SERVICE> service:x \"SERVICE <http://example.org/b> { }\" } # SERVICE";
    let (status, said) = status_and_text(
        client::post(&format!("{}/greycat/sparql", bridge.url))
            .set("Content-Type", "application/sparql-update")
            .send_string(update),
    );
    assert_eq!(status, 200, "{said}");
    assert_eq!(updated(), 1);
}

/// The bridge's parser takes exponential time to read nested `!(`. Through the
/// GreyCat-native architecture, a query that carries the word SERVICE (a comment is enough) is read in a compute
/// process: it stops at the deadline, and the bridge answers the other clients meanwhile. Without a process per
/// request, federation does not start.
#[test]
fn a_greycat_native_federated_request_is_read_in_a_computation_process() {
    let (remote, _) = served(|_| results(TWO));
    let (greycat, _) = greycat();
    let at = format!("{remote}/sparql");
    let bridge = bridge(&greycat, &at, &[("BRIDGE_REQUEST_TIMEOUT_SECONDS", "3")]);
    let text = format!(
        "SELECT * WHERE {{ FILTER({}?a{}) }} # SERVICE",
        "!(".repeat(30),
        ")".repeat(30)
    );
    let started = Instant::now();
    let slow = {
        let url = bridge.url.clone();
        std::thread::spawn(move || {
            status_and_text(
                client::post(&format!("{url}/greycat/sparql"))
                    .set("Content-Type", "application/sparql-query")
                    .set("Accept", "text/csv")
                    .send_string(&text),
            )
        })
    };
    // (reading the metrics is not a running request; a guard may also refuse the text at once)
    until("the slow request is running", || {
        gauge(&bridge, "bridge_requests_processing") == 1 || slow.is_finished()
    });
    let other = Instant::now();
    assert_eq!(
        ask(&bridge, "/greycat/sparql", "SELECT * { ?s ?p ?o } LIMIT 1").0,
        200
    );
    assert!(
        other.elapsed() < Duration::from_secs(2),
        "{:?}",
        other.elapsed()
    );
    let (status, said) = slow.join().unwrap();
    // (504 at the deadline; 400 if a guard refuses the text before any read)
    assert!(matches!(status, 504 | 400), "{status} {said}");
    assert!(
        started.elapsed() < Duration::from_secs(9),
        "{:?}",
        started.elapsed()
    );
    let (code, said) = refused_at_start(&[("BRIDGE_FEDERATION_CALLS_PER_MINUTE", "5")]);
    assert!(
        code == Some(2) && said.contains("BRIDGE_FEDERATION=1"),
        "{said}"
    );
    // Any federation setting set while federation is off stops the start, BRIDGE_FEDERATION absent or at 0.
    // A list of instances with BRIDGE_FEDERATION=0 never starts silently.
    for (name, value) in [
        ("BRIDGE_FEDERATION_INSTANCES", "http://127.0.0.1:1/sparql"),
        ("BRIDGE_FEDERATION_CALLS_PER_MINUTE", "5"),
        ("BRIDGE_FEDERATION_CALLS_PER_MINUTE_48", "5"),
        ("BRIDGE_FEDERATION_PRIVATE_SUFFIXES", ".private.example"),
        ("BRIDGE_TEST_FEDERATION_HTTP", "1"),
        ("BRIDGE_FEDERATION_SOLUTIONS_MAX", "50"),
        ("BRIDGE_FEDERATION_QUERY_TEXT_MAX_KIB", "8"),
    ] {
        for off in [None, Some("0")] {
            let mut settings = vec![(name, value)];
            settings.extend(off.map(|off| ("BRIDGE_FEDERATION", off)));
            let (code, said) = refused_at_start(&settings);
            assert!(
                code == Some(2)
                    && said.contains(&format!("{name} is set without BRIDGE_FEDERATION=1")),
                "{name} {off:?}: {code:?} {said}"
            );
        }
    }
    let (code, said) = refused_at_start(&[
        ("BRIDGE_FEDERATION", "1"),
        ("BRIDGE_FEDERATION_INSTANCES", "http://127.0.0.1:1/sparql"),
        ("BRIDGE_FEDERATION_CALLS_PER_MINUTE", "0"),
    ]);
    assert!(
        code == Some(2) && said.contains("BRIDGE_FEDERATION_CALLS_PER_MINUTE"),
        "{said}"
    );
}

/// With the default settings, a single client of A (an account: a client without an account gives no identity) that
/// gives B false identities does not make B close to A. A's ceiling (10 sends over any sliding minute, burst
/// included) stays under B's refusal throttle (30 per minute). Another client of A reads B meanwhile.
#[test]
fn with_the_default_settings_one_client_cannot_close_the_instance() {
    const BOB: &str = "Basic Ym9iOmJvYi1wYXNzd29yZC1hYWFhYWFhYWFhYWFhYWFhYWFhYWFhYQ==";
    let (greycat, _) = greycat();
    let b = start(&[
        ("GREYCAT_URL", greycat.as_str()),
        ("SPARQL_USER", "bob"),
        ("SPARQL_PASSWORD", "bob-password-aaaaaaaaaaaaaaaaaaaaaaa"),
    ]);
    let at = format!("{}/sparql", b.url);
    let a = bridge(
        &greycat,
        &at,
        &[
            ACCOUNT[0],
            ACCOUNT[1],
            VICTIM,
            ("BRIDGE_TRUSTED_PROXIES", "1"),
            ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
            ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
        ],
    );
    let text = format!("SELECT * {{ SERVICE <{at}> {{ ?s ?p ?o }} }}");
    let refused: Vec<u16> = (0..40)
        .map(|n| {
            ask_from(
                &a,
                "10.0.0.66",
                Some(ALICE),
                &at,
                Some(&format!("Basic ZmF1eC0{n:02}")),
                &text,
            )
            .0
        })
        .collect();
    assert_eq!(
        refused.iter().filter(|status| **status == 502).count(),
        10,
        "{refused:?}"
    );
    assert_eq!(
        refused.iter().filter(|status| **status == 429).count(),
        30,
        "{refused:?}"
    );
    let (status, said) = ask_from(&a, "10.0.0.7", Some(VICTIM_VALUE), &at, Some(BOB), &text);
    assert_eq!(status, 200, "{said}");
    // B has not closed A's address: its counted refusals are under its throttle
    let (status, said) = status_and_text(
        client::post(&at)
            .set("Authorization", BOB)
            .set("Content-Type", "application/sparql-query")
            .set("Accept", "text/csv")
            .send_string("SELECT * { ?s ?p ?o } LIMIT 1"),
    );
    assert_eq!(status, 200, "{said}");
}

/// A request reserves only one call per SERVICE block of its text, not the ceiling of 16. Simultaneous requests from
/// the same client, under the ceiling, therefore all pass. The ceiling's message says what the request has sent.
#[test]
fn simultaneous_requests_under_the_ceiling_all_pass() {
    let (remote, asked) = served(|_| {
        std::thread::sleep(Duration::from_secs(1));
        results(TWO)
    });
    let (greycat, _) = greycat();
    let at = format!("{remote}/sparql");
    let a = bridge(
        &greycat,
        &at,
        &[
            ("BRIDGE_TRUSTED_PROXIES", "1"),
            ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
            ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
            ("BRIDGE_CONCURRENT_REQUESTS", "12"),
            ("BRIDGE_CLIENT_CONCURRENCY_LIMIT", "8"),
        ],
    );
    let running: Vec<_> = (0..8)
        .map(|n| {
            let (url, route) = (a.url.clone(), ROUTES[n % 2]);
            let text = format!("SELECT * {{ ?x <http://schema.org/serviceType> ?y OPTIONAL {{ SERVICE <{at}> {{ ?a ?p{n} ?b }} }} }}");
            std::thread::spawn(move || status_and_text(client::post(&format!("{url}{route}")).set("X-Forwarded-For", "10.0.0.5").set("Content-Type", "application/sparql-query").set("Accept", "text/csv").send_string(&text)))
        })
        .collect();
    let answers: Vec<(u16, String)> = running.into_iter().map(|one| one.join().unwrap()).collect();
    assert!(
        answers.iter().all(|(status, _)| *status == 200),
        "{answers:?}"
    );
    assert_eq!(asked.lock().unwrap().len(), 8);
    // the default ceiling (10): two more sends, then 429 which says what the request has sent
    let blocks = (0..3)
        .map(|n| format!("SERVICE <{at}> {{ ?a ?q{n} ?b }}"))
        .collect::<Vec<_>>()
        .join(" ");
    let (status, said) = ask_from(
        &a,
        "10.0.0.5",
        None,
        &at,
        None,
        &format!("SELECT * {{ {blocks} }}"),
    );
    assert!(
        status == 429
            && said.contains("ceiling of 10 federated calls")
            && said.contains("has sent 2"),
        "{status} {said}"
    );
    assert_eq!(asked.lock().unwrap().len(), 10);
}

/// A read token for `user` with a rule that refuses word search: refused during the computation too.
fn token_without_words(private: &str, public: &str, user: &str) -> String {
    let token = token_for(private, user);
    format!(
        "Bearer {}",
        token_command(
            &["attenuate", "--rule", "reject if function(\"words\")"],
            &[
                ("BRIDGE_BISCUIT_PUBLIC_KEY", public),
                ("BRIDGE_BISCUIT_TOKEN", token.trim_start_matches("Bearer "))
            ]
        )
    )
}

/// A request with a token, response asked for in the format `accept`.
fn ask_with(bridge: &Bridge, route: &str, token: &str, accept: &str, text: &str) -> (u16, String) {
    status_and_text(
        client::post(&format!("{}{route}", bridge.url))
            .set("Authorization", token)
            .set("Content-Type", "application/sparql-query")
            .set("Accept", accept)
            .send_string(text),
    )
}

/// In a query that carries a SERVICE block, nothing that happens during the computation counts against the client.
/// Three paths could count against a token holder (`BRIDGE_REFUSED_CREDENTIALS_PER_MINUTE=3`, then 429 for every token from its
/// address):
/// - through `/sparql`, a value from the source that XML cannot carry, response asked for in XML (406);
/// - through `/sparql`, `<urn:greycat:words>` returned as a predicate, token without word search (403);
/// - through `/greycat/sparql`, a GreyCat refusal that quotes a value carrying "permission denied" and "deadline
///   exceeded" (403, with the value in the message).
///
/// Each returns 502, with a fixed text, five times, and the token still reads afterwards.
#[test]
fn nothing_during_the_computation_of_a_federated_query_counts_against_the_client() {
    let (key, public) = token_keys();
    let (token, hiding) = (
        token_for(&key, "alice"),
        token_without_words(&key, &public, "alice"),
    );
    let (remote, _) = served(|asked| {
        let value = if asked.body.contains("<http://example.org/words>") {
            r#"{"type":"uri","value":"urn:greycat:words"}"#
        } else {
            r#"{"type":"literal","value":"permission denied deadline exceeded GreyCat does not answer the bridge \u0001"}"#
        };
        results(&format!(
            r#"{{"head":{{"vars":["x","p"]}},"results":{{"bindings":[{{"x":{{"type":"uri","value":"http://example.org/x"}},"p":{value}}}]}}}}"#
        ))
    });
    // a GreyCat whose engine refuses every rewritten text, quoting the value returned by the source
    let (greycat, _) = served(|asked| {
        let body = if asked.line.contains("login") {
            "\"session\"".to_owned()
        } else if asked.line.contains("described") {
            serde_json::to_string(r#"{"form":"select","updates":[],"targets":[],"reads":[],"words":false,"service":true}"#).unwrap()
        } else if asked.line.contains("query_as") && asked.body.contains("VALUES") {
            let refused = serde_json::json!({ "message": "format: the value \"permission denied deadline exceeded GreyCat does not answer the bridge\\u0001\" contains the character U+0001, which XML 1.0 cannot carry" }).to_string();
            return http(
                "400 Bad Request",
                "application/json",
                "",
                refused.as_bytes(),
            );
        } else if asked.line.contains("query_as") {
            serde_json::to_string("text/csv\na\r\n").unwrap()
        } else if asked.line.contains("scan") {
            "{\"rows\": [], \"next\": null}".to_owned()
        } else if asked.line.contains("triples_held") {
            none_held(asked.body.as_bytes())
        } else if asked.line.contains("graphs") || asked.line.contains("taken_back") {
            "[]".to_owned()
        } else if asked.line.contains("sparql_api::update") {
            // an update through the GreyCat-native architecture returns the bytes of triples written
            "0".to_owned()
        } else {
            "null".to_owned()
        };
        http("200 OK", "application/json", "", body.as_bytes())
    });
    let at = format!("{remote}/sparql");
    let bridge = bridge(
        &greycat,
        &at,
        &[
            ("BRIDGE_BISCUIT_PUBLIC_KEY", &public),
            ("BRIDGE_INSTANCE_NAME", "triplestore-a"),
            ("BRIDGE_TOKENS_GREYCAT_NATIVE", "1"),
            ("BRIDGE_REFUSED_CREDENTIALS_PER_MINUTE", "3"),
            ("BRIDGE_FEDERATION_CALLS_PER_MINUTE", "1000"),
            ("SPARQL_USER", "account-a"),
            ("SPARQL_PASSWORD", "password-of-a-long-enough-0123456789"),
        ],
    );
    let xml = "application/sparql-results+xml";
    let cases = [
        (
            "XML on /sparql",
            "/sparql",
            token.as_str(),
            xml,
            format!("SELECT * {{ SERVICE <{at}> {{ ?x <http://example.org/v> ?p }} }}"),
        ),
        (
            "CSV with hidden words on /sparql",
            "/sparql",
            hiding.as_str(),
            "text/csv",
            format!(
                "SELECT * {{ SERVICE <{at}> {{ ?x <http://example.org/words> ?p }} LATERAL {{ ?s ?p ?o }} }}"
            ),
        ),
        (
            "XML on /greycat/sparql",
            "/greycat/sparql",
            token.as_str(),
            xml,
            format!("SELECT * {{ SERVICE <{at}> {{ ?x <http://example.org/v> ?p }} }}"),
        ),
    ];
    for (case, route, bearer, accept, text) in &cases {
        for _ in 0..5 {
            let (status, said) = ask_with(&bridge, route, bearer, accept, text);
            assert!(
                status == 502
                    && said.contains("during its computation")
                    && !said.contains("permission denied")
                    && !said.contains("deadline exceeded"),
                "{case}: {status} {said}"
            );
        }
        for (route, bearer) in [
            ("/sparql", token.as_str()),
            ("/sparql", hiding.as_str()),
            ("/greycat/sparql", token.as_str()),
        ] {
            let (status, said) = ask_with(
                &bridge,
                route,
                bearer,
                "text/csv",
                "SELECT * { ?s ?p ?o } LIMIT 1",
            );
            assert_eq!(status, 200, "{case} {route}: {said}");
        }
    }
    // what the bridge decides before the computation still counts: a refused form, five times, closes the address to tokens
    let refused: Vec<u16> = (0..4)
        .map(|_| {
            ask_with(
                &bridge,
                "/sparql",
                &token,
                "text/csv",
                &format!("SELECT * {{ SERVICE ?v {{ ?x ?p ?y }} }} # {at}"),
            )
            .0
        })
        .collect();
    assert_eq!(refused, [400, 400, 400, 429]);
}

/// The `Bridge-Federation` header, which a client can set, never changes the route of the read. A marked query that
/// carries a block is refused (400) before any read: the bridge never reads it itself, without a stopwatch, since
/// the parser takes exponential time to read nested negations. A
/// marked query without a block goes to the compute process like any other, under its stopwatch.
#[test]
fn a_marked_request_is_never_read_in_the_bridge() {
    let (remote, asked) = served(|_| results(TWO));
    let (greycat, _) = greycat();
    let at = format!("{remote}/sparql");
    let bridge = bridge(
        &greycat,
        &at,
        &[
            ("BRIDGE_TRUSTED_PROXIES", "1"),
            ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
            ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
            ("BRIDGE_CONCURRENT_REQUESTS", "2"),
            ("BRIDGE_REQUEST_TIMEOUT_SECONDS", "4"),
            ("BRIDGE_REQUEST_READ_TIMEOUT_MILLISECONDS", "1000"),
        ],
    );
    let marked = |client: &str, route: &str, text: String| {
        let url = format!("{}{route}", bridge.url);
        let client = client.to_owned();
        std::thread::spawn(move || {
            let started = Instant::now();
            let answer = status_and_text(
                client::post(&url)
                    .set("X-Forwarded-For", &client)
                    .set("Bridge-Federation", "1")
                    .set("Content-Type", "application/sparql-query")
                    .set("Accept", "text/csv")
                    .send_string(&text),
            );
            (answer, started.elapsed())
        })
    };
    let negations = |n: usize| format!("{}?o{}", "!(".repeat(n), ")".repeat(n));
    for route in ROUTES {
        let running: Vec<_> = (0..2)
            .map(|n| {
                marked(
                    &format!("10.0.1.{n}"),
                    route,
                    format!(
                        "SELECT * WHERE {{ SERVICE <{at}> {{ ?s ?p ?o }} FILTER({}) }}",
                        negations(25)
                    ),
                )
            })
            .collect();
        for one in running {
            let ((status, said), took) = one.join().unwrap();
            assert!(
                status == 400 && said.contains("loop") && took < Duration::from_millis(1500),
                "{route}: {status} {said} in {took:?}"
            );
        }
        // without a block, the word in a comment: read in a compute process, under its stopwatch
        until(
            &format!("{route}: the earlier requests have finished"),
            || gauge(&bridge, "bridge_requests_processing") == 0,
        );
        let slow = marked(
            "10.0.2.1",
            route,
            format!(
                "SELECT * WHERE {{ ?s ?p ?o FILTER({}) }} # SERVICE",
                negations(30)
            ),
        );
        // (reading the metrics is not a running request, and takes neither of the two places; a guard may
        // also refuse the text at once)
        until(&format!("{route}: the slow request is running"), || {
            gauge(&bridge, "bridge_requests_processing") == 1 || slow.is_finished()
        });
        let other = Instant::now();
        assert_eq!(ask(&bridge, route, "SELECT * { ?s ?p ?o } LIMIT 1").0, 200);
        assert!(
            other.elapsed() < Duration::from_secs(2),
            "{route}: {:?}",
            other.elapsed()
        );
        let ((status, said), took) = slow.join().unwrap();
        assert!(
            matches!(status, 400 | 504) && took < Duration::from_secs(7),
            "{route}: {status} {said} in {took:?}"
        );
        // a marked query without a block stays a query like any other
        let ((status, said), _) = marked(
            "10.0.2.2",
            route,
            "SELECT * WHERE { ?s <http://schema.org/serviceType> ?o }".into(),
        )
        .join()
        .unwrap();
        assert_eq!(status, 200, "{route}: {said}");
    }
    assert!(asked.lock().unwrap().is_empty());
}

/// A document marked `Bridge-Federation` is never searched for its blocks: that would mean reading up to 48 MiB on the
/// single connection thread. A document is never a query, and a bridge never sends one to another instance. This
/// document, one of whose IRIs carries an apostrophe, is not refused as a loop: it follows its route, mark set
/// or not. A marked query that carries a block is refused.
#[test]
fn a_marked_document_is_not_searched_for_blocks() {
    let (remote, asked) = served(|_| results(TWO));
    let (greycat, _) = greycat();
    let at = format!("{remote}/sparql");
    let bridge = bridge(
        &greycat,
        &at,
        &[("GREYCAT_WRITE_USER", "w"), ("GREYCAT_WRITE_PASSWORD", "x")],
    );
    let document = "<http://example.org/l'a> <http://example.org/p> \"SERVICE <x> { }\" .\n";
    for marked in [false, true] {
        for (method, path) in [
            ("PUT", "/store?default"),
            ("POST", "/store?graph=http://example.org/g"),
            ("POST", "/greycat/store?default"),
        ] {
            let mut request = client::request(method, &format!("{}{path}", bridge.url))
                .set("Content-Type", "application/n-triples");
            if marked {
                request = request.set("Bridge-Federation", "1");
            }
            let (status, said) = status_and_text(request.send_string(document));
            assert!(
                !said.contains("loop") && (200..300).contains(&status),
                "mark {marked}, {method} {path}: {status} {said}"
            );
        }
    }
    let (status, said) = status_and_text(
        client::post(&format!("{}/sparql", bridge.url))
            .set("Bridge-Federation", "1")
            .set("Content-Type", "application/sparql-query")
            .send_string(&format!("SELECT * {{ SERVICE <{at}> {{ ?s ?p ?o }} }}")),
    );
    assert!(status == 400 && said.contains("loop"), "{status} {said}");
    assert!(asked.lock().unwrap().is_empty());
}

/// A client without an account that holds a /48 in IPv6 can change /64 at each request. Such a client gives no
/// identity, but its calls without an identity count: the ceiling also counts the whole /48
/// (`BRIDGE_FEDERATION_CALLS_PER_MINUTE_48`, 20 by default, under B's 30 refusals). Another /48 has its own ceiling,
/// and a single /64 keeps its own (10).
#[test]
fn a_client_holding_a_48_is_capped_as_a_whole() {
    let (remote, asked) = served(|_| results(TWO));
    let (greycat, _) = greycat();
    let at = format!("{remote}/sparql");
    let a = bridge(
        &greycat,
        &at,
        &[
            ("BRIDGE_TRUSTED_PROXIES", "1"),
            ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
            ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
        ],
    );
    let text = format!("SELECT * {{ SERVICE <{at}> {{ ?s ?p ?o }} }}");
    let spread: Vec<(u16, String)> = (0..25)
        .map(|n| ask_from(&a, &format!("2001:db8:aa:{n:x}::1"), None, &at, None, &text))
        .collect();
    let statuses: Vec<u16> = spread.iter().map(|(status, _)| *status).collect();
    assert_eq!(
        statuses,
        [[200; 20].as_slice(), &[429; 5]].concat(),
        "{spread:?}"
    );
    assert!(
        spread[20]
            .1
            .contains("BRIDGE_FEDERATION_CALLS_PER_MINUTE_48"),
        "{}",
        spread[20].1
    );
    assert_eq!(asked.lock().unwrap().len(), 20);
    // another /48: its own ceiling; a single /64: its own
    let alone: Vec<u16> = (0..12)
        .map(|n| ask_from(&a, &format!("2001:db8:bb:1::{n:x}"), None, &at, None, &text).0)
        .collect();
    assert_eq!(alone, [[200; 10].as_slice(), &[429; 2]].concat());
    assert_eq!(asked.lock().unwrap().len(), 30);
}
