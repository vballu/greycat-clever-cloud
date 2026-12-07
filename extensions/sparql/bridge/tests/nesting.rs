//! Integration tests of the timed parse: the real bridge program is started, in front of a fake GreyCat.
//!
//! Oxigraph's parsers read some inputs in exponential or quadratic time. A guard that counts the nesting of the text
//! can be bypassed, and sees neither documents nor `<<`. The bridge therefore has none: the query, the update or the
//! document is read by the real parser, in the compute process, under a read timeout (`BRIDGE_REQUEST_READ_TIMEOUT_MILLISECONDS`), before
//! the write lock and before any call to GreyCat. What the bridge must do, each point with its test:
//! - each known costly form gets its response in under 3 s, by every way: a refusal by the read timeout for the
//!   exponential and quadratic forms;
//! - meanwhile, the write lock is never held: an honest write passes;
//! - a large honest query and large honest documents pass;
//! - the text between RDF/XML tags is never taken for SPARQL (no false refusal);
//! - everything that is read is read before the bridge agrees, never after (the log would record it).

mod client;
mod common;

use common::*;
use std::io::{BufRead, BufReader, Read, Write};
use std::net::TcpListener;
use std::process::Stdio;
use std::time::{Duration, Instant};

/// The time within which each costly form is refused.
const QUICKLY: Duration = Duration::from_secs(3);

/// Waits for `done` to be true, `patience()` at most: beyond that, the test fails and says what did not happen.
fn until(what: &str, done: impl Fn() -> bool) {
    let started = Instant::now();
    while !done() {
        assert!(started.elapsed() < patience(), "never happened: {what}");
        std::thread::sleep(Duration::from_millis(10));
    }
}

/// A fake document server: each request receives `body`, as `kind`.
fn document(body: Vec<u8>, kind: &'static str) -> String {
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
            let _ = stream.write_all(format!("HTTP/1.1 200 OK\r\nContent-Type: {kind}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n", body.len()).as_bytes());
            let _ = stream.write_all(&body);
        }
    });
    url
}

fn send(bridge: &Bridge, route: &str, kind: &str, body: &[u8]) -> (u16, String, Duration) {
    send_within(bridge, route, kind, body, patience())
}

/// `send`, with its own bound on the response, for a test whose single request lasts longer than `patience()` by
/// design: the bound stays below the test's own timeout (.config/nextest.toml).
fn send_within(
    bridge: &Bridge,
    route: &str,
    kind: &str,
    body: &[u8],
    most: Duration,
) -> (u16, String, Duration) {
    let started = Instant::now();
    let (status, said) = status_and_text(
        client::post(&format!("{}{route}", bridge.url))
            .set("Content-Type", kind)
            .set("Accept", "text/csv")
            .timeout(most)
            .send_bytes(body),
    );
    (status, said, started.elapsed())
}

fn alive(bridge: &Bridge) -> bool {
    client::get(&format!("{}/", bridge.url)).call().is_ok()
}

/// The forms whose parsing by spargebra doubles at each level, written over `levels` levels. A nesting guard is
/// fooled by them.
fn doubling_forms(levels: usize) -> Vec<(&'static str, String)> {
    let nest = |head: &str, open: &str, middle: &str, close: &str| {
        format!(
            "{head}{}{middle}{}",
            open.repeat(levels),
            close.repeat(levels)
        )
    };
    vec![
        (
            "!(",
            nest("SELECT * WHERE { FILTER(", "!(", "?a", ")") + ") }",
        ),
        (
            "!(?a&&",
            nest("SELECT * WHERE { FILTER(", "!(?a&&", "?a", ")") + ") }",
        ),
        (
            "!(STR(",
            nest("SELECT * WHERE { FILTER(", "!(STR(", "?a", "))") + ") }",
        ),
        (
            "!EXISTS{",
            nest("SELECT * WHERE { ", "FILTER(!EXISTS{ ", "?s ?p ?o", " })") + " }",
        ),
        (
            "!(IF(",
            nest("SELECT * WHERE { FILTER(", "!(IF(?a,", "?a", ",?b))") + ") }",
        ),
        (
            "!(COALESCE(",
            nest("SELECT * WHERE { FILTER(", "!(COALESCE(", "?a", "))") + ") }",
        ),
        (
            "! (",
            nest("SELECT * WHERE { FILTER(", "! ( ", "?a", " )") + ") }",
        ),
        (
            "-(!(",
            nest("SELECT * WHERE { FILTER(", "-(!(", "?a", "))") + ") }",
        ),
        (
            "!<f>(",
            nest(
                "SELECT * WHERE { FILTER(",
                "!<http://example.org/f>(",
                "?a",
                ")",
            ) + ") }",
        ),
        (
            "BIND(!(",
            nest("SELECT * WHERE { BIND(", "!(", "?a", ")") + " AS ?x) }",
        ),
        (
            "REGEX(",
            nest("SELECT * WHERE { FILTER(", "REGEX(", "?a", ",\"x\")") + ") }",
        ),
        (
            "regex (?a,",
            nest("SELECT * WHERE { FILTER(", "regex (?a, ", "?a", ")") + ") }",
        ),
        (
            "SUBSTR(",
            nest("SELECT * WHERE { FILTER(", "SUBSTR(", "?a", ",1)") + ") }",
        ),
        (
            "REPLACE(",
            nest(
                "SELECT * WHERE { FILTER(",
                "REPLACE(",
                "?a",
                ",\"a\",\"b\")",
            ) + ") }",
        ),
        (
            "GROUP_CONCAT(",
            nest("SELECT (", "GROUP_CONCAT(", "?a", ")") + " AS ?x) WHERE { }",
        ),
        (
            "ORDER BY REGEX(",
            nest(
                "SELECT * WHERE { } ORDER BY ASC(",
                "REGEX(",
                "?a",
                ",\"x\")",
            ) + ")",
        ),
    ]
}

/// All the known costly forms, as queries: their name, their text, and true if their parsing is exponential (the
/// refusal is then that of the read timeout). The others fool a nesting guard without being costly to parse: they are
/// read like any query.
fn costly_queries() -> Vec<(String, String, bool)> {
    let mut forms = Vec::new();
    // the operand before `<` that ends with `}`, `:` or `-`, and the plain case `?a <`
    let nest = |n: usize| format!("({}?b>?c{})", "!(".repeat(n), ")".repeat(n));
    for (name, head) in [
        ("operand EXISTS{} <", "SELECT * WHERE { FILTER(EXISTS{} <"),
        (
            "operand ex: <",
            "PREFIX ex: <http://example.org/> SELECT * WHERE { FILTER(ex: <",
        ),
        (
            "operand ex:a- <",
            "PREFIX ex: <http://example.org/> SELECT * WHERE { FILTER(ex:a- <",
        ),
        ("operand ?a <", "SELECT * WHERE { FILTER(?a <"),
    ] {
        forms.push((name.to_owned(), format!("{head}{}) }}", nest(40)), true));
    }
    forms.push((
        "operand ex: < REGEX".to_owned(),
        format!(
            "PREFIX ex: <http://example.org/> SELECT * WHERE {{ FILTER(ex: <({}?a,?b{}>?c)) }}",
            "REGEX(".repeat(30),
            ")".repeat(30)
        ),
        true,
    ));
    // the sixteen doubling forms, at 40 levels
    for (name, text) in doubling_forms(40) {
        forms.push((format!("doubling {name}"), text, true));
    }
    // negations between `<` and `>`, and parentheses between angle brackets
    forms.push((
        "negations ?a<!(…?b>?c".to_owned(),
        format!(
            "SELECT * WHERE {{ FILTER(?a<{}?b>?c{}) }}",
            "!(".repeat(30),
            ")".repeat(30)
        ),
        true,
    ));
    forms.push((
        "parentheses ?a<(…?b>?c".to_owned(),
        format!(
            "SELECT * WHERE {{ FILTER(?a<{}?b>?c{}) }}",
            "(".repeat(30000),
            ")".repeat(30000)
        ),
        false,
    ));
    // 3,000 levels of braces behind a form that fools a nesting guard. Parsed in a few milliseconds and without risk
    // for the stack, they are computed as a single group.
    let deep = |head: &str| {
        format!(
            "{head}{} ?s ?p ?o {} }}",
            "{".repeat(3000),
            "}".repeat(3000)
        )
    };
    for head in [
        "PREFIX ex: <http://example.org/> SELECT * WHERE { ?s ?p ex:a\\' . ",
        "SELECT * WHERE { ?a ?p ?b FILTER(?a<?b)",
        "SELECT * WHERE { ?s ?p ?o # '\r",
        "SELECT * WHERE { BIND(\"\"\"a\"b\"\"\" AS ?x) ",
        "SELECT * WHERE { ?s ?p <http://example.org/resource/L'Oréal> . ",
        "SELECT * WHERE { FILTER(?a<'x>') ",
    ] {
        forms.push((format!("braces {}", head.escape_debug()), deep(head), false));
    }
    // nested reified triples, parsed in quadratic time
    forms.push((
        "reified <<".to_owned(),
        format!("SELECT * WHERE {{ {} ?s ?p ?o >> }}", "<<".repeat(32_000)),
        false,
    ));
    forms
}

