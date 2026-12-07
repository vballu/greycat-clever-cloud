"""Benchmarks the response time of several SPARQL endpoints on the same set of queries.

The protocol is described in extensions/sparql/docs/measurements.md. In short:
- for each query, the targets are queried one after the other, rather than one whole target after the other: whatever
  varies with the time of day affects every target the same way;
- a query with a parameter (`{x}`) takes another value at each run, in the same order for every target;
- each query first runs once with each of its values ("first": the target reads this data for the first time), then a
  fixed number of counted runs ("measured": the same values, already read);
- every answer is requested as CSV. Its number of rows and a hash of its sorted rows are recorded: two targets that do
  not return the same thing for the same query stand out;
- a query that answers no row at all on one of its first runs, or a single row whose cells are all 0 or empty (a
  `COUNT` on an empty graph), stops the benchmark: measuring an empty answer measures nothing. The usual cause is a
  default graph that is not the union of the graphs, or data not loaded. A query that may rightly answer nothing on
  some target says so in the query file, with `"may_be_empty": true`;
- then the queries run with several clients at once, for throughput;
- each client keeps its connection open: opening a connection is not measured with every query;
- on request, writes into a test graph (BENCHMARK_WRITES=1), then a long query (BENCHMARK_LONG_QUERY=1).

Settings, from the environment:
- BENCHMARK_TARGETS: `name=address` pairs separated by semicolons. The address is the endpoint's, path included. Never a
  public address: benchmarks go through the Network Group;
- BENCHMARK_<NAME>_USER, BENCHMARK_<NAME>_PASSWORD: the target's account, if it needs one;
- BENCHMARK_QUERIES_FILE: the query file. Required for the reads and the long queries: a query set is specific to a dataset,
  and the product ships none. A small example: extensions/sparql/docs/examples/example_queries.json. Each query has an `id`, a
  `family`, a `text`, and optionally `values` (for `{x}`), a `note`, and `may_be_empty` (`true`: an empty answer is
  accepted, for instance a predicate only one engine knows; `false` by default);
- BENCHMARK_RUNS: counted runs per query, 24 by default: two per value for twelve values;
- BENCHMARK_TIMEOUT_SECONDS: the longest a query may take, 120 by default. Beyond that, the run is a failure;
- BENCHMARK_CLIENTS: numbers of concurrent clients for throughput, `4,8` by default, 64 at most. Empty: no throughput run;
- BENCHMARK_FAMILIES: the query families to run, separated by commas. Empty: all of them, except the `long` family;
- BENCHMARK_SKIP_READS: `1` to run neither the reads nor the read throughput (writes or long query only);
- RESULTS_SUBFOLDER: the name of the results folder in the Cellar, under results/<TARGET_NAME>/. Defaults to `benchmark-<date>`.

The writes, off by default:
- BENCHMARK_WRITES: `1` to run them;
- BENCHMARK_<NAME>_WRITER_USER, BENCHMARK_<NAME>_WRITER_PASSWORD: the target's write account. Without it, the
  target is skipped, and this is reported;
- BENCHMARK_<NAME>_UPDATE_URL: the target's SPARQL update address. Defaults to the read address, where a last segment
  `query` becomes `update` (Oxigraph);
- BENCHMARK_<NAME>_STORE_URL: the target's Graph Store protocol address, for uploading a batch. Defaults to the read address,
  where the last segment becomes `store`;
- BENCHMARK_WRITE_CLIENTS: numbers of concurrent clients, `1,4,8` by default;
- BENCHMARK_WRITE_SECONDS: the duration of each write test, 20 seconds by default;
- BENCHMARK_WRITE_BATCH_TRIPLES: the number of triples in the batch uploaded in one request, 10,000 by default. 0: no batch.
Everything happens in the graph `urn:benchmark:graph-<name>-<target>`, where `<name>` is RESULTS_SUBFOLDER, created at the start,
emptied and dropped at the end.

The long query, off by default:
- BENCHMARK_LONG_QUERY: `1` to run the queries of the `long` family, once per target, one at a time;
- BENCHMARK_LONG_QUERY_TIMEOUT_SECONDS: the client timeout, 330 seconds by default;
- BENCHMARK_LONG_QUERY_THRESHOLD_SECONDS: the duration from which the query counts as long, 180 seconds by default.

The results: `measurements.csv` (one row per run), `throughput.csv` and `summary.md`, uploaded to the Cellar.
The writes add `writes.csv` and `correctness.csv`, the long query `long_query.csv`.
"""
import base64
import concurrent.futures
import http.client
import ipaddress
import re
import signal
import socket
import threading
import urllib.parse
import csv
import hashlib
import json
import os
import sys
import time
from pathlib import Path

import common

# The columns of the result files.
FIELDS = ["target", "query", "family", "phase", "run", "status", "seconds", "rows", "hash", "error"]
RATE_FIELDS = ["target", "clients", "queries", "failures", "seconds", "per_second", "median", "p95"]
WRITE_FIELDS = ["target", "test", "clients", "seconds", "sent", "acknowledged", "per_second", "median", "p95",
                "refused_409", "refused_429", "refused_503", "others", "reread", "gap", "detail"]
COUNTER_FIELDS = ["target", "clients", "sent", "acknowledged", "uncertain", "value", "values", "verdict"]
LONG_FIELDS = ["target", "query", "seconds", "status", "verdict", "message"]
# The family of long queries: never run with the others, neither in series nor for throughput.
LONG_FAMILY = "long"


def targets(text):
    """The targets of BENCHMARK_TARGETS: a list of (name, address)."""
    found = []
    for part in text.replace("\n", ";").split(";"):
        if part.strip():
            name, _, url = part.strip().partition("=")
            if not name or not url.startswith("http"):
                raise ValueError(f"unreadable target: {part.strip()} (expected name=address)")
            found.append((name.strip(), url.strip()))
    if not found:
        raise ValueError("BENCHMARK_TARGETS is empty")
    return found


# The host name endings that stay on a private network, whatever the installation: a Kubernetes cluster, the names
# reserved for internal use and for the machine itself. Those of an installation's private network are declared in
# BENCHMARK_PRIVATE_SUFFIXES.
PRIVATE_SUFFIXES = (".svc.cluster.local", ".internal", ".localhost")


def private_suffixes(text):
    """The name endings of BENCHMARK_PRIVATE_SUFFIXES, separated by commas, normalised to `.name.domain` in lower case.
    A name ending has at least two labels: declaring a whole top-level domain private (`io`, `.cloud`) would make
    every public name ending in it private. Any other form stops the benchmark before the first call."""
    found = []
    for item in (part.strip().lower() for part in str(text or "").split(",")):
        if not item:
            continue
        name = item[1:] if item.startswith(".") else item
        labels = name.split(".")
        if len(labels) < 2 or not all(label and all(c.isascii() and (c.isalnum() or c == "-") for c in label)
                                      and not label.startswith("-") and not label.endswith("-") for label in labels):
            raise SystemExit(f"BENCHMARK_PRIVATE_SUFFIXES: \"{item}\" is not a name ending of at least two labels, "
                             "such as .network.example (name endings separated by commas)")
        found.append("." + name)
    return found


def system_addresses(host):
    """The addresses the system gives a name. Empty if the name does not resolve."""
    try:
        return sorted({info[4][0] for info in socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)})
    except (OSError, UnicodeError):
        return []


def private_address(text):
    """True for a private or local IP address. An IPv4 address carried by an IPv6 address (`::ffff:a.b.c.d`, 6to4,
    Teredo) is judged for what it is."""
    address = ipaddress.ip_address(text.split("%", 1)[0])
    if address.version == 6:
        inner = address.ipv4_mapped or address.sixtofour or (address.teredo[1] if address.teredo else None)
        if inner is not None:
            address = inner
    return (address.is_private or address.is_loopback) and not address.is_global and not address.is_unspecified \
        and not address.is_multicast


def numeric_host(host):
    """The IPv4 address a host written as numbers designates for the system, or None if it is not a number.
    `http://184549377/`, `http://0x0b000001/`, `http://013.0.0.01/` and `http://11.1/` are the same public address
    (11.0.0.1, the first one after 10/8): with or without dots, they do not look like a domain name, and the system
    reads them."""
    if not host or not all(c in "0123456789abcdefABCDEFxX." for c in host) or not (host[0].isdigit()):
        return None
    try:
        return socket.inet_ntoa(socket.inet_aton(host))
    except OSError:
        return "0.0.0.0"  # nosec B104  # a value compared, never bound: a number the system cannot read


def is_public(url, private=(), resolve=None):
    """True for an address that may go through a shared load balancer of the platform: this script runs concurrent
    clients, and saturating a shared pool refuses the connections of other customers.
    A list of forbidden addresses can be bypassed by the way the address is written (capitals, trailing dot, account
    in the address, `?`, `#`), and it does not know the custom domains placed on the shared pool. The guard is
    therefore the other way round: an address is public unless its host, read by the URL parser and lower-cased, is
    recognised as private:
    - a private or local IP address;
    - a name without a dot (a service on the same network);
    - a name ending in one of the `PRIVATE_SUFFIXES`, or in one of `private` (BENCHMARK_PRIVATE_SUFFIXES).
    An unreadable address is public.
    A host written as a single number would pass for a name without a dot. Every way of writing an address (decimal,
    octal, hexadecimal, IPv6, IPv4 inside IPv6) is first brought back to the address the system reads. And a name
    recognised as private by its form still goes through the system resolver (`resolve`): if it resolves, all its
    addresses must be private. A name that does not resolve here is judged on its form."""
    if any(c.isspace() or ord(c) < 32 or c == "\\" for c in url):
        return True
    try:
        parts = urllib.parse.urlsplit(url)
        host = (parts.hostname or "").lower().rstrip(".")
        parts.port  # an unreadable port raises ValueError
    except ValueError:
        return True
    if parts.scheme not in ("http", "https") or not host:
        return True
    try:
        return not private_address(host)
    except ValueError:
        pass
    numeric = numeric_host(host)
    if numeric is not None:
        return not private_address(numeric)
    if not all(label and all(c.isascii() and (c.isalnum() or c in "-_") for c in label) for label in host.split(".")):
        return True
    # a name ending of a single label makes nothing private (see `private_suffixes`)
    declared = (s if s.startswith(".") else "." + s for s in (x.strip().lower() for x in private) if s)
    suffixes = (*PRIVATE_SUFFIXES, *(s for s in declared if s.count(".") >= 2))
    if "." in host and not host.endswith(suffixes):
        return True
    # private by its form: what the system makes of it has the last word
    return any(not private_address(address) for address in (resolve or system_addresses)(host))


def setting_key(name):
    """A target's name as it appears in the names of its settings."""
    return name.upper().replace("-", "_")


def account(name, env, role=""):
    """A target's Authorization header, or nothing. `role="WRITER_"`: its write account."""
    key = setting_key(name)
    password = env.get(f"BENCHMARK_{key}_{role}PASSWORD", "")
    if not password:
        return None
    pair = f"{env.get(f'BENCHMARK_{key}_{role}USER', '')}:{password}".encode()
    return "Basic " + base64.b64encode(pair).decode()


def expand(query, run):
    """The text of a query for one run: `{x}` takes that run's value."""
    values = query.get("values") or []
    if not values:
        return query["text"]
    return query["text"].replace("{x}", values[run % len(values)])


def answer_hash(body):
    """The number of data rows of a CSV answer, and a hash of those rows sorted.
    Row order does not count: two engines do not return the solutions in the same order."""
    lines = [line for line in body.decode("utf-8", "replace").replace("\r\n", "\n").split("\n")[1:] if line]
    digest = hashlib.sha256("\n".join(sorted(lines)).encode()).hexdigest()[:16]
    return len(lines), digest


def client_counts(env, name="BENCHMARK_CLIENTS", default="4,8"):
    """The numbers of concurrent clients for throughput (BENCHMARK_CLIENTS), read before the first query goes out:
    whole numbers between 1 and 64, separated by commas. Empty: no throughput run.
    The writes read theirs the same way (BENCHMARK_WRITE_CLIENTS)."""
    text = env[name] if name in env else default
    counts = []
    for part in text.split(","):
        if part.strip():
            try:
                counts.append(common.number({name: part}, name, None, 1, 64, whole=True))
            except SystemExit as e:
                raise SystemExit(f"{e} (in {text!r}; numbers separated by commas)") from e
    return counts


# A connection left idle longer than this is reopened before use: the bridge closes a kept connection after 10 s
# without a request (BRIDGE_HEADERS_TIMEOUT_SECONDS), and a request sent on a closed connection is lost.
IDLE_S = 5.0
KEPT = threading.local()


def hang_up():
    """Closes the connections kept by this thread."""
    for connection, _ in KEPT.__dict__.pop("open", {}).values():
        connection.close()