/// RDF/XML: elements nested over `depth` levels, parsed in quadratic time.
fn nested_rdf_xml(depth: usize) -> Vec<u8> {
    let head = "<?xml version=\"1.0\"?><rdf:RDF xmlns:rdf=\"http://www.w3.org/1999/02/22-rdf-syntax-ns#\" xmlns:e=\"http://example.org/\">";
    format!(
        "{head}{}<e:N/>{}</rdf:RDF>",
        "<e:N e:q=\"v\"><e:p>".repeat(depth),
        "</e:p></e:N>".repeat(depth)
    )
    .into_bytes()
}

/// JSON-LD: a context of `n` terms, and `n` uses of a term with its own context, parsed in N × N.
fn context_bomb(n: usize) -> Vec<u8> {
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
    format!("{{\"@context\":{{{},\"p\":{{\"@id\":\"http://example.org/p\",\"@context\":{{}}}}}},\"@graph\":[{}]}}", terms.join(","), graph.join(",")).into_bytes()
}

/// JSON-LD: `n` nested objects, parsed in quadratic time.
fn nested_json_ld(n: usize) -> Vec<u8> {
    format!(
        "{}\"v\"{}",
        "{\"http://example.org/p\":".repeat(n),
        "}".repeat(n)
    )
    .into_bytes()
}

/// The write volume quota is raised to the highest: these tests send hundreds of mebibytes that are costly to parse
/// (six `LOAD` of 100 MiB, uploads of 40 MiB), and prove the read timeout, not the quota (`tests/safety_net.rs`).
fn writer_settings(greycat: &str) -> Vec<(&str, &str)> {
    vec![
        ("GREYCAT_URL", greycat),
        ("GREYCAT_WRITE_USER", "w"),
        ("GREYCAT_WRITE_PASSWORD", "x"),
        ("BRIDGE_QUERY_TEXT_MAX_KIB", "80"),
        ("BRIDGE_TEST_PRIVATE_LOAD_TARGETS", "1"),
        ("BRIDGE_WRITE_MIB_PER_MINUTE", "65536"),
    ]
}

/// The parse timeout of `honest_big_documents_and_queries_pass`, in milliseconds: far above what an honest parse takes
/// on a loaded machine, and below nextest's 30 s timeout for the whole test.
const HONEST_READ_MAX_MS: &str = "20000";

/// The writer settings, with the patient parse timeout of `honest_big_documents_and_queries_pass`.
fn patient(greycat: &str) -> Vec<(&str, &str)> {
    [
        writer_settings(greycat),
        vec![(
            "BRIDGE_REQUEST_READ_TIMEOUT_MILLISECONDS",
            HONEST_READ_MAX_MS,
        )],
    ]
    .concat()
}

const HONEST_WRITE: &[u8] =
    "INSERT DATA { GRAPH <http://example.org/other> { <http://example.org/s> <http://example.org/p> \"witness\" } }".as_bytes();

/// The honest write of a client other than the one making the trapped sends (needs `BRIDGE_TRUSTED_PROXIES=1`).
fn honest_write(bridge: &Bridge) -> (u16, String, Duration) {
    let started = Instant::now();
    let (status, said) = status_and_text(
        client::post(&format!("{}/sparql", bridge.url))
            .set("Content-Type", "application/sparql-update")
            .set("X-Forwarded-For", "10.99.0.1")
            .send_bytes(HONEST_WRITE),
    );
    (status, said, started.elapsed())
}

/// The ways a costly text reaches the parser: the embedded Oxigraph architecture, as a query and as an update, and the
/// GreyCat-native architecture with the word SERVICE and federation switched on, where the bridge parses the query to
/// rewrite it.
#[derive(Clone, Copy, Debug, PartialEq)]
enum Way {
    EmbeddedQuery,
    EmbeddedUpdate,
    NativeQuery,
}

/// The costly forms of each way are dealt into this many parts, one test each. Each exponential form is refused at
/// its 2 s read timeout, one after another: the three ways in a single test would wait 66 read timeouts, over two
/// minutes. The parts hold 8, 7 and 7
/// exponential forms, and run at the same time (cargo-nextest). Each part then computes the doubling forms on the same
/// bridge. On a 16-core Linux machine, the longest part takes 16.3 s in the optimised build, against the 30 s timeout
/// of a test there, and 17.0 s in the debug build, against the 90 s of the debug profile; a test that takes 22 s
/// already has its own entry in `nextest.toml`. A part
/// that grows past 20 s in the optimised build needs a fourth part, or its own timeout in `nextest.toml`.
/// Every part of every way has its test: `every_part_of_every_way_has_its_test`
/// checks the list of `costly_forms_tests!` against PARTS, and `the_parts_hold_each_costly_form_once` checks the parts
/// against the forms.
const PARTS: usize = 3;

/// The costly forms of `part`: every PARTS-th form, from `part`.
fn costly_part(part: usize) -> impl Iterator<Item = (String, String, bool)> {
    costly_queries().into_iter().skip(part).step_by(PARTS)
}

/// The bridge, in front of a fake GreyCat, with federation switched on.
fn federated_bridge() -> (Bridge, Calls) {
    let (greycat, calls) = fake_greycat(empty);
    let mut settings = writer_settings(&greycat);
    settings.extend([
        ("BRIDGE_FEDERATION", "1"),
        (
            "BRIDGE_FEDERATION_INSTANCES",
            "http://sparql.public.example/sparql",
        ),
        ("BRIDGE_TEST_FEDERATION_HTTP", "1"),
    ]);
    (start(&settings), calls)
}

/// Every PARTS-th costly form, from `part`, sent by `way`: each gets its response in under 3 s, a refusal for its parse
/// time when it is exponential. Nothing is written, and the bridge still answers.
fn costly_forms_are_refused_quickly(way: Way, part: usize) {
    let (bridge, calls) = federated_bridge();
    let mut sent = 0;
    for (name, query, exponential) in costly_part(part) {
        let (route, kind, text) = match way {
            Way::EmbeddedQuery => ("/sparql", "application/sparql-query", query.clone()),
            // the same form as an update: the prologue, then the query as a subquery of a DELETE … WHERE
            Way::EmbeddedUpdate => {
                let (prologue, rest) = query.split_once("SELECT").unwrap();
                (
                    "/sparql",
                    "application/sparql-update",
                    format!(
                        "{prologue}DELETE {{ ?s ?p ?o }} WHERE {{ ?s ?p ?o {{ SELECT{rest} }} }}"
                    ),
                )
            }
            Way::NativeQuery if name.starts_with("braces") => continue,
            Way::NativeQuery => (
                "/greycat/sparql",
                "application/sparql-query",
                format!("{query}\n# SERVICE"),
            ),
        };
        sent += 1;
        let (status, said, took) = send(&bridge, route, kind, text.as_bytes());
        assert!(took < QUICKLY, "{name} {route} {kind}: {took:?}");
        if exponential {
            assert_eq!(status, 400, "{name} {route} {kind}: {said}");
            assert!(
                said.contains("too costly to parse")
                    && said.contains("BRIDGE_REQUEST_READ_TIMEOUT_MILLISECONDS"),
                "{name} {route}: {said}"
            );
        } else {
            // parsed quickly and without risk for the stack: refused for their shape (tree height, `<<` outside
            // SPARQL 1.1), or computed when their tree stays low (parentheses around a comparison)
            assert!(
                matches!(status, 200 | 400) || route == "/greycat/sparql",
                "{name} {route} {kind}: {status} {said}"
            );
        }
        println!(
            "{name:40} {route:16} {kind:26} {} bytes -> {status} in {:.2} s",
            text.len(),
            took.as_secs_f64()
        );
    }
    assert!(sent > 0, "part {part} sent no form");
    // nothing was written, and the bridge still answers, a real query included: the refusals left it able to parse
    // and compute
    assert_eq!(applied(&calls), 0);
    assert!(alive(&bridge));
    doubling_forms_are_parsed_and_computed(&bridge);
}

/// One test per way and per part, each with its own bridge, and the list of the (way, part) pairs that have a test.
macro_rules! costly_forms_tests {
    ($($test:ident: $way:expr, $part:expr;)*) => {
        $(
            #[test]
            fn $test() {
                costly_forms_are_refused_quickly($way, $part);
            }
        )*
        const COSTLY_FORMS_TESTS: &[(Way, usize)] = &[$(($way, $part)),*];
    };
}

/// A change of PARTS without a test for each new part would leave forms without a test, and silently: each way must
/// have exactly one test for each of its parts, 0 to PARTS - 1.
#[test]
fn every_part_of_every_way_has_its_test() {
    for way in [Way::EmbeddedQuery, Way::EmbeddedUpdate, Way::NativeQuery] {
        let mut parts: Vec<usize> = COSTLY_FORMS_TESTS
            .iter()
            .filter(|(tested, _)| *tested == way)
            .map(|(_, part)| *part)
            .collect();
        parts.sort_unstable();
        assert_eq!(parts, (0..PARTS).collect::<Vec<_>>(), "{way:?}");
    }
}

/// The parts together hold each costly form exactly once: a part that repeated another, or a form that fell between
/// two parts, would leave forms without a test.
#[test]
fn the_parts_hold_each_costly_form_once() {
    let mut dealt: Vec<(String, String, bool)> = (0..PARTS).flat_map(costly_part).collect();
    let mut forms = costly_queries();
    dealt.sort();
    forms.sort();
    assert_eq!(dealt, forms);
}

costly_forms_tests! {
    every_costly_query_is_refused_quickly_on_the_embedded_architecture_part_1: Way::EmbeddedQuery, 0;
    every_costly_query_is_refused_quickly_on_the_embedded_architecture_part_2: Way::EmbeddedQuery, 1;
    every_costly_query_is_refused_quickly_on_the_embedded_architecture_part_3: Way::EmbeddedQuery, 2;
    every_costly_update_is_refused_quickly_on_the_embedded_architecture_part_1: Way::EmbeddedUpdate, 0;
    every_costly_update_is_refused_quickly_on_the_embedded_architecture_part_2: Way::EmbeddedUpdate, 1;
    every_costly_update_is_refused_quickly_on_the_embedded_architecture_part_3: Way::EmbeddedUpdate, 2;
    every_costly_query_is_refused_quickly_on_the_native_architecture_part_1: Way::NativeQuery, 0;
    every_costly_query_is_refused_quickly_on_the_native_architecture_part_2: Way::NativeQuery, 1;
    every_costly_query_is_refused_quickly_on_the_native_architecture_part_3: Way::NativeQuery, 2;
}

/// At a few levels, the doubling forms are parsed and computed like any query.
#[test]
fn the_doubling_forms_at_a_few_levels_are_parsed_and_computed() {
    let (bridge, _calls) = federated_bridge();
    doubling_forms_are_parsed_and_computed(&bridge);
}

fn doubling_forms_are_parsed_and_computed(bridge: &Bridge) {
    for (name, text) in doubling_forms(6) {
        let (status, said, _) = send(
            bridge,
            "/sparql",
            "application/sparql-query",
            text.as_bytes(),
        );
        // (a function unknown to the engine, `<http://example.org/f>`, fails at computation: the parse took place)
        assert!(
            status == 200 || said.contains("custom function"),
            "{name}: {status} {said}"
        );
    }
}

/// A write that is costly to parse never holds the write lock: otherwise, every other write would wait until the
/// deadline. The parse happens before the lock: an honest write passes while it lasts, and the trapped one is refused
/// quickly.
#[test]
fn a_costly_write_never_holds_the_write_lock() {
    let (greycat, calls) = fake_greycat(empty);
    let mut settings = writer_settings(&greycat);
    settings.extend([
        ("BRIDGE_TRUSTED_PROXIES", "1"),
        ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
        ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
    ]);
    let bridge = start(&settings);
    let nest = format!("({}?b>?c{})", "!(".repeat(40), ")".repeat(40));
    let costly: Vec<(&str, &str, &str, Vec<u8>)> = vec![
        (
            "update with a nested operand",
            "/sparql",
            "application/sparql-update",
            format!("DELETE {{ ?s ?p ?o }} WHERE {{ ?s ?p ?o FILTER(EXISTS{{}} <{nest}) }}")
                .into_bytes(),
        ),
        (
            "nested RDF/XML",
            "/store?graph=http%3A%2F%2Fexample.org%2Fxml",
            "application/rdf+xml",
            nested_rdf_xml(400_000),
        ),
        (
            "JSON-LD with its own context",
            "/store?graph=http%3A%2F%2Fexample.org%2Fjl",
            "application/ld+json",
            context_bomb(30_000),
        ),
    ];
    for (name, route, kind, body) in costly {
        let size = body.len();
        until(
            &format!("{name}: no compute process left from before"),
            || children(bridge.child.id()) == 0,
        );
        let trapped = {
            let url = format!("{}{route}", bridge.url);
            let kind = kind.to_owned();
            std::thread::spawn(move || {
                let started = Instant::now();
                let (status, said) = status_and_text(
                    client::post(&url)
                        .set("Content-Type", &kind)
                        .send_bytes(&body),
                );
                (status, said, started.elapsed())
            })
        };
        // the trapped write is being parsed, in its compute process: an honest write from another client passes
        // without waiting (those of the same client wait for their turn: one write at a time per client)
        until(
            &format!("{name}: the trapped write is parsed in its compute process"),
            || children(bridge.child.id()) >= 1,
        );
        let (status, said, took) = honest_write(&bridge);
        assert_eq!(status, 200, "{name}: honest write: {said}");
        assert!(
            took < Duration::from_secs(2),
            "{name}: honest write in {took:?}"
        );
        let (status, said, trapped_took) = trapped.join().unwrap();
        assert_eq!(status, 400, "{name}: {said}");
        assert!(said.contains("too costly to parse"), "{name}: {said}");
        assert!(trapped_took < QUICKLY, "{name}: {trapped_took:?}");
        println!(
            "{name} ({size} bytes) -> 400 in {:.2} s; honest write meanwhile -> 200 in {:.2} s",
            trapped_took.as_secs_f64(),
            took.as_secs_f64()
        );
    }
    // the three honest writes, and only them
    assert_eq!(applied(&calls), 3);
}

/// The costly documents read by `LOAD` (nested RDF/XML, JSON-LD contexts and nested objects): each is refused quickly
/// (502: it comes from a third party), before the lock. An ordinary document still loads. `LOAD SILENT` does not hide
/// a parse that is too costly: the process that parses is stopped, and the update with it.
#[test]
fn a_costly_document_read_by_load_is_refused_quickly() {
    let (greycat, calls) = fake_greycat(empty);
    let bridge = start(&writer_settings(&greycat));
    for (name, body, kind, file) in [
        (
            "RDF/XML",
            nested_rdf_xml(200_000),
            "application/rdf+xml",
            "doc.rdf",
        ),
        (
            "JSON-LD, contexts",
            context_bomb(30_000),
            "application/ld+json",
            "doc.jsonld",
        ),
        (
            "JSON-LD, nested objects",
            nested_json_ld(40_000),
            "application/ld+json",
            "doc.jsonld",
        ),
    ] {
        let size = body.len();
        let served = document(body, kind);
        for silent in ["", "SILENT "] {
            let (status, said, took) = send(
                &bridge,
                "/sparql",
                "application/sparql-update",
                format!("LOAD {silent}<{served}/{file}> INTO GRAPH <http://example.org/g>")
                    .as_bytes(),
            );
            // (nested objects also take a memory that grows as the square of their number: the memory ceiling of the
            // request can stop them before the read timeout, with its own refusal)
            // The document is a response from a third party: its refusal is a 502, which does not count against the
            // client.
            let by_memory = status == 500 && said.contains("BRIDGE_REQUEST_MEMORY_MAX_MIB");
            assert!(
                status == 502
                    && said.contains("document fetched by LOAD is too costly to parse")
                    && said.contains("N-Triples")
                    || by_memory,
                "{name} {silent}: {status} {said}"
            );
            assert!(took < QUICKLY, "{name} {silent}: {took:?}");
            println!(
                "LOAD {silent}{name} ({size} bytes) -> {status} in {:.2} s",
                took.as_secs_f64()
            );
        }
    }
    assert_eq!(applied(&calls), 0);
    let ordinary = document(
        b"<http://example.org/s> <http://example.org/p> \"v\" .\n".to_vec(),
        "application/n-triples",
    );
    let (status, said, _) = send(
        &bridge,
        "/sparql",
        "application/sparql-update",
        format!("LOAD <{ordinary}/doc.nt> INTO GRAPH <http://example.org/g>").as_bytes(),
    );
    assert_eq!(status, 200, "{said}");
    assert_eq!(applied(&calls), 1);
}