def call(url, body, headers, timeout=120, replay=True, clock=time.monotonic, method="POST"):
    """Sends a body to an address. Returns (status, body, seconds, response headers with lower-case names).
    The status is 0 when nothing answers in time.
    Each thread keeps one open connection per host: a throughput client pays for opening it only once, and the
    benchmark does not count opening a connection with every request.
    No redirect is followed: the address guard only judged the address written in BENCHMARK_TARGETS. A private target
    that redirects would send every request, and the whole throughput run, to an address never judged. The redirect
    is returned with its status.
    `replay`: a request sent on a kept connection the target had closed is replayed once on a fresh connection. For
    reads only: a write is never replayed, it may have been applied."""
    parts = urllib.parse.urlsplit(url)
    key = (parts.scheme, parts.hostname, parts.port)
    kept = KEPT.__dict__.setdefault("open", {})
    route = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    start = clock()
    for attempt in (0, 1):
        connection, last = kept.pop(key, (None, 0.0))
        if connection is not None and time.monotonic() - last > IDLE_S:
            connection.close()
            connection = None
        reused = connection is not None
        try:
            if reused:
                connection.timeout = timeout
                if connection.sock is not None:
                    connection.sock.settimeout(timeout)
            else:
                factory = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
                connection = factory(parts.hostname, parts.port, timeout=timeout)
            connection.request(method, route, body=body, headers=headers)
            response = connection.getresponse()
            content = response.read()
        except (OSError, http.client.HTTPException, ValueError) as e:
            if connection is not None:
                connection.close()
            if reused and replay and attempt == 0 and isinstance(e, (ConnectionError, http.client.BadStatusLine)):
                continue
            return 0, b"", clock() - start, {}
        kept[key] = (connection, time.monotonic())
        return response.status, content, clock() - start, {name.lower(): value for name, value in response.getheaders()}
    return 0, b"", clock() - start, {}


def ask(url, text, authorization=None, timeout=120, clock=time.monotonic):
    """Sends a query. Returns (status, body, seconds). The status is 0 when nothing answers in time."""
    headers = {"Content-Type": "application/sparql-query", "Accept": "text/csv"}
    if authorization:
        headers["Authorization"] = authorization
    status, body, seconds, _ = call(url, text.encode(), headers, timeout, clock=clock)
    return status, body, seconds


def measured(target, query, phase, run, text, send):
    """One run: the row of measurements.csv."""
    name, url, authorization = target
    status, body, seconds = send(url, text, authorization)
    lines, digest = answer_hash(body) if status == 200 else (0, "")
    # what the target says about a failure: without it, a bare status explains nothing
    error = "" if status == 200 else " ".join(body.decode("utf-8", "replace").split())[:300]
    return {"target": name, "query": query["id"], "family": query.get("family", ""), "phase": phase, "run": run,
            "status": status, "seconds": round(seconds, 4), "rows": lines, "hash": digest, "error": error}


def zero(cell):
    """True for a cell holding the number 0, however it is written (`0`, `0.0`, `0e0`)."""
    try:
        return float(cell) == 0
    except ValueError:
        return False


def emptiness(body):
    """What makes a CSV answer empty: "no row", "a single row of zeros" (a `COUNT` on an empty graph, an unbound `MAX`
    beside it), or None. A single row whose cells are all 0 or empty is empty."""
    lines = [line for line in body.decode("utf-8", "replace").replace("\r\n", "\n").split("\n")[1:] if line]
    if not lines:
        return "no row"
    if len(lines) == 1:
        cells = next(csv.reader(lines))
        if cells and all(not cell.strip() or zero(cell) for cell in cells):
            return "a single row of zeros"
    return None


def empty_answer(row, query, body):
    """The reason to stop on a first run that answered no row, or a single row whose values are all 0, or None. An
    empty answer is timed like any other, and would be published as a fast engine: the benchmark stops at the first
    one, unless the query file declares that this query may be empty (`may_be_empty`)."""
    if row["phase"] != "first" or row["status"] != 200 or query.get("may_be_empty") is True:
        return None
    what = emptiness(body)
    if what is None:
        return None
    return (f"query {query['id']} answered {what} on {row['target']} (first run {row['run']}): "
            "an empty answer measures nothing. Most likely, the target's default graph is not the union of the graphs "
            "(BRIDGE_UNION_DEFAULT_GRAPH=1 on the bridge, --union-default-graph for a standalone Oxigraph), or the "
            "data are not loaded. A query that may rightly answer nothing is declared with \"may_be_empty\": true "
            "in the query file")


def series(all_targets, queries, passes, send, record):
    """Runs each query on each target: once with each of its values, then the counted runs, which reuse the same
    values. The targets alternate at each run. `record(row)` records each run.
    A first run without any row, or with a single row of zeros, stops the series (`empty_answer`), once recorded."""
    answered = {}

    def kept(url, text, authorization):
        # the body of the last answer, for `empty_answer`: the row only keeps its count and its hash
        status, body, seconds = send(url, text, authorization)
        answered["body"] = body
        return status, body, seconds

    for query in queries:
        firsts = max(1, len(query.get("values") or []))
        for run in range(firsts + passes):
            phase = "first" if run < firsts else "measured"
            text = expand(query, run)
            for target in all_targets:
                row = measured(target, query, phase, run, text, kept)
                record(row)
                reason = empty_answer(row, query, answered["body"])
                if reason:
                    raise SystemExit(reason)