/// Honest documents of several MB, in each format, and an honest query of the largest admitted size: parsed and written.
///
/// This test checks that honest forms pass, not the parse timeout: the timeout has its own tests in this file. On a
/// loaded machine, a JSON-LD document of several MB can exceed the default 2 s (400, "parsing it took more than
/// 2000 ms"). The test therefore raises `BRIDGE_REQUEST_READ_TIMEOUT_MILLISECONDS` for itself only, so that it
/// does not depend on the load of the machine; the product's default stays 2 s.
#[test]
fn honest_big_documents_and_queries_pass() {
    let (greycat, calls) = fake_greycat(empty);
    let bridge = start(&patient(&greycat));
    // (the debug build parses JSON-LD ten times more slowly than the release build: smaller documents, still of
    // several MB)
    let lines = if cfg!(debug_assertions) {
        25_000
    } else {
        60_000
    };
    let triples: String = (0..lines).map(|i| format!("<http://example.org/s{i}> <http://example.org/p{}> \"an ordinary text value number {i}\"@en .\n", i % 20)).collect();
    let quads: String = (0..lines).map(|i| format!("<http://example.org/s{i}> <http://example.org/p> \"value {i}\" <http://example.org/g{}> .\n", i % 7)).collect();
    let mut xml = String::from(
        "<rdf:RDF xmlns:rdf=\"http://www.w3.org/1999/02/22-rdf-syntax-ns#\" xmlns:e=\"http://example.org/\">\n",
    );
    for i in 0..lines {
        xml.push_str(&format!("<rdf:Description rdf:about=\"http://example.org/s{i}\"><e:p{} xml:lang=\"en\">an ordinary text value number {i}</e:p{}></rdf:Description>\n", i % 20, i % 20));
    }
    xml.push_str("</rdf:RDF>");
    let json: Vec<String> = (0..lines).map(|i| format!("{{\"@id\":\"http://example.org/s{i}\",\"http://example.org/p{}\":{{\"@value\":\"an ordinary text value number {i}\",\"@language\":\"en\"}}}}", i % 20)).collect();
    let json = format!("[{}]", json.join(",\n"));
    for (name, route, kind, body) in [
        (
            "N-Triples",
            "/store?graph=http%3A%2F%2Fexample.org%2Fnt",
            "application/n-triples",
            triples.as_bytes(),
        ),
        (
            "Turtle",
            "/store?graph=http%3A%2F%2Fexample.org%2Fttl",
            "text/turtle",
            triples.as_bytes(),
        ),
        (
            "RDF/XML",
            "/store?graph=http%3A%2F%2Fexample.org%2Fxml",
            "application/rdf+xml",
            xml.as_bytes(),
        ),
        (
            "JSON-LD",
            "/store?graph=http%3A%2F%2Fexample.org%2Fjl",
            "application/ld+json",
            json.as_bytes(),
        ),
        ("N-Quads", "/store", "application/n-quads", quads.as_bytes()),
        (
            "N-Triples by /greycat/store",
            "/greycat/store?graph=http%3A%2F%2Fexample.org%2Fnt2",
            "application/n-triples",
            triples.as_bytes(),
        ),
    ] {
        let (status, said, took) = send(&bridge, route, kind, body);
        assert!(matches!(status, 201 | 204), "{name}: {status} {said}");
        println!(
            "{name} ({} bytes) -> {status} in {:.2} s",
            body.len(),
            took.as_secs_f64()
        );
    }
    assert_eq!(applied(&calls), 6);
    // a query of nearly 80 KiB made of ordinary patterns: parsed and computed
    let mut query = String::from("SELECT * WHERE {\n");
    while query.len() < 78 << 10 {
        query.push_str(
            "{ ?s <http://www.w3.org/2000/01/rdf-schema#label> \"an (ordinary) label !\" } UNION\n",
        );
    }
    query.push_str("{ ?s ?p ?o } }");
    let settings = [
        patient(&greycat),
        vec![
            ("BRIDGE_QUERY_COMPLEXITY_MAX", "0"),
            ("BRIDGE_QUERY_TREE_HEIGHT_MAX", "100000"),
        ],
    ]
    .concat();
    let unbounded = start(&settings);
    let (status, said, took) = send(
        &unbounded,
        "/sparql",
        "application/sparql-query",
        query.as_bytes(),
    );
    assert_eq!(status, 200, "{said}");
    println!(
        "query of {} bytes -> {status} in {:.2} s",
        query.len(),
        took.as_secs_f64()
    );
}

/// The text between RDF/XML tags is not between quotes. A guard that counted parentheses and negations in it would
/// refuse an honest document (more than 200 opening parentheses, or more than 10 `!(`). This text is never read as
/// SPARQL.
#[test]
fn text_between_rdf_xml_tags_is_never_read_as_sparql() {
    let (greycat, calls) = fake_greycat(empty);
    let bridge = start(&writer_settings(&greycat));
    let value = format!("{}{}", "(".repeat(300), "!(".repeat(30));
    let xml = format!(
        "<rdf:RDF xmlns:rdf=\"http://www.w3.org/1999/02/22-rdf-syntax-ns#\" xmlns:e=\"http://example.org/\"><rdf:Description rdf:about=\"http://example.org/s\"><e:p>{value}</e:p></rdf:Description></rdf:RDF>"
    );
    let (status, said, _) = send(
        &bridge,
        "/store?graph=http%3A%2F%2Fexample.org%2Fx",
        "application/rdf+xml",
        xml.as_bytes(),
    );
    assert!(matches!(status, 201 | 204), "{status} {said}");
    assert_eq!(applied(&calls), 1);
}

/// Everything a request reads, it reads before the bridge agrees (`protocol::read_ahead`): a parse done afterwards,
/// perhaps under the write lock, would leave its line in the log. Each way that reads is tried.
#[test]
fn everything_a_request_reads_is_read_before_the_bridge_agrees() {
    let (greycat, calls) = fake_greycat(empty);
    let served = document(
        b"<http://example.org/s> <http://example.org/p> \"v\" .\n".to_vec(),
        "application/n-triples",
    );
    let mut settings = writer_settings(&greycat);
    settings.extend([
        ("BRIDGE_PUBLIC_URL", "http://bridge.example/sparql"),
        ("BRIDGE_FEDERATION", "1"),
        ("BRIDGE_FEDERATION_INSTANCES", "http://127.0.0.1:9/sparql"),
        ("BRIDGE_TEST_FEDERATION_HTTP", "1"),
    ]);
    let mut bridge = start_with(&settings, Stdio::piped);
    // the error output is read as it comes: a full pipe would block the bridge's log
    let mut errors = bridge.child.stderr.take().unwrap();
    let written = std::thread::spawn(move || {
        let mut written = String::new();
        let _ = errors.read_to_string(&mut written);
        written
    });
    let multipart = b"--f\r\nContent-Type: text/turtle\r\n\r\n<http://example.org/a> <http://example.org/p> 1 .\r\n--f\r\nContent-Type: application/n-triples\r\n\r\n<http://example.org/b> <http://example.org/p> \"2\" .\r\n--f--\r\n";
    let update = format!(
        "INSERT DATA {{ <http://example.org/a> <http://example.org/p> 1 }} ; LOAD <{served}/doc.nt> INTO GRAPH <http://example.org/l>"
    );
    for (route, kind, body) in [
        (
            "/sparql",
            "application/sparql-query",
            b"SELECT * WHERE { ?s ?p ?o }".as_slice(),
        ),
        ("/sparql", "application/sparql-update", update.as_bytes()),
        (
            "/sparql",
            "application/x-www-form-urlencoded",
            b"update=DELETE+WHERE+%7B+%3Fs+%3Fp+%3Fo+%7D".as_slice(),
        ),
        (
            "/store?graph=http%3A%2F%2Fexample.org%2Fg",
            "text/turtle",
            b"<http://example.org/a> <http://example.org/p> 1 .".as_slice(),
        ),
        (
            "/store?graph=http%3A%2F%2Fexample.org%2Fg",
            "multipart/form-data; boundary=f",
            multipart.as_slice(),
        ),
        (
            "/store",
            "application/n-quads",
            b"<http://example.org/a> <http://example.org/p> \"1\" <http://example.org/g2> .\n"
                .as_slice(),
        ),
        (
            "/store",
            "text/turtle",
            b"<http://example.org/a> <http://example.org/p> 1 .".as_slice(),
        ),
        (
            "/greycat/store?graph=http%3A%2F%2Fexample.org%2Fg",
            "text/turtle",
            b"<http://example.org/a> <http://example.org/p> 1 .".as_slice(),
        ),
        (
            "/greycat/sparql",
            "application/sparql-query",
            b"SELECT * WHERE { SERVICE SILENT <http://127.0.0.1:9/sparql> { ?s ?p ?o } }"
                .as_slice(),
        ),
    ] {
        let (status, said, _) = send(&bridge, route, kind, body);
        // (the fake GreyCat does not compute the queries of the GreyCat-native architecture: 502, the parse took
        // place before)
        assert!(
            status < 300 || route == "/greycat/sparql",
            "{route} {kind}: {status} {said}"
        );
    }
    assert_eq!(applied(&calls), 6, "{:?}", calls.lock().unwrap());
    let (_, code) = log_of(bridge);
    let written = written.join().unwrap();
    assert!(
        !written.contains("read_ahead did not foresee it"),
        "{written}"
    );
    assert_eq!(code, Some(0), "{written}");
}

/// A read timeout that is not a number of milliseconds is refused at start-up.
#[test]
fn the_bridge_refuses_to_start_with_a_read_timeout_that_is_not_milliseconds() {
    let output = std::process::Command::new(env!("CARGO_BIN_EXE_oxigraph-bridge"))
        .env_clear()
        .env("GREYCAT_URL", "http://127.0.0.1:9")
        .env("PORT", "0")
        .env("BRIDGE_REQUEST_READ_TIMEOUT_MILLISECONDS", "2s")
        .output()
        .unwrap();
    let errors = String::from_utf8_lossy(&output.stderr);
    assert_eq!(output.status.code(), Some(2), "{errors}");
    assert!(
        errors.contains("BRIDGE_REQUEST_READ_TIMEOUT_MILLISECONDS"),
        "{errors}"
    );
}

/// A fake document server that serves `body` as `kind`, but slowly: one byte every `every` (nothing at all after the
/// headers if `every` is zero). Returns its address.
fn slow_document(body: Vec<u8>, kind: &'static str, every: Duration) -> String {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let url = format!("http://{}", listener.local_addr().unwrap());
    std::thread::spawn(move || {
        for stream in listener.incoming() {
            let Ok(mut stream) = stream else { continue };
            let body = body.clone();
            std::thread::spawn(move || {
                let mut reader = BufReader::new(stream.try_clone().unwrap());
                let mut line = String::new();
                while reader.read_line(&mut line).unwrap_or(0) > 0 && line != "\r\n" {
                    line.clear();
                }
                let _ = stream.write_all(format!("HTTP/1.1 200 OK\r\nContent-Type: {kind}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n", body.len()).as_bytes());
                for byte in &body {
                    if every.is_zero() {
                        std::thread::sleep(Duration::from_secs(600));
                    }
                    std::thread::sleep(every);
                    if stream.write_all(&[*byte]).is_err() {
                        return;
                    }
                }
            });
        }
    });
    url
}

/// Eight `LOAD` towards a slow server, from two clients, never take the read places: the write of another client
/// passes at once. The writes waiting for a document hold no more than half of the places, a client has only one
/// write at a time, the fetch happens under the request's deadline, and a server that is too slow is cut off (502: a
/// response from a third party).
#[test]
fn slow_load_documents_never_hold_the_reading_places() {
    let (greycat, calls) = fake_greycat(empty);
    let document = b"<http://example.org/s> <http://example.org/p> \"a value served slowly\" .\n"
        .repeat(10)
        .to_vec();
    let trickling = slow_document(
        document.clone(),
        "application/n-triples",
        Duration::from_secs(1),
    );
    let mute = slow_document(document, "application/n-triples", Duration::ZERO);
    let mut settings = writer_settings(&greycat);
    settings.extend([
        ("BRIDGE_TRUSTED_PROXIES", "1"),
        ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
        ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
        ("BRIDGE_CLIENT_CONCURRENCY_LIMIT", "0"),
        ("BRIDGE_REFUSED_CREDENTIALS_PER_MINUTE", "0"),
    ]);
    let bridge = start(&settings);
    // a LOAD lasts up to 45 s by design (see below): 60 s at most, below the 90 s timeout of this test
    let loading = |address: &str, served: &str, number: usize| {
        let started = Instant::now();
        let (status, said) = status_and_text(
            client::post(&format!("{}/sparql", bridge.url))
                .set("Content-Type", "application/sparql-update")
                .set("X-Forwarded-For", address)
                .timeout(Duration::from_secs(60))
                .send_string(&format!(
                    "LOAD <{served}/doc{number}.nt> INTO GRAPH <http://example.org/slow>"
                )),
        );
        (status, said, started.elapsed())
    };
    std::thread::scope(|scope| {
        // eight LOAD, four per client: one server that sends one byte per second, one that sends nothing
        let slow: Vec<_> = (0..8)
            .map(|number| {
                let (address, served) = if number % 2 == 0 {
                    ("10.19.3.1", trickling.clone())
                } else {
                    ("10.19.3.2", mute.clone())
                };
                let loading = &loading;
                scope.spawn(move || loading(address, &served, number))
            })
            .collect();
        // the first LOAD of each client waits for its document, in its compute process
        until("two LOAD wait for their document", || {
            children(bridge.child.id()) >= 2
        });
        // meanwhile, the write of another client passes at once
        let started = Instant::now();
        let (status, said) = status_and_text(
            client::post(&format!("{}/sparql", bridge.url))
                .set("Content-Type", "application/sparql-update")
                .set("X-Forwarded-For", "10.19.3.3")
                .send_bytes(HONEST_WRITE),
        );
        let honest = started.elapsed();
        assert_eq!(status, 200, "{said}");
        assert!(honest < Duration::from_secs(5), "{honest:?}");
        let mut cut = [0, 0];
        for (number, load) in slow.into_iter().enumerate() {
            let (status, said, took) = load.join().unwrap();
            println!(
                "slow LOAD {number} -> {status} in {:.2} s; honest write meanwhile -> 200 in {:.2} s",
                took.as_secs_f64(),
                honest.as_secs_f64()
            );
            // The LOAD of a client pass one by one, each cut off at ten seconds, by the minimum rate or by the
            // server's silence: never two minutes. Those whose turn does not come within the allowed wait (30 s)
            // receive 503, without having fetched anything.
            if status == 502 {
                assert!(
                    said.contains("the LOAD document could not be loaded")
                        && took < Duration::from_secs(45),
                    "LOAD {number} in {took:?}: {said}"
                );
                cut[number % 2] += 1;
            } else {
                assert!(
                    status == 503
                        && said.contains("another write from this client")
                        && took < Duration::from_secs(35),
                    "LOAD {number} in {took:?}: {status} {said}"
                );
            }
        }
        assert!(cut[0] >= 2 && cut[1] >= 2, "{cut:?}");
    });
    assert_eq!(applied(&calls), 1);
}

/// A fake document server that sends `burst` bytes in one go, then one byte per second for `trickle`, then closes the
/// connection before the announced end. Returns its address.
fn burst_then_trickle(burst: usize, trickle: Duration) -> String {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let url = format!("http://{}", listener.local_addr().unwrap());
    std::thread::spawn(move || {
        for stream in listener.incoming() {
            let Ok(mut stream) = stream else { continue };
            std::thread::spawn(move || {
                let mut reader = BufReader::new(stream.try_clone().unwrap());
                let mut line = String::new();
                while reader.read_line(&mut line).unwrap_or(0) > 0 && line != "\r\n" {
                    line.clear();
                }
                let _ = stream.write_all(format!("HTTP/1.1 200 OK\r\nContent-Type: application/n-triples\r\nContent-Length: {}\r\nConnection: close\r\n\r\n", burst + 1000).as_bytes());
                let _ = stream.write_all(&vec![b' '; burst]);
                let started = Instant::now();
                while started.elapsed() < trickle {
                    std::thread::sleep(Duration::from_secs(1));
                    if stream.write_all(b" ").is_err() {
                        return;
                    }
                }
            });
        }
    });
    url
}

/// The child processes of a process.
fn children(parent: u32) -> usize {
    let listed = std::process::Command::new("pgrep")
        .args(["-P", &parent.to_string()])
        .output()
        .unwrap();
    String::from_utf8_lossy(&listed.stdout)
        .split_whitespace()
        .count()
}

/// A write that waits for a `LOAD` document keeps its read place, with its place in the write queue and its compute
/// process. Otherwise, `LOAD` towards a server that sends 8 MiB then one byte every 5 s would fill the queue
/// (`BRIDGE_QUEUE_MAX`), and memory would no longer be bounded by `BRIDGE_CONCURRENT_REQUESTS`. Those that wait for a
/// document hold no more than half of the places: beyond that, 503 at once.
/// At scale: four places, a queue of eight, eight `LOAD` from eight clients.
#[test]
fn load_documents_in_waiting_neither_fill_the_queue_nor_hold_more_processes_than_the_reading_places()
 {
    let (greycat, calls) = fake_greycat(empty);
    let served = burst_then_trickle(2 << 20, Duration::from_secs(12));
    let mut settings = writer_settings(&greycat);
    settings.extend([
        ("BRIDGE_TRUSTED_PROXIES", "1"),
        ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
        ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
        ("BRIDGE_CLIENT_CONCURRENCY_LIMIT", "0"),
        ("BRIDGE_REFUSED_CREDENTIALS_PER_MINUTE", "0"),
        ("BRIDGE_CONCURRENT_REQUESTS", "4"),
        ("BRIDGE_QUEUE_MAX", "8"),
    ]);
    let bridge = start(&settings);
    let write = |address: &str, text: &str| {
        let started = Instant::now();
        let (status, said) = status_and_text(
            client::post(&format!("{}/sparql", bridge.url))
                .set("Content-Type", "application/sparql-update")
                .set("X-Forwarded-For", address)
                .send_string(text),
        );
        (status, said, started.elapsed())
    };
    std::thread::scope(|scope| {
        let loads: Vec<_> = (0..8)
            .map(|number| {
                let (write, served) = (&write, served.clone());
                scope.spawn(move || {
                    write(
                        &format!("10.20.2.{number}"),
                        &format!(
                            "LOAD <{served}/doc{number}.nt> INTO GRAPH <http://example.org/slow>"
                        ),
                    )
                })
            })
            .collect();
        // six LOAD are refused (half of the places already wait for a document); the other two wait for theirs
        until("six LOAD refused", || {
            loads.iter().filter(|load| load.is_finished()).count() >= 6
        });
        // no more compute processes than read places, and the write of another client passes at once
        let held = children(bridge.child.id());
        let (status, said, honest) =
            write("10.20.2.100", std::str::from_utf8(HONEST_WRITE).unwrap());
        println!(
            "8 slow LOAD: {held} compute processes for 4 read places; honest write -> {status} in {:.2} s",
            honest.as_secs_f64()
        );
        assert!(held <= 4, "{held} compute processes");
        assert!(
            status == 200 && honest < Duration::from_secs(5),
            "{status} in {honest:?}: {said}"
        );
        let answers: Vec<_> = loads.into_iter().map(|load| load.join().unwrap()).collect();
        // two LOAD wait for their document (half of the places); the other six are refused at once
        let busy = answers
            .iter()
            .filter(|(status, said, took)| {
                *status == 503
                    && said.contains("too many writes are already waiting for a LOAD document")
                    && *took < Duration::from_secs(3)
            })
            .count();
        let fetched = answers
            .iter()
            .filter(|(status, _, _)| *status == 502)
            .count();
        assert_eq!((busy, fetched), (6, 2), "{answers:?}");
    });
    assert_eq!(applied(&calls), 1);
}