def percentile(values, share):
    """The nearest-rank percentile: the smallest value below which this share of the values falls."""
    ordered = sorted(values)
    if not ordered:
        return None
    rank = max(1, -(-len(ordered) * share // 100))
    return ordered[int(rank) - 1]


def throughput(target, queries, clients, send, clock=time.monotonic, seen=None):
    """A target's throughput: `clients` clients each run every query once, at the same time.
    Each client takes the parameter values from its own rank onwards, and keeps its connection open.
    `seen`: a dictionary that receives the number of failures per status (429 from the bridge's throttle, 0 without an
    answer)."""
    name = target[0]

    def client(index):
        try:
            return [measured(target, query, "throughput", index, expand(query, index), send) for query in queries]
        finally:
            hang_up()

    start = clock()
    with concurrent.futures.ThreadPoolExecutor(max_workers=clients) as pool:
        rows = [row for done in pool.map(client, range(clients)) for row in done]
    seconds = clock() - start
    good = [row["seconds"] for row in rows if row["status"] == 200]
    if seen is not None:
        for row in rows:
            if row["status"] != 200:
                seen[row["status"]] = seen.get(row["status"], 0) + 1
    return {"target": name, "clients": clients, "queries": len(rows), "failures": len(rows) - len(good),
            "seconds": round(seconds, 3), "per_second": round(len(good) / seconds, 2) if seconds > 0 else 0,
            "median": percentile(good, 50), "p95": percentile(good, 95)}


# The writes. Everything goes through `Writer`, which only writes into its test graph.
GRAPH_PREFIX = "urn:benchmark:graph-"
ACKNOWLEDGED = (200, 201, 204)
# The answers that do not say whether the write was applied: no answer, 502 and 504 from the bridge.
UNSURE = (0, 502, 504)
# The pause after a write refused without `Retry-After`: a target that refuses everything is not hammered.
REFUSED_PAUSE_S = 0.1
# Every IRI the benchmark writes lives under `urn:benchmark:`: its graphs, its counter and its triples.
COUNTER = "<urn:benchmark:counter> <urn:benchmark:value>"


def guarded(graph):
    """The name of a test graph, or a refusal. The tool only writes into a graph whose name starts with
    `urn:benchmark:graph-`: never into a data graph, whatever setting or error would lead there."""
    if not isinstance(graph, str) or not re.fullmatch(re.escape(GRAPH_PREFIX) + r"[A-Za-z0-9_.-]+", graph):
        raise ValueError(f"graph refused: {graph!r}. The tool only writes into a test graph, whose name starts with {GRAPH_PREFIX}")
    return graph


def target_graph(benchmark_name, name):
    """A target's test graph: `urn:benchmark:graph-<benchmark name>-<target>`."""
    return guarded(GRAPH_PREFIX + re.sub(r"[^A-Za-z0-9_.-]", "-", f"{benchmark_name}-{name}"))


def write_addresses(name, url, env):
    """A target's write addresses: (SPARQL updates, Graph Store protocol).
    The bridge takes reads and updates at the same address (`/sparql`, `/greycat/sparql`). Oxigraph reads through
    `/query` and writes through `/update`: a last segment `query` becomes `update`. Uploading a batch goes through the
    Graph Store protocol, next to the endpoint: the last segment becomes `store`.
    BENCHMARK_<NAME>_UPDATE_URL and BENCHMARK_<NAME>_STORE_URL give these addresses when they cannot be inferred."""
    parts = urllib.parse.urlsplit(url)
    head, _, last = parts.path.rpartition("/")
    key = setting_key(name)
    update = parts._replace(path=f"{head}/update", query="", fragment="").geturl() if last == "query" else url
    store = parts._replace(path=f"{head}/store", query="", fragment="").geturl()
    return env.get(f"BENCHMARK_{key}_UPDATE_URL") or update, env.get(f"BENCHMARK_{key}_STORE_URL") or store


def retry_after(headers):
    """The seconds of a `Retry-After`, 0 if it is absent or written other than in seconds."""
    text = str(headers.get("retry-after", "")).strip()
    return int(text) if text.isascii() and text.isdigit() else 0


def said(body):
    """What a target answered, on one line."""
    return " ".join(body.decode("utf-8", "replace").split())[:300]


class Writer:
    """A target's writes, into its test graph and nowhere else."""

    def __init__(self, name, read_url, update_url, store_url, authorization, graph, timeout=120, post=call):
        self.graph = guarded(graph)
        self.name, self.read_url, self.update_url, self.store_url = name, read_url, update_url, store_url
        self.authorization, self.timeout, self.post = authorization, timeout, post

    def headers(self, kind):
        headers = {"Content-Type": kind, "Accept": "text/csv"}
        if self.authorization:
            headers["Authorization"] = self.authorization
        return headers

    def update(self, text):
        """Sends a SPARQL update. Returns (status, message, seconds, wait requested by `Retry-After`).
        Refuses a text that does not name its graph with `GRAPH <…>`, or names another one than the test graph.
        A write is never replayed here. After a refusal, the client's connection is closed: the next write goes out
        on a fresh connection, which the target cannot have closed in the meantime."""
        named = re.findall(r"GRAPH\s*<([^>]*)>", text)
        if not named or any(graph != guarded(self.graph) for graph in named):
            raise ValueError(f"write refused: it does not target only the test graph {self.graph}")
        status, body, seconds, headers = self.post(self.update_url, text.encode(), self.headers("application/sparql-update"),
                                                   self.timeout, replay=False)
        if status not in ACKNOWLEDGED:
            hang_up()
        return status, said(body), seconds, retry_after(headers)

    def upload(self, document):
        """Uploads an N-Triples document into the test graph, through the Graph Store protocol. Returns (status,
        message, seconds)."""
        url = f"{self.store_url}?graph={urllib.parse.quote(guarded(self.graph), safe='')}"
        status, body, seconds, _ = self.post(url, document.encode(), self.headers("application/n-triples"), self.timeout, replay=False)
        return status, said(body), seconds

    def read(self, text):
        """A read, with the write account: the data rows of the CSV answer, or None if it fails."""
        status, body, _, _ = self.post(self.read_url, text.encode(), self.headers("application/sparql-query"), self.timeout)
        if status != 200:
            return None
        return [line for line in body.decode("utf-8", "replace").replace("\r\n", "\n").split("\n")[1:] if line]

    def count(self):
        """The number of triples in the test graph, or None if reading it back fails."""
        lines = self.read(f"SELECT (COUNT(*) AS ?n) {{ GRAPH <{self.graph}> {{ ?s ?p ?o }} }}")
        try:
            return int(lines[0]) if lines else None
        except ValueError:
            return None

    def counter_values(self):
        """The values the counter holds: only one when all is well. None if reading it back fails."""
        lines = self.read(f"SELECT ?v {{ GRAPH <{self.graph}> {{ {COUNTER} ?v }} }}")
        try:
            return None if lines is None else sorted(int(line) for line in lines)
        except ValueError:
            return None


def writes(writer, clients, seconds, text_of, clock=time.monotonic, sleep=time.sleep):
    """`clients` clients write at the same time, without pausing, for `seconds` seconds. `text_of(client, number)`
    gives the text of each write. Returns one (status, seconds) pair per write sent, and the first message of each
    refused status.
    A refused write is counted, not replayed: the client moves on to the next one. It first waits for what
    `Retry-After` asks, or a short moment without it, never beyond the end of the test."""
    end = clock() + seconds
    messages = {}

    def client(index):
        done, number = [], 0
        try:
            while clock() < end:
                status, message, took, wait = writer.update(text_of(index, number))
                done.append((status, round(took, 4)))
                number += 1
                if status not in ACKNOWLEDGED:
                    messages.setdefault(status, message)
                    pause = min(wait or REFUSED_PAUSE_S, end - clock())
                    if pause > 0:
                        sleep(pause)
        finally:
            hang_up()
        return done

    with concurrent.futures.ThreadPoolExecutor(max_workers=clients) as pool:
        sent = [one for done in pool.map(client, range(clients)) for one in done]
    return sent, messages


def write_rate(writer, clients, seconds, clock=time.monotonic, sleep=time.sleep):
    """A target's write throughput with `clients` clients: each write adds a distinct triple (`INSERT DATA`).
    Then the graph is read back: it has gained as many triples as acknowledged writes, and any gap is reported."""
    before = writer.count()
    start = clock()
    sent, messages = writes(writer, clients, seconds, lambda client, number: (
        f'INSERT DATA {{ GRAPH <{writer.graph}> {{ <urn:benchmark:d{clients}:c{client}:n{number}> <urn:benchmark:p> "v" }} }}'),
        clock, sleep)
    spent = clock() - start
    after = writer.count()
    good = [took for status, took in sent if status in ACKNOWLEDGED]
    refused = {}
    for status, _ in sent:
        if status not in ACKNOWLEDGED:
            refused[status] = refused.get(status, 0) + 1
    others = {status: count for status, count in refused.items() if status not in (409, 429, 503)}
    read = None if before is None or after is None else after - before
    detail = "; ".join(f"{status} × {count} ({messages.get(status, '')})" for status, count in sorted(others.items()))
    return {"target": writer.name, "test": "throughput", "clients": clients, "seconds": round(spent, 3), "sent": len(sent),
            "acknowledged": len(good), "per_second": round(len(good) / spent, 2) if spent > 0 else 0,
            "median": percentile(good, 50), "p95": percentile(good, 95), "refused_409": refused.get(409, 0),
            "refused_429": refused.get(429, 0), "refused_503": refused.get(503, 0), "others": sum(others.values()),
            "reread": "" if read is None else read, "gap": "" if read is None else read - len(good), "detail": detail}


def batch(writer, size):
    """Uploading a batch of `size` triples in one request, through the Graph Store protocol: its duration, then
    reading it back."""
    before = writer.count()
    document = "".join(f'<urn:benchmark:batch:{number}> <urn:benchmark:p> "{number}" .\n' for number in range(size))
    status, message, seconds = writer.upload(document)
    after = writer.count()
    good = size if status in ACKNOWLEDGED else 0
    read = None if before is None or after is None else after - before
    return {"target": writer.name, "test": "batch", "clients": 1, "seconds": round(seconds, 3), "sent": size, "acknowledged": good,
            "per_second": round(good / seconds, 2) if seconds > 0 else 0, "median": "", "p95": "",
            "refused_409": int(status == 409), "refused_429": int(status == 429), "refused_503": int(status == 503),
            "others": int(status not in ACKNOWLEDGED and status not in (409, 429, 503)),
            "reread": "" if read is None else read, "gap": "" if read is None else read - good,
            "detail": f"status {status}" + (f" ({message})" if message and status not in ACKNOWLEDGED else "")}


def counter(writer, clients, seconds, clock=time.monotonic, sleep=time.sleep):
    """Write correctness: `clients` clients increment the same counter by 1, with an update that reads then writes
    (`DELETE … INSERT … WHERE`). At the end, the counter equals the number of acknowledged updates, and holds only one
    value. A target that lets two updates read the same value loses some: this is reported."""
    graph = writer.graph
    status, message, _, _ = writer.update(f"INSERT DATA {{ GRAPH <{graph}> {{ {COUNTER} 0 }} }}")
    if status not in ACKNOWLEDGED:
        return {"target": writer.name, "clients": clients, "sent": 0, "acknowledged": 0, "uncertain": 0, "value": "", "values": "",
                "verdict": f"not measured: the counter could not be set (status {status}: {message})"}
    text = (f"DELETE {{ GRAPH <{graph}> {{ {COUNTER} ?v }} }} INSERT {{ GRAPH <{graph}> {{ {COUNTER} ?w }} }} "
            f"WHERE {{ GRAPH <{graph}> {{ {COUNTER} ?v }} BIND(?v + 1 AS ?w) }}")
    sent, _ = writes(writer, clients, seconds, lambda client, number: text, clock, sleep)
    good = sum(1 for status, _ in sent if status in ACKNOWLEDGED)
    unsure = sum(1 for status, _ in sent if status in UNSURE)
    values = writer.counter_values()
    if values is None:
        verdict, shown = "not checked: the counter could not be read back", ""
    elif values == [good]:
        verdict, shown = "correct", good
    elif len(values) == 1 and good < values[0] <= good + unsure:
        verdict, shown = f"correct if {values[0] - good} of the {unsure} updates without a sure answer were applied", values[0]
    else:
        shown = values[0] if len(values) == 1 else (f"{values[0]} to {values[-1]}" if values else "none")
        verdict = f"WRONG: {good} updates acknowledged, counter at {shown}" + (f", {len(values)} values at once" if len(values) != 1 else "")
    return {"target": writer.name, "clients": clients, "sent": len(sent), "acknowledged": good, "uncertain": unsure,
            "value": shown, "values": "" if values is None else len(values), "verdict": verdict}


def write_tests(writer, counts, seconds, size, log=lambda text: None, clock=time.monotonic, sleep=time.sleep):
    """All of a target's write tests, in its test graph: created at the start, emptied and dropped at the end, even
    if a test raises an error. Returns the throughput and batch rows, the counter row, and the target's state."""
    graph = writer.graph
    found = {"rates": [], "counter": None, "state": ""}
    skipped = ""
    try:
        for text in (f"DROP SILENT GRAPH <{graph}>", f"CREATE SILENT GRAPH <{graph}>"):
            status, message, _, _ = writer.update(text)
            if status not in ACKNOWLEDGED:
                skipped = f"skipped: the test graph could not be created (\"{text}\": status {status} {message})".replace(" )", ")")
                log(f"writes of {writer.name} {skipped}")
                break
        for clients in ([] if skipped else counts):
            rate = write_rate(writer, clients, seconds, clock, sleep)
            found["rates"].append(rate)
            log(f"writes of {writer.name} with {clients_of(clients)}: {rate['per_second']} acknowledged per second, "
                f"{rate['sent'] - rate['acknowledged']} refused, gap on reading back: {rate['gap']}")
        if size and not skipped:
            batch_row = batch(writer, size)
            found["rates"].append(batch_row)
            log(f"batch of {size} triples on {writer.name}: {batch_row['seconds']} s, {batch_row['detail']}")
        if counts and not skipped:
            found["counter"] = counter(writer, max(counts), seconds, clock, sleep)
            log(f"counter of {writer.name} with {max(counts)} clients: {found['counter']['verdict']}")
    finally:
        # The clean-up always runs, even after an error or a creation left without an answer: the tool never leaves
        # the test graph behind.
        left = []
        for text in (f"CLEAR SILENT GRAPH <{graph}>", f"DROP SILENT GRAPH <{graph}>"):
            try:
                status, message, _, _ = writer.update(text)
            except Exception as e:  # noqa: BLE001, the second clean-up step is attempted whatever happens to the first
                status, message = 0, str(e)
            if status not in ACKNOWLEDGED:
                left.append(f"\"{text}\": status {status} {message}".strip())
        hang_up()
        found["state"] = skipped or f"test graph {graph} emptied and dropped"
        if left and not skipped:
            found["state"] = f"WARNING: graph {graph} could not be dropped, drop it by hand ({'; '.join(left)})"
            log(f"{writer.name}: {found['state']}")
    return found


def long_verdict(status, seconds, threshold, timeout):
    """What a long query showed, in one sentence."""
    if status == 0:
        if seconds >= timeout - 1:
            return f"no answer within {timeout:g} s: the client timeout cut it"
        return f"no answer: the connection failed or was cut after {seconds:.0f} s"
    if status == 200:
        if seconds >= threshold:
            return f"completed after more than {threshold:g} s"
        return f"completed in less than {threshold:g} s: too short for this test on this target"
    if seconds >= threshold:
        return f"cut by the service after more than {threshold:g} s: read the message"
    return f"refused before {threshold:g} s: this refusal is not the timeout"


def long_run(target, query, timeout, threshold, send=ask):
    """A long query on a target, once: its duration, its status, and what the target answered."""
    name, url, authorization = target
    status, body, seconds = send(url, expand(query, 0), authorization, timeout)
    lines = [line for line in body.decode("utf-8", "replace").replace("\r\n", "\n").split("\n")[1:] if line]
    message = (f"answer: {lines[0][:100]}" if lines else "") if status == 200 else said(body)
    return {"target": name, "query": query["id"], "seconds": round(seconds, 1), "status": status,
            "verdict": long_verdict(status, seconds, threshold, timeout), "message": message}


def timed(good, failed=0):
    """A cell of durations: median, 95th percentile in brackets, and the failures if any."""
    if not good:
        return "failed"
    return f"{percentile(good, 50):.3f} ({percentile(good, 95):.3f})" + (f"<br>{failed} failures" if failed else "")


def by_family(rows, phase, names):
    """A table of the reads of one phase: one row per target, one column per query family."""
    of_phase = [row for row in rows if row["phase"] == phase]
    families = list(dict.fromkeys(row["family"] for row in of_phase))
    out = ["| Target | " + " | ".join(families) + " |", "|---|" + "---|" * len(families)]
    for name in names:
        cells = []
        for family in families:
            mine = [row for row in of_phase if row["target"] == name and row["family"] == family]
            good = [row["seconds"] for row in mine if row["status"] == 200]
            cells.append(timed(good, len(mine) - len(good)) if mine else "")
        out.append(f"| {name} | " + " | ".join(cells) + " |")
    return out


def refusals(row):
    """The refusals of a write test, in plain words."""
    parts = [f"{row[key]} refused with {status}" for key, status in (("refused_409", 409), ("refused_429", 429), ("refused_503", 503)) if row[key]]
    if row["others"]:
        parts.append(f"{row['others']} other answers: {row['detail']}".replace("|", "/"))
    return ", ".join(parts) or "no refusal"


def reread(row, what):
    """Reading back a write test, in plain words."""
    if row["reread"] == "":
        return "could not read back"
    gap = f"**gap of {row['gap']}**" if row["gap"] else "no gap"
    return f"read back: {row['reread']} triples for {row['acknowledged']} {what}, {gap}"


def clients_of(count):
    return f"{count} client" + ("s" if count > 1 else "")


def by_test(rows, rates, names, refused, written, longs):
    """The results of the test plan, test by test: one table per test, one row per target."""
    out = ["## Results by test", "", "One table per test, one row per target. Durations are in seconds.", ""]
    notes = {"first": ("Cold reads", "First read of each value, by query family: median, 95th percentile in brackets. "
                         "These reads are only \"cold\" if the target was restarted just before the benchmark."),
             "measured": ("Warm reads", "The same queries replayed with the same values, data already read: median, "
                        "95th percentile in brackets.")}
    for phase, (title, note) in notes.items():
        if any(row["phase"] == phase for row in rows):
            out += [f"### {title}", "", note, "", *by_family(rows, phase, names), ""]
    if rates:
        counts = list(dict.fromkeys(rate["clients"] for rate in rates))
        out += ["### Read throughput", "",
                "Successful queries per second, each client running every query once. Below: the median and the 95th "
                "percentile of one query, then the failed queries with their status (429: refused by the bridge's throttle; "
                "0: no answer).", "",
                "| Target | " + " | ".join(clients_of(count) for count in counts) + " |", "|---|" + "---|" * len(counts)]
        for name in names:
            cells = []
            for count in counts:
                rate = next((rate for rate in rates if rate["target"] == name and rate["clients"] == count), None)
                if rate is None:
                    cells.append("")
                    continue
                lines = [f"{rate['per_second']} per second", f"median {rate['median']}, 95th percentile {rate['p95']}"]
                if rate["failures"]:
                    seen = (refused or {}).get((name, count), {})
                    detail = ", ".join(f"{status}: {number}" for status, number in sorted(seen.items()))
                    lines.append(f"{rate['failures']} failures out of {rate['queries']}" + (f" ({detail})" if detail else ""))
                else:
                    lines.append("no failure")
                cells.append("<br>".join(lines))
            out.append(f"| {name} | " + " | ".join(cells) + " |")
        out.append("")
    if written:
        counts = list(dict.fromkeys(row["clients"] for found in written.values() for row in found["rates"] if row["test"] == "throughput"))
        batches = any(row["test"] == "batch" for found in written.values() for row in found["rates"])
        out += ["### Writes", "",
                "Each client adds one triple per request, without pausing, into the target's test graph. A refused write "
                "is counted, not replayed. Below: the median and the 95th percentile of an acknowledged write, the refusals, "
                "then the graph read back, which must have gained one triple per acknowledged write.", "",
                "| Target | " + " | ".join(clients_of(count) for count in counts) + (" | Batch in one request" if batches else "") + " | State |",
                "|---|" + "---|" * (len(counts) + int(batches) + 1)]
        for name in names:
            found = written.get(name)
            if found is None:
                continue
            cells = []
            for count in counts:
                row = next((row for row in found["rates"] if row["test"] == "throughput" and row["clients"] == count), None)
                cells.append("" if row is None else "<br>".join([
                    f"{row['per_second']} acknowledged per second", f"median {row['median']}, 95th percentile {row['p95']}",
                    refusals(row), reread(row, "acknowledged")]))
            if batches:
                row = next((row for row in found["rates"] if row["test"] == "batch"), None)
                cells.append("" if row is None else "<br>".join([
                    f"{row['sent']} triples in {row['seconds']} s", row["detail"].replace("|", "/"), reread(row, "uploaded")]))
            out.append(f"| {name} | " + " | ".join(cells) + f" | {found['state'].replace('|', '/')} |")
        correctness_rows = [found["counter"] for found in written.values() if found["counter"]]
        if correctness_rows:
            out += ["", "### Write correctness", "",
                    "Several clients increment the same counter by 1, at the same time. The counter must equal the number of "
                    "acknowledged updates, and hold only one value.", "",
                    "| Target | Clients | Acknowledged updates | Final counter value | Values held | Verdict |", "|---|---|---|---|---|---|"]
            for row in correctness_rows:
                out.append(f"| {row['target']} | {row['clients']} | {row['acknowledged']} | {row['value']} | {row['values']} | {row['verdict'].replace('|', '/')} |")
        out.append("")
    if longs:
        out += ["### Long query", "",
                "A query built to last, run once per target, one at a time. It completes, or the target cuts it and says "
                "why.", "",
                "| Target | Query | Duration (s) | Status | What the test shows | What the target answered |", "|---|---|---|---|---|---|"]
        for row in longs:
            out.append(f"| {row['target']} | {row['query']} | {row['seconds']} | {row['status']} | {row['verdict']} | {row['message'].replace('|', '/')} |")
        out.append("")
    return out


def summary(rows, rates, names, refused=None, written=None, longs=None):
    """The summary in Markdown. First one table per test, one row per target. Then the details of the reads: per
    query, each target's median and 95th percentile, and whether the answers agree."""
    out = ["# Triple store benchmark", "", *by_test(rows, rates, names, refused, written, longs)]
    if not rows:
        return "\n".join(out) + "\n"
    out += ["## Reads in detail, by query", "",
            "Median of the counted runs, 95th percentile in brackets, in seconds. \"failed\": no successful run.", "",
            "| Query | Family | " + " | ".join(names) + " | Rows | Same answers |", "|---|---|" + "---|" * (len(names) + 2)]
    queries = []
    for row in rows:
        if row["query"] not in queries:
            queries.append(row["query"])
    for query in queries:
        of_query = [row for row in rows if row["query"] == query and row["phase"] == "measured"]
        cells, answers = [], {}
        for name in names:
            mine = [row for row in of_query if row["target"] == name]
            good = [row["seconds"] for row in mine if row["status"] == 200]
            failed = len(mine) - len(good)
            if not good:
                cells.append("failed")
            else:
                cell = f"{percentile(good, 50):.3f} ({percentile(good, 95):.3f})"
                cells.append(cell + (f"<br>{failed} failures" if failed else ""))
            # agreement is judged run by run: same query, same parameter value
            answers[name] = {row["run"]: (row["rows"], row["hash"]) for row in mine if row["status"] == 200}
        shared = set.intersection(*(set(a) for a in answers.values())) if answers else set()
        agree = all(len({answers[name][run] for name in names}) == 1 for run in shared)
        # as many rows but not the same hash: usually the same data written differently (`2.0` and `2`)
        counted = all(len({answers[name][run][0] for name in names}) == 1 for run in shared)
        lines = sorted({answers[name][run][0] for name in names for run in shared})
        span = "" if not lines else (str(lines[0]) if len(lines) == 1 else f"{lines[0]} to {lines[-1]}")
        family = next((row["family"] for row in of_query), "")
        verdict = "not compared" if not shared else ("yes" if agree else ("same row count, written differently" if counted else "**no**"))
        out.append(f"| {query} | {family} | " + " | ".join(cells) + f" | {span} | {verdict} |")
    first = [row for row in rows if row["phase"] == "first"]
    if first:
        out += ["", "## First read of each value", "",
                "The first run of each parameter value: median, and the longest in brackets. "
                "It is only \"cold\" if the target has just restarted.", "",
                "| Query | " + " | ".join(names) + " |", "|---|" + "---|" * len(names)]
        for query in queries:
            cells = []
            for name in names:
                mine = [row for row in first if row["query"] == query and row["target"] == name]
                good = [row["seconds"] for row in mine if row["status"] == 200]
                if not mine:
                    cells.append("")
                elif not good:
                    cells.append(f"failed ({mine[0]['status']})")
                else:
                    failed = len(mine) - len(good)
                    cells.append(f"{percentile(good, 50):.3f} ({max(good):.3f})" + (f"<br>{failed} failures" if failed else ""))
            out.append(f"| {query} | " + " | ".join(cells) + " |")
    failures = {}
    for row in rows:
        if row["status"] != 200:
            key = (row["query"], row["target"], row["status"], row.get("error", ""))
            failures[key] = failures.get(key, 0) + 1
    if failures:
        out += ["", "## Failures", "", "| Query | Target | Status | Runs | What the target answered |", "|---|---|---|---|---|"]
        for (query, name, status, error), count in failures.items():
            out.append(f"| {query} | {name} | {status} | {count} | {error.replace('|', '/')} |")
    if rates:
        out += ["", "## Throughput", "", "Each client runs every query once.", "",
                "| Target | Clients | Queries | Failures | Duration (s) | Queries per second | Median (s) | 95th percentile (s) |",
                "|---|---|---|---|---|---|---|---|"]
        for rate in rates:
            out.append(f"| {rate['target']} | {rate['clients']} | {rate['queries']} | {rate['failures']} | {rate['seconds']} | "
                       f"{rate['per_second']} | {rate['median']} | {rate['p95']} |")
    return "\n".join(out) + "\n"


def say(text):
    """Writes a log line straight away: the automation application's output is not a terminal."""
    print(text, flush=True)


def main(env=os.environ, send=None, log=say):
    found = targets(env.get("BENCHMARK_TARGETS", ""))
    private = private_suffixes(env.get("BENCHMARK_PRIVATE_SUFFIXES", ""))
    # The writes have their own addresses: each goes through the same guard as the read addresses.
    with_writes = common.switch(env, "BENCHMARK_WRITES")
    written_at = {name: write_addresses(name, url, env) for name, url in found} if with_writes else {}
    public = [url for url in [url for _, url in found] + [url for pair in written_at.values() for url in pair] if is_public(url, private)]
    if public:
        raise SystemExit(f"public address refused: {public[0]}. Benchmarks go through the private network, never "
                         "through a shared load balancer. A private host of another form is declared in "
                         "BENCHMARK_PRIVATE_SUFFIXES (name endings, separated by commas).")
    all_targets = [(name, url, account(name, env)) for name, url in found]
    names = [name for name, _ in found]
    with_long = common.switch(env, "BENCHMARK_LONG_QUERY")
    without_reads = common.switch(env, "BENCHMARK_SKIP_READS")
    # The product ships no query set: a query set is specific to a dataset. Only the writes run without one.
    query_file = env.get("BENCHMARK_QUERIES_FILE", "").strip()
    if not query_file and (with_long or not without_reads):
        raise SystemExit("BENCHMARK_QUERIES_FILE: no query file. The reads and the long queries take their queries from it, "
                         "and the product ships none: a query set is specific to a dataset. A small example: "
                         "extensions/sparql/docs/examples/example_queries.json. Writes alone: BENCHMARK_SKIP_READS=1")
    try:
        queries = json.loads(Path(query_file).read_text()) if query_file else []
    except (OSError, ValueError) as error:
        raise SystemExit(f"BENCHMARK_QUERIES_FILE: {query_file} cannot be read ({error})") from None
    if not isinstance(queries, list) or not all(isinstance(query, dict) for query in queries):
        raise SystemExit(f"BENCHMARK_QUERIES_FILE: {query_file} is not a JSON array of queries")
    # every query names its id, its family (the tables are by family) and its text
    for required in ("id", "family", "text"):
        missing = [str(query.get("id", f"number {number + 1}")) for number, query in enumerate(queries)
                   if not isinstance(query.get(required), str) or not query[required].strip()]
        if missing:
            raise SystemExit(f"BENCHMARK_QUERIES_FILE: query {', '.join(missing)} has no \"{required}\" "
                             "(each query has an id, a family and a text)")
    # a `"may_be_empty": "yes"` would be read as false and stop the benchmark later, on a misleading message
    wrong = [str(query.get("id")) for query in queries if not isinstance(query.get("may_be_empty", False), bool)]
    if wrong:
        raise SystemExit("BENCHMARK_QUERIES_FILE: \"may_be_empty\" is true or false, nothing else "
                         f"(query {', '.join(wrong)})")
    # Long queries never run with the others: neither in series nor with several clients.
    long_queries = [query for query in queries if query.get("family") == LONG_FAMILY]
    queries = [query for query in queries if query.get("family") != LONG_FAMILY]
    families = [f.strip() for f in env.get("BENCHMARK_FAMILIES", "").split(",") if f.strip()]
    if families:
        # a misspelt family would keep no query: the benchmark would end without having measured anything, code 0
        known = sorted({query.get("family") for query in queries})
        unknown = [family for family in families if family not in known]
        if unknown:
            raise SystemExit(f"BENCHMARK_FAMILIES: family unknown to the query file: {', '.join(unknown)}. Known families: "
                             f"{', '.join(known)}. The \"{LONG_FAMILY}\" family is not requested here: BENCHMARK_LONG_QUERY=1")
        queries = [query for query in queries if query.get("family") in families]
    # Every setting is read before the first query goes out.
    clients_wanted = client_counts(env)
    passes = common.number(env, "BENCHMARK_RUNS", 24, 1, 100_000, whole=True)
    timeout = common.number(env, "BENCHMARK_TIMEOUT_SECONDS", 120.0, 0.1, 86_400)
    if with_long and not long_queries:
        # reported before the reads and the writes, not at the end of a benchmark that would otherwise succeed
        raise SystemExit(f"BENCHMARK_LONG_QUERY=1, but the query file has none of the \"{LONG_FAMILY}\" family")
    if without_reads:
        queries, clients_wanted = [], []
    if not queries and not with_writes and not with_long:
        raise SystemExit("nothing to benchmark: no reads (BENCHMARK_SKIP_READS, BENCHMARK_FAMILIES), no writes "
                         "(BENCHMARK_WRITES=1), no long query (BENCHMARK_LONG_QUERY=1)")
    write_counts = client_counts(env, "BENCHMARK_WRITE_CLIENTS", "1,4,8")
    write_seconds = common.number(env, "BENCHMARK_WRITE_SECONDS", 20.0, 0.1, 3600)
    batch_size = common.number(env, "BENCHMARK_WRITE_BATCH_TRIPLES", 10_000, 0, 1_000_000, whole=True)
    long_timeout = common.number(env, "BENCHMARK_LONG_QUERY_TIMEOUT_SECONDS", 330.0, 0.1, 86_400)
    long_threshold = common.number(env, "BENCHMARK_LONG_QUERY_THRESHOLD_SECONDS", 180.0, 0, 86_400)
    benchmark_name = env.get("RESULTS_SUBFOLDER") or time.strftime("benchmark-%Y-%m-%d-%H%M", time.gmtime())
    writers = {}
    for name, url in found if with_writes else []:
        authorization = account(name, env, "WRITER_")
        if authorization:
            writers[name] = Writer(name, url, *written_at[name], authorization, target_graph(benchmark_name, name), timeout)
    send = send or (lambda url, text, authorization: ask(url, text, authorization, timeout))
    work = Path(env.get("TMPDIR", "."))
    rows, rates, refused = [], [], {}
    log(f"benchmark: {len(queries)} queries, targets {', '.join(names)}, {passes} counted runs after a first read of each value")
    with open(work / "measurements.csv", "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS)
        writer.writeheader()

        def record(row):
            rows.append(row)
            writer.writerow(row)
            f.flush()
            if row["run"] == 0:
                log(f"{row['query']} on {row['target']}: first run in {row['seconds']} s, status {row['status']}")

        series(all_targets, queries, passes, send, record)
    for clients in clients_wanted:
        for target in all_targets:
            seen = {}
            rate = throughput(target, queries, clients, send, seen=seen)
            rates.append(rate)
            refused[(rate["target"], clients)] = seen
            log(f"throughput of {rate['target']} with {clients} clients: {rate['per_second']} queries per second, {rate['failures']} failures"
                + (f" ({', '.join(f'{status}: {number}' for status, number in sorted(seen.items()))})" if seen else ""))
    with open(work / "throughput.csv", "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=RATE_FIELDS)
        writer.writeheader()
        writer.writerows(rates)
    hang_up()
    written = {}
    if with_writes:
        # One target after the other: both architectures write into the same GreyCat, never at the same time here.
        for name in names:
            if name not in writers:
                written[name] = {"rates": [], "counter": None, "state": "skipped: no write account for this target"}
                log(f"writes of {name} skipped: no write account (BENCHMARK_{setting_key(name)}_WRITER_USER, "
                    f"BENCHMARK_{setting_key(name)}_WRITER_PASSWORD)")
                continue
            log(f"writes of {name} into graph {writers[name].graph}")
            written[name] = write_tests(writers[name], write_counts, write_seconds, batch_size, log)
        with open(work / "writes.csv", "w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=WRITE_FIELDS)
            writer.writeheader()
            writer.writerows(row for found_rows in written.values() for row in found_rows["rates"])
        with open(work / "correctness.csv", "w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=COUNTER_FIELDS)
            writer.writeheader()
            writer.writerows(found_rows["counter"] for found_rows in written.values() if found_rows["counter"])
    longs = []
    if with_long:
        # Only one long query at a time, never in parallel: one target after the other, in this single thread.
        for query in long_queries:
            for target in all_targets:
                log(f"long query {query['id']} on {target[0]}: waiting up to {long_timeout:g} s")
                row = long_run(target, query, long_timeout, long_threshold)
                longs.append(row)
                log(f"long query {query['id']} on {target[0]}: {row['seconds']} s, status {row['status']}, {row['verdict']}")
                hang_up()
        with open(work / "long_query.csv", "w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=LONG_FIELDS)
            writer.writeheader()
            writer.writerows(longs)
    (work / "summary.md").write_text(summary(rows, rates, names, refused, written, longs))
    return work


def upload_results(work, env=os.environ):
    """Uploads the result files to the Cellar, under results/<TARGET_NAME>/<RESULTS_SUBFOLDER>/: the usual three, and those of the
    writes and the long query when these tests ran."""
    import common

    benchmark_name = env.get("RESULTS_SUBFOLDER") or time.strftime("benchmark-%Y-%m-%d-%H%M", time.gmtime())
    prefix = common.results_prefix(run=benchmark_name)
    s3 = common.s3_client()
    for name in ("measurements.csv", "throughput.csv", "summary.md"):
        s3.upload_file(str(work / name), common.BUCKET, f"{prefix}/{name}")
    for name in ("writes.csv", "correctness.csv", "long_query.csv"):
        if (work / name).exists():
            s3.upload_file(str(work / name), common.BUCKET, f"{prefix}/{name}")
    return prefix


def stopped(number, frame):
    """A stop signal becomes an ordinary exit: the test graph clean-up runs before the end."""
    raise SystemExit(f"stop requested (signal {number})")


if __name__ == "__main__":
    # The automation application relays TERM to the task. Without this, Python dies on the spot and leaves the test
    # graph behind.
    signal.signal(signal.SIGTERM, stopped)
    folder = main()
    print(f"results uploaded to {upload_results(folder)}", flush=True)
    sys.exit(0)