/// The read timeout does not grow with what is read. A Turtle part of 58 KiB, whose 50,000-character prefix is
/// repeated 400 times, produces 57 MiB of triples in an instant. It buys no reading time for a quadratic JSON-LD in
/// the next part of the same upload: refused within the base timeout.
///
/// This upload reaches its highest memory early in its parsing, close to the default memory ceiling (256 MiB), under
/// macOS as under Linux. The peak varies from one process to the next, probably
/// because the tables of oxjsonld are randomly seeded in each process: each term of the context is removed then put
/// back, and the table of 60,000 terms grows more or less depending on the draw. Under load, it can exceed the
/// default memory ceiling: "500, too much memory", before the read timeout, which the test proves, can act. The
/// memory ceiling is raised to 512 MiB for this test: only the read timeout can refuse.
#[test]
fn triples_amplified_by_a_prefix_buy_no_reading_time() {
    let (greycat, calls) = fake_greycat(empty);
    let mut settings = writer_settings(&greycat);
    settings.push(("BRIDGE_REQUEST_MEMORY_MAX_MIB", "512"));
    let bridge = start(&settings);
    let prefix = format!("@prefix p: <http://example.org/{}> .\n", "a".repeat(50_000));
    let lines: String = (0..400)
        .map(|number| format!("p:s{number} p:p p:o{number} .\n"))
        .collect();
    let mut body = format!("--f\r\nContent-Type: text/turtle\r\n\r\n{prefix}{lines}\r\n--f\r\nContent-Type: application/ld+json\r\n\r\n").into_bytes();
    body.extend_from_slice(&context_bomb(60_000));
    body.extend_from_slice(b"\r\n--f--\r\n");
    let (status, said, took) = send(
        &bridge,
        "/store?graph=http%3A%2F%2Fexample.org%2Fprefix",
        "multipart/form-data; boundary=f",
        &body,
    );
    println!(
        "upload of {} bytes, Turtle with a repeated prefix then quadratic JSON-LD -> {status} in {:.2} s",
        body.len(),
        took.as_secs_f64()
    );
    assert!(
        status == 400 && said.contains("too costly to parse") && took < QUICKLY,
        "{status} in {took:?}: {said}"
    );
    assert_eq!(applied(&calls), 0);
}

/// Whitespace produces no triple: the read timeout does not grow with it. 100 MiB of whitespace in front of 10,000
/// repeated JSON-LD contexts are refused within the base timeout, by one `LOAD` as by six.
#[test]
fn padding_buys_no_reading_time() {
    let (greycat, calls) = fake_greycat(empty);
    let mut padded = vec![b' '; 100 << 20];
    padded.extend_from_slice(&context_bomb(10_000));
    let served = document(padded, "application/ld+json");
    let bridge = start(&writer_settings(&greycat));
    for loads in [1, 6] {
        let text: Vec<String> = (0..loads)
            .map(|number| {
                format!("LOAD <{served}/padded{number}.jsonld> INTO GRAPH <http://example.org/b{number}>")
            })
            .collect();
        let (status, said, took) = send(
            &bridge,
            "/sparql",
            "application/sparql-update",
            text.join(" ;\n").as_bytes(),
        );
        assert_eq!(status, 502, "{loads} LOAD: {said}");
        assert!(
            said.contains("too costly to parse")
                && said.contains("ms (BRIDGE_REQUEST_READ_TIMEOUT_MILLISECONDS"),
            "{loads} LOAD: {said}"
        );
        assert!(
            took < Duration::from_secs(if cfg!(debug_assertions) { 8 } else { 4 }),
            "{loads} LOAD: {took:?}"
        );
        println!(
            "{loads} LOAD padded with 100 MiB of whitespace -> {status} in {:.2} s",
            took.as_secs_f64()
        );
    }
    // through /store, likewise: 40 MiB of whitespace in front of the contexts
    let mut padded = vec![b' '; 40 << 20];
    padded.extend_from_slice(&context_bomb(10_000));
    let (status, said, took) = send(
        &bridge,
        "/store?graph=http%3A%2F%2Fexample.org%2Fpadded",
        "application/ld+json",
        &padded,
    );
    assert!(
        status == 400
            && said.contains("too costly to parse")
            && took < Duration::from_secs(if cfg!(debug_assertions) { 8 } else { 4 }),
        "{status} {took:?} {said}"
    );
    println!(
        "upload padded with 40 MiB of whitespace -> {status} in {:.2} s",
        took.as_secs_f64()
    );
    assert_eq!(applied(&calls), 0);
}

/// Splitting a multipart upload looks for a boundary chosen by the client. A byte-by-byte search, outside the timer or
/// under the write lock, would take tens of seconds for 41 MB and would get the write of another client refused. The
/// boundary is therefore 70 characters at most, the search is linear, and the split is done once, timed, before the
/// lock.
#[test]
fn a_multipart_deposit_is_cut_once_in_linear_time_before_the_lock() {
    let (greycat, calls) = fake_greycat(empty);
    let mut settings = writer_settings(&greycat);
    settings.extend([
        ("BRIDGE_TRUSTED_PROXIES", "1"),
        ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
        ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
    ]);
    let bridge = start(&settings);
    let deposit = |boundary: &str, body: Vec<u8>| {
        let url = format!(
            "{}/store?graph=http%3A%2F%2Fexample.org%2Fparts",
            bridge.url
        );
        let kind = format!("multipart/form-data; boundary={boundary}");
        std::thread::spawn(move || {
            let started = Instant::now();
            let (status, said) = status_and_text(
                client::post(&url)
                    .set("Content-Type", &kind)
                    .send_bytes(&body),
            );
            (status, said, started.elapsed())
        })
    };
    // a boundary of 71 characters: 400 before the body is read (the bridge still reads a little of it, without
    // going through it, so that the client sees its response: see `listen::drained`)
    let (status, said, took) = deposit(&"-".repeat(71), vec![b'-'; 1 << 20])
        .join()
        .unwrap();
    assert!(
        status == 400
            && said.contains("boundary of 71 bytes, 70 at most")
            && took < Duration::from_secs(3),
        "{status} {took:?} {said}"
    );
    // a boundary of 60,001 bytes: likewise
    let (status, said, _) = deposit(&format!("{}x", "-".repeat(60_000)), vec![b'-'; 1 << 20])
        .join()
        .unwrap();
    assert!(
        status == 400 && said.contains("70 at most"),
        "{status} {said}"
    );
    // 41 MB made of the start of a 70-character boundary, without the boundary itself: refused quickly, and an honest
    // write from another client passes meanwhile
    until("no compute process left from before", || {
        children(bridge.child.id()) == 0
    });
    let trapped = deposit(&format!("{}x", "-".repeat(69)), vec![b'-'; 41_000_000]);
    until("the trapped upload is split in its compute process", || {
        children(bridge.child.id()) >= 1
    });
    let (status, said, honest) = honest_write(&bridge);
    assert!(
        status == 200 && honest < Duration::from_secs(2),
        "{status} {honest:?} {said}"
    );
    let (status, said, took) = trapped.join().unwrap();
    assert!(
        status == 400
            && said.contains("boundary missing from the body")
            && took < Duration::from_secs(10),
        "{status} {took:?} {said}"
    );
    println!(
        "trapped multipart upload of 41 MB -> {status} in {:.2} s; honest write meanwhile -> 200 in {:.2} s",
        took.as_secs_f64(),
        honest.as_secs_f64()
    );
    // an honest multipart upload, boundary of 70 characters: written
    let boundary = "b".repeat(70);
    let body = format!(
        "--{boundary}\r\nContent-Type: text/turtle\r\n\r\n<http://example.org/a> <http://example.org/p> 1 .\r\n--{boundary}\r\nContent-Type: application/n-triples\r\n\r\n<http://example.org/b> <http://example.org/p> \"2\" .\r\n--{boundary}--\r\n"
    );
    let (status, said, _) = deposit(&boundary, body.into_bytes()).join().unwrap();
    assert!(matches!(status, 201 | 204), "{status} {said}");
    assert_eq!(applied(&calls), 2);
}

/// A fake document server that sends `body` compressed with gzip, with `Content-Encoding: gzip`, whether it is asked
/// to or not. Returns its address.
fn gzipped_document(body: Vec<u8>, kind: &'static str) -> String {
    let mut packer = flate2::write::GzEncoder::new(Vec::new(), flate2::Compression::default());
    packer.write_all(&body).unwrap();
    let packed = packer.finish().unwrap();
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
            let _ = stream.write_all(format!("HTTP/1.1 200 OK\r\nContent-Type: {kind}\r\nContent-Encoding: gzip\r\nContent-Length: {}\r\nConnection: close\r\n\r\n", packed.len()).as_bytes());
            let _ = stream.write_all(&packed);
        }
    });
    url
}

/// The read timeout is fixed. Whitespace gives size, a repeated Turtle prefix gives triples: together, 40 MiB of
/// whitespace and 400 lines with a prefix buy no reading time for a quadratic JSON-LD, by one upload as by two `LOAD`.
/// Refused within the base timeout.
///
/// This upload reaches its highest memory as soon as its first part is parsed, close to the default memory ceiling
/// (256 MiB). Under Linux, it can exceed it: "500, too much memory", before the read timeout, which the test
/// proves, can act.
/// The memory ceiling is raised to 512 MiB for this test: only the read timeout can
/// refuse.
#[test]
fn padding_and_a_repeated_prefix_together_buy_no_reading_time() {
    let (greycat, calls) = fake_greycat(empty);
    let mut settings = writer_settings(&greycat);
    settings.push(("BRIDGE_REQUEST_MEMORY_MAX_MIB", "512"));
    let bridge = start(&settings);
    let prefix = format!("@prefix p: <http://example.org/{}> .\n", "a".repeat(50_000));
    let lines: String = (0..400)
        .map(|number| format!("p:s{number} p:p p:o{number} .\n"))
        .collect();
    let mut padded = vec![b' '; 40 << 20];
    padded.extend_from_slice(format!("{prefix}{lines}").as_bytes());
    // through /store: both in the first part of an upload, the JSON-LD in the second
    let mut body = b"--f\r\nContent-Type: text/turtle\r\n\r\n".to_vec();
    body.extend_from_slice(&padded);
    body.extend_from_slice(b"\r\n--f\r\nContent-Type: application/ld+json\r\n\r\n");
    body.extend_from_slice(&context_bomb(60_000));
    body.extend_from_slice(b"\r\n--f--\r\n");
    let (status, said, took) = send(
        &bridge,
        "/store?graph=http%3A%2F%2Fexample.org%2Fpadded",
        "multipart/form-data; boundary=f",
        &body,
    );
    println!(
        "upload of {} bytes, whitespace and a repeated prefix then quadratic JSON-LD -> {status} in {:.2} s",
        body.len(),
        took.as_secs_f64()
    );
    assert!(
        status == 400 && said.contains("too costly to parse") && took < QUICKLY,
        "{status} in {took:?}: {said}"
    );
    // through two LOAD
    let first = document(padded, "text/turtle");
    let second = document(context_bomb(60_000), "application/ld+json");
    let text = format!(
        "LOAD <{first}/padded.ttl> INTO GRAPH <http://example.org/a> ;\nLOAD <{second}/contexts.jsonld> INTO GRAPH <http://example.org/b>"
    );
    let (status, said, took) = send(
        &bridge,
        "/sparql",
        "application/sparql-update",
        text.as_bytes(),
    );
    println!(
        "two LOAD, whitespace and a repeated prefix then quadratic JSON-LD -> {status} in {:.2} s",
        took.as_secs_f64()
    );
    assert!(
        status == 502 && said.contains("too costly to parse") && took < QUICKLY,
        "{status} in {took:?}: {said}"
    );
    assert_eq!(applied(&calls), 0);
}

/// The minimum rate of `LOAD` documents is measured over the last ten seconds, not as an average since the start. The
/// bridge reads no compressed document: 8 MiB of compressed whitespace fit in a few KiB on the network. A server that
/// sends everything in one go then falls silent is cut off in 10 to 20 s.
#[test]
fn a_load_document_is_paced_on_the_last_seconds_and_never_compressed() {
    let (greycat, calls) = fake_greycat(empty);
    let bridge = start(&writer_settings(&greycat));
    let load = |served: &str, name: &str| {
        let text = format!("LOAD <{served}/{name}> INTO GRAPH <http://example.org/slow>");
        send(
            &bridge,
            "/sparql",
            "application/sparql-update",
            text.as_bytes(),
        )
    };
    // 8 MiB in one go, then one byte per second for a minute: on average, more than 64 KiB per second until 128 s
    let (status, said, took) = load(
        &burst_then_trickle(8 << 20, Duration::from_secs(60)),
        "doc.nt",
    );
    println!(
        "LOAD of 8 MiB then one byte per second -> {status} in {:.2} s",
        took.as_secs_f64()
    );
    assert!(
        status == 502 && said.contains("too slowly") && took < Duration::from_secs(25),
        "{status} in {took:?}: {said}"
    );
    // a compressed document is refused, without being decompressed
    let (status, said, took) = load(
        &gzipped_document(vec![b' '; 8 << 20], "application/n-triples"),
        "doc.nt",
    );
    assert!(
        status == 502 && said.contains("compressed") && took < QUICKLY,
        "{status} in {took:?}: {said}"
    );
    // an ordinary document passes
    let (status, said, _) = load(
        &document(
            b"<http://example.org/s> <http://example.org/p> \"v\" .\n".to_vec(),
            "application/n-triples",
        ),
        "doc.nt",
    );
    assert_eq!(status, 200, "{said}");
    assert_eq!(applied(&calls), 1);
}

/// A `LOAD` address with a user name or a password, or outside `http` and `https`, is the client's mistake: 400, before
/// any request. A `LOAD` that fails returns, and a `LOAD SILENT` that fails writes to the log, the address without its
/// account, query or fragment (a signature may sit there): neither the responses nor the log ever show them.
#[test]
fn a_failed_load_never_shows_the_account_or_the_signature_of_its_address() {
    let (greycat, calls) = fake_greycat(empty);
    let mut bridge = start_with(&writer_settings(&greycat), Stdio::piped);
    // the error output is read as it comes: a full pipe would block the bridge's log
    let mut errors = bridge.child.stderr.take().unwrap();
    let written = std::thread::spawn(move || {
        let mut written = String::new();
        let _ = errors.read_to_string(&mut written);
        written
    });
    let compressed = gzipped_document(vec![b' '; 1024], "application/n-triples");
    let unreadable = document(b"not RDF at all\n".to_vec(), "application/n-triples");
    // a server that resets each connection: the document never comes. It keeps its port: another process that tries
    // to take it, as a server of a test running beside this one could, fails
    let resets = resetting();
    assert!(TcpListener::bind(resets).is_err(), "{resets} can be taken");
    let signed = "?sig=signature-mark#fragment-mark";
    let malformed =
        redirecting("https://storage.example/my file.nt?X-Signature=signature-mark".into());
    let to_resets = redirecting(format!("http://{resets}/doc.nt?sig=signature-mark"));
    let cases = [
        (
            "http://user:account-mark@127.0.0.1:9/doc.nt".to_owned(),
            "",
            400,
            "user name or a password",
        ),
        (
            "https://user@public.example/doc.nt?sig=signature-mark".to_owned(),
            "",
            400,
            "user name or a password",
        ),
        (
            "file:///etc/hosts".to_owned(),
            "",
            400,
            "only reads http and https",
        ),
        (
            "http://user:account-mark@127.0.0.1:9/doc.nt".to_owned(),
            "SILENT ",
            200,
            "update applied",
        ),
        (
            format!("{compressed}/doc.nt{signed}"),
            "",
            502,
            "compressed",
        ),
        (
            format!("{compressed}/doc.nt{signed}"),
            "SILENT ",
            200,
            "update applied",
        ),
        (
            format!("{unreadable}/doc.nt{signed}"),
            "",
            502,
            "unreadable document",
        ),
        (
            format!("{unreadable}/doc.nt{signed}"),
            "SILENT ",
            200,
            "update applied",
        ),
        (
            format!("http://{resets}/doc.nt{signed}"),
            "",
            502,
            "unreachable or refused",
        ),
        (
            format!("http://{resets}/doc.nt{signed}"),
            "SILENT ",
            200,
            "update applied",
        ),
        // a redirect to a malformed address: the HTTP client's error repeats the `Location`, signature included
        (
            format!("{malformed}/doc.nt"),
            "",
            502,
            "unreachable or refused",
        ),
        (
            format!("{malformed}/doc.nt"),
            "SILENT ",
            200,
            "update applied",
        ),
        // a redirect to a signed address that does not answer
        (
            format!("{to_resets}/doc.nt"),
            "",
            502,
            "unreachable or refused",
        ),
        (
            format!("{to_resets}/doc.nt"),
            "SILENT ",
            200,
            "update applied",
        ),
    ];
    failed_loads_leave_no_mark(bridge, written, &cases);
    assert_eq!(applied(&calls), 0);
    // without BRIDGE_TEST_PRIVATE_LOAD_TARGETS, a private address is refused after its resolution
    let (greycat, calls) = fake_greycat(empty);
    let public_only: Vec<(&str, &str)> = writer_settings(&greycat)
        .into_iter()
        .filter(|(name, _)| *name != "BRIDGE_TEST_PRIVATE_LOAD_TARGETS")
        .collect();
    let mut bridge = start_with(&public_only, Stdio::piped);
    let mut errors = bridge.child.stderr.take().unwrap();
    let written = std::thread::spawn(move || {
        let mut written = String::new();
        let _ = errors.read_to_string(&mut written);
        written
    });
    let private = document(
        b"<http://example.org/s> <http://example.org/p> 1 .\n".to_vec(),
        "application/n-triples",
    );
    let cases = [
        (
            format!("{private}/doc.nt{signed}"),
            "",
            502,
            "unreachable or refused",
        ),
        (
            format!("{private}/doc.nt{signed}"),
            "SILENT ",
            200,
            "update applied",
        ),
    ];
    failed_loads_leave_no_mark(bridge, written, &cases);
    assert_eq!(applied(&calls), 0);
}

/// A fake server that answers every request with a redirect to `location`. Returns its address.
fn redirecting(location: String) -> String {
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
            let _ = stream.write_all(
                format!("HTTP/1.1 302 Found\r\nLocation: {location}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                    .as_bytes(),
            );
        }
    });
    url
}

/// A server that resets each connection once its request has arrived, unread: the `LOAD` gets no response. Returns
/// its address, which it keeps while the test lasts. A port drawn then closed, for a refused connection, could be
/// taken by a server of another test running beside this one, whose answer would replace the failure ("unknown
/// document format"). No port can be both kept and refused on Linux and on macOS alike: macOS answers a connection to
/// a port bound without listening with silence, not a refusal, and the `LOAD` then waits 10 s.
fn resetting() -> std::net::SocketAddr {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let address = listener.local_addr().unwrap();
    std::thread::spawn(move || {
        for stream in listener.incoming() {
            let Ok(stream) = stream else { continue };
            // closed with its request unread: the system sends a reset, not an end of stream
            let _ = stream.peek(&mut [0]);
        }
    });
    address
}

/// Sends each `LOAD` of `cases` (address, `SILENT ` or not, expected status, text of the response), then stops the
/// bridge: no response and no line of its log (`out`, and `errors` read as it comes) shows a `-mark`, and each failed
/// `LOAD SILENT` has its line, with the address in its logged form.
fn failed_loads_leave_no_mark(
    bridge: Bridge,
    errors: std::thread::JoinHandle<String>,
    cases: &[(String, &str, u16, &str)],
) {
    for (address, silent, expected, says) in cases {
        let text = format!("LOAD {silent}<{address}> INTO GRAPH <http://example.org/g>");
        let (status, said, _) = send(
            &bridge,
            "/sparql",
            "application/sparql-update",
            text.as_bytes(),
        );
        assert!(
            status == *expected && said.contains(says),
            "{text}: {status} {said}"
        );
        assert!(!said.contains("-mark"), "{text}: {said}");
    }
    let (out, code) = log_of(bridge);
    let written = format!("{out}{}", errors.join().unwrap());
    assert_eq!(code, Some(0), "{written}");
    assert!(!written.contains("-mark"), "{written}");
    // each failed LOAD SILENT is in the log, with its address in its logged form
    for (address, silent, _, _) in cases {
        if silent.is_empty() {
            continue;
        }
        let shown = address
            .split(['?', '#'])
            .next()
            .unwrap()
            .replace("user:account-mark@", "");
        assert!(
            written.contains(&format!("LOAD SILENT {shown}: document not loaded")),
            "{shown}: {written}"
        );
    }
}

/// A document server that serves `total` bytes of N-Triples whitespace at `per_second` bytes per second, above the
/// minimum rate: it is never cut off for being slow.
fn steady_document(total: usize, per_second: usize) -> String {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let url = format!("http://{}", listener.local_addr().unwrap());
    std::thread::spawn(move || {
        for stream in listener.incoming() {
            let Ok(mut stream) = stream else { continue };
            std::thread::spawn(move || {
                let mut reader = BufReader::new(stream.try_clone().unwrap());
                let mut line = String::new();
                while reader.read_line(&mut line).unwrap_or(0) > 0 && line != "\r\n" {
                    line.clear();
                }
                let _ = stream.write_all(format!("HTTP/1.1 200 OK\r\nContent-Type: application/n-triples\r\nContent-Length: {total}\r\nConnection: close\r\n\r\n").as_bytes());
                let mut sent = 0;
                while sent < total {
                    let part = (per_second / 10).min(total - sent);
                    if stream.write_all(&vec![b' '; part]).is_err() {
                        return;
                    }
                    sent += part;
                    std::thread::sleep(Duration::from_millis(100));
                }
            });
        }
    });
    url
}

/// The fetch of a `LOAD` document is cut off at 30 s. Otherwise, four clients whose server sends at the minimum rate
/// would hold the four `LOAD` places as long as they like. A document served at 96 KiB per second (above the minimum
/// rate) for more than 30 s receives 502 in 30 s, with the reason.
#[test]
fn a_load_document_is_fetched_in_thirty_seconds_at_most() {
    let (greycat, calls) = fake_greycat(empty);
    let bridge = start(&writer_settings(&greycat));
    let served = steady_document(6 << 20, 96 << 10);
    // the request lasts 30 s by design: 60 s at most, below the 90 s timeout of this test
    let (status, said, took) = send_within(
        &bridge,
        "/sparql",
        "application/sparql-update",
        format!("LOAD <{served}/doc.nt> INTO GRAPH <http://example.org/long>").as_bytes(),
        Duration::from_secs(60),
    );
    println!(
        "LOAD of 6 MiB served at 96 KiB per second -> {status} in {:.2} s: {said}",
        took.as_secs_f64()
    );
    assert!(
        status == 502
            && said.contains("30 s at most")
            && took >= Duration::from_secs(29)
            && took < Duration::from_secs(36),
        "{status} in {took:?}: {said}"
    );
    assert_eq!(applied(&calls), 0);
}

/// JSON-LD 1.1 with a type-scoped context: a context of `terms` terms, and `objects` objects of this type.
fn type_scoped_json_ld(terms: usize, objects: usize) -> Vec<u8> {
    let vocabulary: Vec<String> = (0..terms)
        .map(|i| format!("\"t{i}\":\"http://schema.example/t{i}\""))
        .collect();
    let nodes: Vec<String> = (0..objects)
        .map(|i| {
            format!(
                "{{\"@id\":\"http://example.org/p{i}\",\"@type\":\"Person\",\"name\":\"n{i}\",\"t1\":{i}}}"
            )
        })
        .collect();
    format!(
        "{{\"@context\":{{{},\"@version\":1.1,\"Person\":{{\"@id\":\"http://schema.example/Person\",\"@context\":{{\"name\":\"http://schema.example/name\"}}}}}},\"@graph\":[{}]}}",
        vocabulary.join(","),
        nodes.join(",")
    )
    .into_bytes()
}

/// The fixed read timeout refuses an honest JSON-LD 1.1 document of less than one megabyte, with a type-scoped
/// context: 2,700 terms (the size of the schema.org context) over 8,000 objects. The default timeout stays, but the
/// refusal names this form and the setting that lets it pass, by upload as by `LOAD`. That the same document passes
/// with the setting raised is `a_type_scoped_json_ld_passes_with_a_raised_read_timeout`.
#[test]
fn a_type_scoped_json_ld_refusal_names_the_form_and_the_setting() {
    let (greycat, calls) = fake_greycat(empty);
    let bridge = start(&writer_settings(&greycat));
    let body = type_scoped_json_ld(2_700, 8_000);
    let (status, said, took) = send(
        &bridge,
        "/store?graph=http%3A%2F%2Fexample.org%2Fh1",
        "application/ld+json",
        &body,
    );
    println!(
        "JSON-LD with a type-scoped context, {} bytes -> {status} in {:.2} s",
        body.len(),
        took.as_secs_f64()
    );
    assert!(
        status == 400
            && said.contains("type-scoped or property-scoped context")
            && said.contains("raise BRIDGE_REQUEST_READ_TIMEOUT_MILLISECONDS"),
        "{status}: {said}"
    );
    let served = document(body.clone(), "application/ld+json");
    let (status, said, _) = send(
        &bridge,
        "/sparql",
        "application/sparql-update",
        format!("LOAD <{served}/doc.jsonld> INTO GRAPH <http://example.org/h1>").as_bytes(),
    );
    assert!(
        status == 502
            && said.contains("type-scoped or property-scoped context")
            && said.contains("raise BRIDGE_REQUEST_READ_TIMEOUT_MILLISECONDS"),
        "{status}: {said}"
    );
    assert_eq!(applied(&calls), 0);
}

/// The type-scoped JSON-LD document of `a_type_scoped_json_ld_refusal_names_the_form_and_the_setting` passes once
/// `BRIDGE_REQUEST_READ_TIMEOUT_MILLISECONDS` is raised. Its honest parse takes 7 to 9 s alone on the 16-core Linux
/// x86_64 machine of the verification (release build), and more at the end of the suite, beside the heaviest tests:
/// inside another test, it can take the whole of a 30 s budget. It has its own test, with its own timeout
/// (.config/nextest.toml) and a wait for its response to match.
#[test]
fn a_type_scoped_json_ld_passes_with_a_raised_read_timeout() {
    let (greycat, calls) = fake_greycat(empty);
    let body = type_scoped_json_ld(2_700, 8_000);
    let patient = start(
        &[
            writer_settings(&greycat),
            vec![("BRIDGE_REQUEST_READ_TIMEOUT_MILLISECONDS", "600000")],
        ]
        .concat(),
    );
    let (status, said, took) = send_within(
        &patient,
        "/store?graph=http%3A%2F%2Fexample.org%2Fh1",
        "application/ld+json",
        &body,
        Duration::from_secs(100),
    );
    println!(
        "the same, BRIDGE_REQUEST_READ_TIMEOUT_MILLISECONDS=600000 -> {status} in {:.2} s",
        took.as_secs_f64()
    );
    assert!(matches!(status, 201 | 204), "{status}: {said}");
    assert_eq!(applied(&calls), 1);
}
