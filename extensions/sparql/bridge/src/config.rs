//! The bridge's production settings, read from the environment at start-up.
//!
//! Each setting has a default value. An unreadable value stops the bridge at start-up, with the name of the
//! variable: a mistyped production setting must not be replaced silently.
//!
//! | Variable | Default | Role |
//! |---|---|---|
//! | `BRIDGE_CONCURRENT_REQUESTS` | 8 | Requests handled at the same time. Further requests wait. |
//! | `BRIDGE_REQUEST_TIMEOUT_SECONDS` | 300 | Maximum duration of a request, in seconds. Beyond it: 504. 0: no limit. |
//! | `BRIDGE_GREYCAT_CALL_TIMEOUT_SECONDS` | 600 | Maximum duration of a call to GreyCat, in seconds. |
//! | `BRIDGE_GREYCAT_CALLS_MAX` | 200000 | Calls to GreyCat per request. Beyond it: 500. 0: no limit. The existence checks for the triples a write adds count one call per batch (`overlay::HELD_ROWS`). |
//! | `BRIDGE_TRIPLES_READ_MAX` | 50000000 | Triples read from GreyCat per request. Beyond it: 500. 0: no limit. |
//! | `BRIDGE_RESPONSE_MAX_MIB` | 64 | Maximum size of a response, in mebibytes. Beyond it: 500. The bridge holds a whole response in memory, and up to twice its size while it receives it from GreyCat: keep this value below a third of `BRIDGE_REQUEST_MEMORY_MAX_MIB`. |
//! | `BRIDGE_UPLOAD_MAX_MIB` | 48 | Maximum size of the body of a received request: a document written by `PUT` or `POST` on `/store`. Beyond it: 413, without reading anything. Writing a document takes about five times its size in the memory of its request (more than four for triples of 85 bytes or shorter): the bridge therefore never accepts a document larger than a fifth of `BRIDGE_REQUEST_MEMORY_MAX_MIB`, and logs that bound at start-up. A document below this size but made of very short triples can still exceed the memory: it receives 500 before any write, with the advice to send it in several parts. Also keep it below a quarter of `BRIDGE_PENDING_MEMORY_MAX_MIB`, which is one client's share. Any other body is a SPARQL text: see `BRIDGE_QUERY_TEXT_MAX_KIB`. |
//! | `BRIDGE_FETCHED_DOCUMENT_MAX_MIB` | 256 | Maximum size of a document read by `LOAD` or of a `SERVICE` response. |
//! | `BRIDGE_CLIENT_REQUESTS_PER_MINUTE` | 0 | Requests per minute and per client (account, otherwise address: whole IPv4, IPv6 per /64). Beyond it: 429. 0: off. |
//! | `BRIDGE_WRITE_MIB_PER_MINUTE` | 64 | Write volume quota per client (verified account, otherwise address: whole IPv4, IPv6 per /64), in mebibytes over any sliding minute: the body of each write (SPARQL update, `/store`, `/greycat/store`), at least 64 KiB, each `LOAD` document received, and beyond that the bytes of the triples the write makes GreyCat write or remove. Beyond it: 429 with `Retry-After`, the whole write is refused, nothing is written; a write larger than the whole quota: 413. Each client has its own window. The safety net against a full disk: see "How much storage writes take" in `docs/operations.md`. A decimal integer from 1 to 65,536; any other form, 0 included, stops start-up. |
//! | `BRIDGE_STORE_SIZE_POLL_SECONDS` | 15 | How often, in seconds, GreyCat's storage size is read (`diagnostic::storage_bytes`), exposed on `/metrics` (`bridge_greycat_store_bytes`). A decimal integer from 1 to 3,600; any other form stops start-up. |
//! | `BRIDGE_CLIENT_CONCURRENCY_LIMIT` | half of `BRIDGE_CONCURRENT_REQUESTS` | Requests being handled at the same time for one client. Beyond it: 429. 0: off. |
//! | `BRIDGE_CLIENT_CONNECTIONS_MAX` | 8 | Connections open at the same time for one client, counted per address (whole IPv4, IPv6 per /64). A connection counts from its first request to its closing, including while it is kept open between two requests; from its acceptance when it does not come from an admitted proxy (`BRIDGE_TRUSTED_PROXIES=0`, or an address outside the list of load balancers). After its client leaves, a write of the embedded Oxigraph architecture keeps its place until it ends, and a read of the embedded Oxigraph architecture is stopped. A read of the GreyCat-native architecture left to GreyCat gives its connection place back at once: `BRIDGE_CLIENT_CONCURRENCY_LIMIT` bounds this client while GreyCat computes it. Idle connections count too: honest clients that share an address (office, mobile operator) share these places. An IPv6 /48 holds four times as many, and at most a sixteenth of `BRIDGE_CONNECTIONS_MAX`, minus one. Beyond it: 429 at once, connection closed; when counted at acceptance, connection closed without a response. 0: no limit. |
//! | `BRIDGE_PENDING_MEMORY_MAX_MIB` | 512 | Memory the bridge keeps for received bodies and responses not yet sent, all clients together, from their reading to their sending, compression included. One client holds no more than a quarter of it: its verified account, otherwise its IPv4 address, or its /64 and its /48 in IPv6. The last eighth is reserved for takes of one mebibyte at most: large pending responses do not shut out ordinary responses. A large take without room is refused at once (503, `Retry-After: 2`): nothing waits in the bridge. A client that leaves a large response without reading it to the end is set aside for ten seconds, then twice as long at each repeat: its large takes do not raise the budget above a quarter of the room. When three responses are left this way within ten seconds, the last quarter of the room is kept for clients that read a large response to the end in the last ten minutes. When large takes have been refused for more than five seconds, sends that make no progress are cut, just enough to serve the latest take. A response larger than one client's share is refused for good: 500. A body: 413. |
//! | `BRIDGE_TOKENS_GREYCAT_NATIVE` | off | `1`: Biscuit tokens are admitted in the GreyCat-native architecture. Off, a token presented on `/greycat/…` receives 403. |
//! | `BRIDGE_TRUSTED_PROXIES` | 0 | Number of trusted proxies in front of the bridge. The proxy appends an address to the end of `X-Forwarded-For`: the client's address is read at this depth. The header is only believed from a connection that comes from a load balancer of the list: `CC_REVERSE_PROXY_IPS` on the platform, otherwise `BRIDGE_TRUSTED_PROXY_ADDRESSES`. Without either, 1 or more stops start-up. 0: the header is ignored; with `CC_REVERSE_PROXY_IPS` set, 0 stops start-up. Behind the platform's load balancer: 1. More than 1 stops start-up, except with `BRIDGE_TEST_LOCAL_TRUSTED_PROXIES=1` outside the platform: Request Flow is not supported in front of the bridge, because Varnish holds the port the private network also reaches, and talks to the bridge from `127.0.0.1`: a member of the private network would pass for the load balancer. |
//! | `BRIDGE_TRUSTED_PROXY_ADDRESSES` | none | Outside the platform only: the addresses the connections of trusted proxies come from, numeric IP addresses, or CIDR ranges (`192.0.2.0/24`), separated by commas. On Clever Cloud, the bridge takes the list the platform gives the instance in `CC_REVERSE_PROXY_IPS`, of the same form, at each start-up: set alongside it, this setting is ignored, and the start-up log records it: a hand-made copy, compared with the platform's list, would stop the bridge when the platform changes its load balancers and restarts the applications. Only a connection from an address of the list is believed on `X-Forwarded-For`. Any other connection (private network, WireGuard peer, other instance) is counted by its real address from its acceptance, and its `X-Forwarded-For` is ignored, without a refusal: otherwise, a member of the private network could write another client's address. Requires `BRIDGE_TRUSTED_PROXIES` of at least 1. In either list, these stop start-up, with the action to take: a range wider than a /16 in IPv4 or a /48 in IPv6 (load balancers are exact addresses), an unreadable address, a range whose address has bits outside the prefix, an empty item; and, except with `BRIDGE_TEST_LOCAL_TRUSTED_PROXIES=1`, an address of the machine itself (`127.0.0.0/8`, `::1`) or of a private network of the application: the subnet of a WireGuard interface of the machine (`wg…`, one per Network Group on the platform), at least the /16 that contains it in IPv4, read at start-up: a local relay or a member of the private network would pass for the load balancer there. A failed read of the interfaces also stops start-up. Other private addresses, `10.x` included, are admitted: the platform gives load balancers in `10.x`. Blanks around an item and duplicates are admitted. |
//! | `BRIDGE_REFUSED_CREDENTIALS_PER_MINUTE` | 30 | Passwords or tokens refused per minute and per address (an IPv4 address, or an IPv6 /64). Beyond it, the address receives 429 without anything being checked. The per-client rate applies if it is lower. 0: only the per-client rate counts. |
//! | `BRIDGE_REFUSED_CREDENTIALS_PER_MINUTE_48` | 120 | Passwords or tokens refused per minute within one IPv6 /48, all its /64s together. Beyond it, the whole /48 receives 429 without anything being checked. A hosting provider often gives a client a /48, that is 65,536 /64s: without this second count, the client could try 30 passwords per minute in each. Higher than `BRIDGE_REFUSED_CREDENTIALS_PER_MINUTE`, so that an honest client of the same /48 is not shut out by a single /64 that makes mistakes. A /64 that presented a valid password or token less than an hour ago is not held back by this count, only by its own: a closed /48 only closes the /64s that have proved nothing. 0: off. No effect in IPv4. |
//! | `BRIDGE_REQUEST_READ_TIMEOUT_MILLISECONDS` | 2000 | Read timeout of a request, measured by the clock: the time that reading its SPARQL text and its documents (body received by `/store`, splitting of a multipart upload, documents read by `LOAD`) may take, for the whole request, whatever the number of documents: nothing that is read extends it: blanks, a repeated prefix or a compressed document buy no extra time. The memory of a request (`BRIDGE_REQUEST_MEMORY_MAX_MIB`) bounds what it reads: whoever raises it also raises this timeout. Reading happens in the compute process, before the write lock and before any call to GreyCat; beyond the timeout, the process is stopped and the response is 400 ("the query is too costly to read"), or 502 for a `LOAD` document, served by a third party. Some forms take a time to read that doubles at each nesting level, or grows as the square of the size: the timeout stops them all, without guessing which. A decimal integer from 100 to 600,000; any other form stops start-up. |
//! | `BRIDGE_QUERY_TREE_HEIGHT_MAX` | 2000 | Maximum height of the tree of a parsed query, measured on its algebra. A list of conditions (`a || b || c`) gives a tree as high as the list is long, with no written nesting. Beyond it: 400. |
//! | `BRIDGE_QUERY_TEXT_MAX_KIB` | 64 | Maximum size of the text of a SPARQL query or update, in kibibytes. Beyond it: 413. With the stack of the worker threads (256 MiB), this is what bounds the parser's descent: 80 at most, the start-up refuses more. |
//! | `BRIDGE_REQUEST_MEMORY_MAX_MIB` | 256 | Maximum memory taken by a request while it is handled (sort, grouping, join, response being prepared). Beyond it: 500. 0: no limit. Set it so that `BRIDGE_CONCURRENT_REQUESTS` times this value fits in the instance's memory. |
//! | `BRIDGE_IRI_MAX_BYTES` | 4096 | Maximum length of a written IRI, in UTF-8 bytes: an IRI (graph name and datatype of a literal included), counted between its angle brackets, or the label of a blank node, counted after `_:`. A write that carries a longer one is refused in full before anything is sent to GreyCat: 400, nothing is written. Keep it equal to GreyCat's `TRIPLESTORE_IRI_MAX_BYTES`, which refuses in the same way. 4096 is well beyond real IRIs (DBpedia's are a few hundred bytes at most). The name of a graph lives in its `Graph` node, stored in blocks of 128 nodes, and the table of graphs has a numeric key (the hash of the name): 128 names at this bound make a 512 KiB block, very far from the 4.7 MB beyond which GreyCat 8.4 no longer returns the old copy of a block of nodes. A decimal integer from 256 to 16,384: 16,384 keeps a block of 128 names under 2 MiB. Any other form, 0 included, stops start-up. A read is not bounded: an overlong IRI in a query finds nothing. |
//! | `BRIDGE_TOKEN_MAX_KIB` | 8 | Maximum size of a Biscuit token presented to the bridge. Beyond it: 401, without computing anything. A token issued by the bridge's command is under 2 KB. |
//! | `BRIDGE_QUERY_COMPLEXITY_MAX` | 2000 | Maximum complexity of a parsed query: 16 points per triple pattern, 8 per path step, 1 per operator. Beyond it: 400. 0: no limit. |
//! | `BRIDGE_HEALTH_CHECK_TIMEOUT_SECONDS` | 5 | Maximum duration of the full health check (`/health`). |
//! | `BRIDGE_QUEUE_MAX` | 64 | Requests waiting for a worker thread. Beyond it: 503. |
//! | `BRIDGE_WRITE_LOCK_WAIT_SECONDS` | 30 | Maximum wait for the write lock of the embedded Oxigraph architecture (`/sparql`, `/store`), whose writes pass one at a time, including the time spent reading the write (it is read before the lock: `BRIDGE_REQUEST_READ_TIMEOUT_MILLISECONDS`), but not the wait for a `LOAD` document, which has its own bounds. A client has only one write at a time: its next writes wait their turn, and this wait counts too. Beyond it: 503 with `Retry-After`. No more pending writes than `BRIDGE_QUEUE_MAX`, and no more read-ahead writes waiting than `BRIDGE_CONCURRENT_REQUESTS`, at most half of which wait for a `LOAD` document: beyond that, 503 at once. 0: no wait. |
//! | `BRIDGE_WRITE_LOCK_HOLD_MAX_SECONDS` | 10 | Maximum duration of a write of the embedded Oxigraph architecture under the write lock: reading from GreyCat and computing the changes of an update, preparing an upload, then sending the changes to GreyCat, estimated before starting (40 µs per triple and 200 ns per byte: `isolate::SEND_MICROS_PER_TRIPLE`). Beyond it, nothing is written, the lock is released, and the response is 413 ("write too costly to compute under the lock", "write too large to be sent to GreyCat", or "write too long to apply in GreyCat"): sending the same write again would get the same refusal, it must be split or go through the loading tools. The bridge never cuts the send, a single call: the call carries the time left under the bound, and GreyCat stops it at that deadline without writing any of it: the send may last longer than estimated. Always below `BRIDGE_WRITE_LOCK_WAIT_SECONDS`, so that a write that arrives during this computation passes after it: equal or higher, it stops start-up, unless `BRIDGE_WRITE_LOCK_WAIT_SECONDS` is 0. A decimal integer from 1 to 86,400; any other form stops start-up. |
//! | `BRIDGE_TEST_PRIVATE_LOAD_TARGETS` | off | `1`: `LOAD` may target a private address or the machine itself. For tests only: without it, `LOAD` only goes out to public addresses. `SERVICE` only follows its list of instances. With `CC_REVERSE_PROXY_IPS`, `INSTANCE_ID` or `KUBERNETES_SERVICE_HOST` set, so on the platform or in a Kubernetes pod, it stops start-up; elsewhere, the bridge writes it to the start-up log. |
//! | `BRIDGE_FEDERATION` | off | `1`: `SERVICE` may query the instances of `BRIDGE_FEDERATION_INSTANCES`. Without this list, the bridge refuses to start: a federation open to any address does not exist. Read in `main.rs`. |
//! | `BRIDGE_FEDERATION_INSTANCES` | none | The instances `SERVICE` may query: full endpoint addresses, separated by commas. Compared exactly (scheme, host, port, path). Outside the private network (IPv4 in 10/8, 172.16/12, 192.168/16, 127/8, or a name in `BRIDGE_FEDERATION_PRIVATE_SUFFIXES`), in `https`. The `Authorization` header received by the bridge is never sent to them: the client gives the identity for each instance through the `SPARQL-Service-Authorization` header. Requires `BRIDGE_FEDERATION=1`. Read in `main.rs`. |
//! | `BRIDGE_FEDERATION_PRIVATE_SUFFIXES` | none | The name suffixes of the installation's private network, separated by commas, each in lower case, starting with a dot and with at least two labels (`.network.example`). An instance whose name ends with one of them may use `http`. Without it, only private IPv4 addresses may: an `http` instance designated by a name stops start-up. Any other form stops start-up. Requires `BRIDGE_FEDERATION=1`. Read in `main.rs`. |
//! | `BRIDGE_TEST_FEDERATION_HTTP` | off | `1`: an instance outside the private network may use `http`. For local tests only. Requires `BRIDGE_FEDERATION=1`. With `CC_REVERSE_PROXY_IPS`, `INSTANCE_ID` or `KUBERNETES_SERVICE_HOST` set, so on the platform or in a Kubernetes pod, it stops start-up; elsewhere, the bridge writes it to the start-up log: the identity a client gives for an instance would be sent unencrypted over http. |
//! | `BRIDGE_TEST_LOCAL_TRUSTED_PROXIES` | off | `1`: for tests only, do not set it in production. `BRIDGE_TRUSTED_PROXY_ADDRESSES` may admit an address of the machine itself or of a private network of the application, and `BRIDGE_TRUSTED_PROXIES` may exceed 1: the tests act as a load balancer from `127.0.0.1` or `::1`. Requires `BRIDGE_TRUSTED_PROXY_ADDRESSES`. With `CC_REVERSE_PROXY_IPS`, `INSTANCE_ID` or `KUBERNETES_SERVICE_HOST` set, so on the platform or in a Kubernetes pod, it stops start-up; elsewhere, the bridge writes it to the start-up log: in production, it would let a local relay or a member of the private network pass for the load balancer with nothing in the log to show it. |
//! | `BRIDGE_TEST_LAUNCH_REFUSALS` | absent | For tests only: the first N launches of compute processes (computing a request, reading a token) are refused as by a saturated system (`EAGAIN`), then the bridge serves as without it. It only refuses: 503 with `Retry-After`, nothing is written. A decimal integer from 1 to 100; any other form stops start-up. With `CC_REVERSE_PROXY_IPS`, `INSTANCE_ID` or `KUBERNETES_SERVICE_HOST` set, so on the platform or in a Kubernetes pod, it stops start-up. Read by `launch_refusals`. |
//! | `BRIDGE_FEDERATION_CALLS_PER_MINUTE` | 10 | Calls to another instance that a client has sent over any sliding minute, bursts included (verified account, otherwise address, IPv6 per /64), whatever the instance's response. Each send counts, before it leaves, including each repetition of a block. Beyond it: 429 before the next send, even in a `SILENT` block. Keep it below the `BRIDGE_REFUSED_CREDENTIALS_PER_MINUTE` of each called instance (30 by default). Integer from 1 to 1,000,000; any other form stops start-up. Requires `BRIDGE_FEDERATION=1`. |
//! | `BRIDGE_FEDERATION_CALLS_PER_MINUTE_48` | 20 | The same ceiling for a whole IPv6 /48, all its /64s together, for a client without an account. A hosting provider often gives a client a /48, that is 65,536 /64s: without this second count, the client would change /64 at each request and have as many calls sent as it liked. A client without an account gives no identity (`SPARQL-Service-Authorization` refused): keep it below the `BRIDGE_CLIENT_REQUESTS_PER_MINUTE` of each called instance, if set. No effect in IPv4, nor for a verified account. Integer from 1 to 1,000,000; any other form stops start-up. Requires `BRIDGE_FEDERATION=1`. |
//! | `BRIDGE_FEDERATION_SOLUTIONS_MAX` | 10000 | Federated query on `/greycat/sparql`: remote solutions written into the query sent to GreyCat, all blocks together. Beyond it: 502 (a response from the instance, not a client fault). Requires `BRIDGE_FEDERATION=1`. |
//! | `BRIDGE_FEDERATION_QUERY_TEXT_MAX_KIB` | 512 | Federated query on `/greycat/sparql`: maximum size of the rewritten text, in kibibytes. Keep it equal to GreyCat's `TRIPLESTORE_QUERY_TEXT_MAX_KIB`. Beyond it: 502, the size comes from the solutions returned by the instances. Requires `BRIDGE_FEDERATION=1`. |
//! | `BRIDGE_METRICS_LOCAL` | off | `1`: `/metrics` can be read without an account from the machine itself (local connection, without `X-Forwarded-For`). For the platform's collection agent, which reads `localhost`. Any other call requires an account. |
//! | `BRIDGE_LOG_FORMAT` | `json` | Form of the request log: `json` (one object per line) or `text`. |
//! | `BRIDGE_CORS_ORIGIN` | none | Origin admitted for calls from a browser (`*` for all). Without it: no CORS header. |
//! | `BRIDGE_METRICS_OPEN` | off | `1`: `/metrics` can be read without an account, for a collector on the private network. |
//! | `BRIDGE_CONNECTIONS_MAX` | 1000 | Connections open at the same time. Beyond it, a new connection is closed without a response. Keep it below the process's file descriptor limit. |
//! | `BRIDGE_HEADERS_TIMEOUT_SECONDS` | 10 | Maximum duration for reading the headers. A silent connection is closed after this timeout. |
//! | `BRIDGE_BODY_TIMEOUT_SECONDS` | 60 | Maximum duration for reading the body of a request. Beyond it: 408. |
//! | `BRIDGE_SEND_RATE_GRACE_SECONDS` | 30 | Time given to the send of a response before its rate is judged. After this time, a send behind the minimum rate (32 KiB per second) is cut. A client that reads nothing is cut after three times this timeout at most. |
//! | `BRIDGE_SEND_TIMEOUT_SECONDS` | 300 | Time within which a large response must leave: the rate required of a send is its size divided by this time, and never less than 32 KiB per second. |
//! | `BRIDGE_SHUTDOWN_GRACE_SECONDS` | 30 | At shutdown, time given to running requests to finish, including those whose client has left. After this time, each cut request and each response not sent in full has its line in the log. The exit code is 1 if anything is cut, or if the log lost lines. |
//! | `BRIDGE_REVOKED_LIST_REFRESH_SECONDS` | 30 | Interval between rereads of the list of revoked tokens, held by GreyCat. |
//! | `BRIDGE_LISTEN_ADDRESS` | `127.0.0.1` | IP address the bridge listens on, a numeric IPv4 or IPv6 address (no name). By default, the machine itself only. On Clever Cloud: `0.0.0.0`, the platform reaches the application through the instance's network interface. Any other form stops start-up. Read by `listen_address`. |
//! | `BRIDGE_PUBLIC_READ` | off | `1`: a bridge with tokens and no password account starts, to serve the public for reading. It then has no GreyCat write account (`GREYCAT_WRITE_USER`): nothing is written through it, with or without a token. Without this setting, a bridge with tokens and no account does not start: a request without anything would read, write and delete everything through it. Read by `open_with_tokens`. |
//! | `BRIDGE_INSTANCE_NAME` | none | The name of this database, chosen by the operator (`triplestore-a`): 1 to 64 characters among the lower-case letters a to z, the digits, `-` and `.`. Given to each token by the fact `instance(…)`, so that a token can be restricted to a single database. Mandatory when tokens are on (`BRIDGE_BISCUIT_PUBLIC_KEY` set): without it, the bridge does not start. Any other form also stops start-up. Read by `instance`. |

use std::time::Duration;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Config {
    pub workers: usize,
    /// `None`: no maximum duration.
    pub request_time: Option<Duration>,
    pub greycat_time: Duration,
    /// 0: no ceiling.
    pub calls_max: u64,
    /// 0: no ceiling.
    pub rows_max: u64,
    pub answer_max: u64,
    pub body_max: u64,
    pub document_max: u64,
    /// 0: no per-client rate.
    pub rate_per_minute: u64,
    /// 0: no per-client ceiling on simultaneous requests.
    pub client_running_max: u64,
    pub log_json: bool,
    pub cors_origin: Option<String>,
    pub metrics_open: bool,
    /// `/metrics` can be read without an account from the machine itself: for the platform's collection agent.
    pub metrics_local: bool,
    pub stop_time: Duration,
    pub revoked_every: Duration,
    pub trusted_proxies: usize,
    /// The addresses the connections of trusted proxies come from (`CC_REVERSE_PROXY_IPS` on the platform,
    /// otherwise `BRIDGE_TRUSTED_PROXY_ADDRESSES`): only a connection from one of them is believed on `X-Forwarded-For`.
    pub proxy_sources: Vec<Range>,
    /// `BRIDGE_TRUSTED_PROXY_ADDRESSES` is set alongside `CC_REVERSE_PROXY_IPS`, so ignored: logged at start-up.
    pub proxy_setting_ignored: bool,
    /// The list of load balancers comes from the platform (`CC_REVERSE_PROXY_IPS`).
    pub proxies_from_platform: bool,
    /// The application's private networks read from the machine at start-up (`private_networks`), outside which every
    /// admitted load balancer must fall: empty until `outside_private_networks` has received them.
    pub private_networks: Vec<(String, Range)>,
    /// The test setting `BRIDGE_TEST_LOCAL_TRUSTED_PROXIES=1` is set: logged at start-up.
    pub local_test: bool,
    /// The test setting `BRIDGE_TEST_PRIVATE_LOAD_TARGETS=1` is set: `LOAD` may read private addresses. Logged at start-up.
    pub private_load_targets: bool,
    /// The test setting `BRIDGE_TEST_FEDERATION_HTTP=1` is set: an instance outside the private network may use `http`.
    /// Logged at start-up.
    pub federation_http: bool,
    pub failures_per_minute: u64,
    /// Refusals allowed per minute within one IPv6 /48 (`BRIDGE_REFUSED_CREDENTIALS_PER_MINUTE_48`); 0: off.
    pub failures_per_48_per_minute: u64,
    /// Read timeout of a whole request, measured by the clock (`BRIDGE_REQUEST_READ_TIMEOUT_MILLISECONDS`).
    pub read_max: Duration,
    pub health_time: Duration,
    pub queue_max: usize,
    /// Maximum wait for the write lock of the embedded Oxigraph architecture.
    pub write_wait: Duration,
    /// Maximum duration of a write of the embedded Oxigraph architecture under the write lock, computation and estimated send (`BRIDGE_WRITE_LOCK_HOLD_MAX_SECONDS`).
    pub lock_max: Duration,
    /// Connections open at the same time. Beyond it, a new connection is closed without a response.
    pub connections_max: usize,
    /// Maximum duration for reading the headers of a request, and for waiting for the next request on a kept-open connection.
    pub head_time: Duration,
    /// Maximum duration for reading the body of a request. Beyond it: 408.
    pub body_time: Duration,
    /// Time during which the send of a response may make no progress. Beyond it, the connection is cut.
    pub write_time: Duration,
    /// Time within which a large response must leave: it sets the rate required of its send.
    pub send_time: Duration,
    /// Maximum size of the text of a SPARQL query or update, in bytes.
    pub text_max: usize,
    /// Maximum complexity of a parsed query, in points. 0: no limit.
    pub complexity_max: u64,
    /// Maximum height of the tree of a parsed query.
    pub tree_max: usize,
    /// Maximum memory taken by a request, in bytes. 0: no limit.
    pub memory_max: u64,
    /// Maximum size of a token presented to the bridge, in bytes.
    pub token_max: usize,
    /// Tokens are admitted in the GreyCat-native architecture (`/greycat/…` routes, or the whole bridge with `BRIDGE_ENGINE=greycat`).
    pub tokens_greycat_native: bool,
    /// Requests open at the same time for one client (body in progress and wait included). 0: no limit.
    pub open_per_client: u64,
    /// Bytes the bridge keeps in memory for received bodies and responses not yet sent.
    pub held_max: u64,
    /// Federated query of the GreyCat-native architecture: remote solutions written into the query, and size of the rewritten text in bytes.
    pub injected_max: usize,
    pub rewritten_max: usize,
    /// Calls to another instance that a client has sent per minute (`BRIDGE_FEDERATION_CALLS_PER_MINUTE`).
    pub federation_per_minute: u64,
    /// The same ceiling for a whole IPv6 /48, client without an account (`BRIDGE_FEDERATION_CALLS_PER_MINUTE_48`).
    pub federation_per_48_per_minute: u64,
    /// Maximum length of a written IRI or blank node label, in bytes (`BRIDGE_IRI_MAX_BYTES`).
    pub iri_max: usize,
    /// Bytes received for writing that a client may have counted over any sliding minute (`BRIDGE_WRITE_MIB_PER_MINUTE`).
    pub write_volume_per_minute: u64,
    /// How often GreyCat's storage size is read (`BRIDGE_STORE_SIZE_POLL_SECONDS`).
    pub storage_every: Duration,
    /// The bridge's GreyCat read account (`GREYCAT_USER`, `reader` by default).
    pub greycat_user: String,
    /// The default graph is the union of all graphs (`BRIDGE_UNION_DEFAULT_GRAPH=1`).
    pub union_default_graph: bool,
    /// The bridge's public address (`BRIDGE_PUBLIC_URL`), the base of relative IRIs.
    pub public_url: Option<String>,
    /// The whole bridge uses GreyCat's engine (`BRIDGE_ENGINE=greycat`).
    pub engine_greycat: bool,
    /// A bridge with tokens and no password account serves the public for reading (`BRIDGE_PUBLIC_READ=1`).
    pub public_read: bool,
    /// Each call to GreyCat is written to the log (`BRIDGE_TRACE_GREYCAT_CALLS=1`).
    pub trace_calls: bool,
    // No secret lives here: `Config` is `Debug`, and a password or a key would be written wherever it is printed. The
    // passwords, the accounts of `SPARQL_ACCOUNTS`, the token key and the revoked list are read in `main::build`,
    // as are the federation settings, read by `federation::Instances::read` and `federation::private_suffixes`.
    // `main::build` also reads `GREYCAT_URL`, before `Config`, and the account names that go with a password
    // (`GREYCAT_WRITE_USER`, `SPARQL_USER`, `SPARQL_WRITE_USER`); none of them has a default.
}

const MEBIBYTE: u64 = 1 << 20;

/// What writing a document takes in memory, as a multiple of its size: its parsed triples, then the body of the call
/// to GreyCat. The shorter the triples, the larger the multiple: it passes 4 for triples of 85 bytes. The accepted
/// body follows from this factor: without it, a 100 MiB document would not pass under 256 MiB of memory per request.
/// The factor is 5, not 4: with 4, a 63 MiB document of small triples would be accepted then refused with 500.
pub const DOCUMENT_TIMES: u64 = 5;

/// The largest `BRIDGE_QUERY_TEXT_MAX_KIB` the stack of the worker threads holds (`WORKER_STACK`, 256 MiB). The SPARQL
/// parser descends one level per opening brace or parenthesis, one byte each, even if never closed. In the optimised
/// build, the stack holds every form of nesting at this ceiling
/// (`protocol::tests::the_stack_holds_the_deepest_text_the_bridge_admits`). Without this ceiling, a text of 900,000
/// braces admitted by a raised setting would stop the whole bridge (stack overflow).
pub const TEXT_MAX_KIB_HELD: u64 = 80;

/// All the settings the bridge knows. A name that starts like a bridge setting and is not here stops start-up:
/// a typo does not leave the bridge running silently with the default value.
pub const KNOWN: &[&str] = &[
    "GREYCAT_URL",
    "GREYCAT_USER",
    "GREYCAT_PASSWORD",
    "GREYCAT_WRITE_USER",
    "GREYCAT_WRITE_PASSWORD",
    "SPARQL_USER",
    "SPARQL_PASSWORD",
    "SPARQL_WRITE_USER",
    "SPARQL_WRITE_PASSWORD",
    "SPARQL_ACCOUNTS",
    "BRIDGE_PUBLIC_URL",
    "BRIDGE_BISCUIT_PUBLIC_KEY",
    "BRIDGE_BISCUIT_REVOKED_IDS",
    "BRIDGE_REVOKED_LIST_REFRESH_SECONDS",
    "BRIDGE_CORS_ORIGIN",
    "BRIDGE_UNION_DEFAULT_GRAPH",
    "BRIDGE_FEDERATION",
    "BRIDGE_LOG_FORMAT",
    "BRIDGE_METRICS_OPEN",
    "BRIDGE_METRICS_LOCAL",
    "BRIDGE_ENGINE",
    "BRIDGE_TRACE_GREYCAT_CALLS",
    "BRIDGE_TEST_PRIVATE_LOAD_TARGETS",
    "BRIDGE_CONCURRENT_REQUESTS",
    "BRIDGE_REQUEST_TIMEOUT_SECONDS",
    "BRIDGE_GREYCAT_CALL_TIMEOUT_SECONDS",
    "BRIDGE_GREYCAT_CALLS_MAX",
    "BRIDGE_TRIPLES_READ_MAX",
    "BRIDGE_RESPONSE_MAX_MIB",
    "BRIDGE_UPLOAD_MAX_MIB",
    "BRIDGE_FETCHED_DOCUMENT_MAX_MIB",
    "BRIDGE_CLIENT_REQUESTS_PER_MINUTE",
    "BRIDGE_CLIENT_CONCURRENCY_LIMIT",
    "BRIDGE_TRUSTED_PROXIES",
    "BRIDGE_REFUSED_CREDENTIALS_PER_MINUTE",
    "BRIDGE_REFUSED_CREDENTIALS_PER_MINUTE_48",
    "BRIDGE_REQUEST_READ_TIMEOUT_MILLISECONDS",
    "BRIDGE_QUERY_TREE_HEIGHT_MAX",
    "BRIDGE_HEALTH_CHECK_TIMEOUT_SECONDS",
    "BRIDGE_QUEUE_MAX",
    "BRIDGE_CONNECTIONS_MAX",
    "BRIDGE_HEADERS_TIMEOUT_SECONDS",
    "BRIDGE_BODY_TIMEOUT_SECONDS",
    "BRIDGE_SEND_RATE_GRACE_SECONDS",
    "BRIDGE_SHUTDOWN_GRACE_SECONDS",
    "BRIDGE_QUERY_TEXT_MAX_KIB",
    "BRIDGE_QUERY_COMPLEXITY_MAX",
    "BRIDGE_REQUEST_MEMORY_MAX_MIB",
    "BRIDGE_TOKEN_MAX_KIB",
    "BRIDGE_CLIENT_CONNECTIONS_MAX",
    "BRIDGE_PENDING_MEMORY_MAX_MIB",
    "BRIDGE_TOKENS_GREYCAT_NATIVE",
    "BRIDGE_SEND_TIMEOUT_SECONDS",
    "BRIDGE_WRITE_LOCK_WAIT_SECONDS",
    "BRIDGE_WRITE_LOCK_HOLD_MAX_SECONDS",
    "BRIDGE_FEDERATION_INSTANCES",
    "BRIDGE_FEDERATION_SOLUTIONS_MAX",
    "BRIDGE_FEDERATION_QUERY_TEXT_MAX_KIB",
    "BRIDGE_TEST_FEDERATION_HTTP",
    "BRIDGE_FEDERATION_PRIVATE_SUFFIXES",
    "BRIDGE_INSTANCE_NAME",
    "BRIDGE_LISTEN_ADDRESS",
    "BRIDGE_PUBLIC_READ",
    "BRIDGE_FEDERATION_CALLS_PER_MINUTE",
    "BRIDGE_FEDERATION_CALLS_PER_MINUTE_48",
    "BRIDGE_TEST_LAUNCH_REFUSALS",
    "BRIDGE_TRUSTED_PROXY_ADDRESSES",
    "BRIDGE_TEST_LOCAL_TRUSTED_PROXIES",
    "BRIDGE_IRI_MAX_BYTES",
    "BRIDGE_WRITE_MIB_PER_MINUTE",
    "BRIDGE_STORE_SIZE_POLL_SECONDS",
];
/// The settings turned on with `1` and off with `0`: any other value stops start-up.
const FLAGS: &[&str] = &[
    "BRIDGE_UNION_DEFAULT_GRAPH",
    "BRIDGE_FEDERATION",
    "BRIDGE_METRICS_OPEN",
    "BRIDGE_METRICS_LOCAL",
    "BRIDGE_TRACE_GREYCAT_CALLS",
    "BRIDGE_TEST_PRIVATE_LOAD_TARGETS",
    "BRIDGE_TOKENS_GREYCAT_NATIVE",
    "BRIDGE_TEST_FEDERATION_HTTP",
    "BRIDGE_PUBLIC_READ",
    "BRIDGE_TEST_LOCAL_TRUSTED_PROXIES",
];
/// The settings that carry a secret or an account name: set but empty, they stop start-up. A secret the
/// platform could not resolve must not give a bridge open to everyone.
const NEVER_EMPTY: &[&str] = &[
    "GREYCAT_URL",
    "GREYCAT_USER",
    "GREYCAT_PASSWORD",
    "GREYCAT_WRITE_USER",
    "GREYCAT_WRITE_PASSWORD",
    "SPARQL_USER",
    "SPARQL_PASSWORD",
    "SPARQL_WRITE_USER",
    "SPARQL_WRITE_PASSWORD",
    "SPARQL_ACCOUNTS",
    "BRIDGE_BISCUIT_PUBLIC_KEY",
    "BRIDGE_INSTANCE_NAME",
    "BRIDGE_LISTEN_ADDRESS",
    "BRIDGE_TRUSTED_PROXY_ADDRESSES",
];

/// Checks the names and values of the environment that `Config::read` does not read itself. `Err`: the setting at
/// fault. A mistyped name (`BRIDGE_REQUESTS_TIMEOUT_SECONDS=5`) or a mistyped value (`BRIDGE_METRICS_OPEN=true`) is never
/// ignored silently.
pub fn checked_environment(
    variables: impl Iterator<Item = (String, String)>,
) -> Result<(), String> {
    for (name, value) in variables {
        // the issuer's private key has no business on the bridge: the bridge only verifies with the public key, and
        // would pass it to each of its compute processes
        if name == "BRIDGE_BISCUIT_PRIVATE_KEY" {
            return Err("BRIDGE_BISCUIT_PRIVATE_KEY: the issuer's private key must not be set on the bridge. It is only used by the \"token issue\" command, elsewhere.".into());
        }
        let ours = name.starts_with("BRIDGE_")
            || name.starts_with("SPARQL_")
            || name.starts_with("GREYCAT_");
        if ours && !KNOWN.contains(&name.as_str()) {
            return Err(format!(
                "{name}: setting unknown to the bridge (typo?). The settings are described at the top of config.rs."
            ));
        }
        if NEVER_EMPTY.contains(&name.as_str()) && value.trim().is_empty() {
            return Err(format!(
                "{name}: set but empty. Remove the setting, or give it its value."
            ));
        }
        if FLAGS.contains(&name.as_str()) && !["", "0", "1"].contains(&value.as_str()) {
            return Err(format!("{name}: \"{value}\" is neither 1 (on) nor 0 (off)"));
        }
        if name == "BRIDGE_ENGINE" && !["", "greycat", "oxigraph"].contains(&value.as_str()) {
            return Err(format!(
                "BRIDGE_ENGINE: \"{value}\" is neither greycat nor oxigraph"
            ));
        }
    }
    Ok(())
}
/// The name of this database (`BRIDGE_INSTANCE_NAME`), checked. Mandatory when tokens are on: a token must be able to be
/// restricted to a single database (zero trust policy, fact `instance(…)`), and a bridge without a name would silently
/// refuse every token restricted that way. Without tokens, it is optional. `variable` returns `None` for an absent or empty setting.
pub fn instance(variable: impl Fn(&str) -> Option<String>) -> Result<Option<String>, String> {
    match variable("BRIDGE_INSTANCE_NAME") {
        Some(name) => crate::tokens::instance_name(&name)
            .map(|name| Some(name.to_owned()))
            .map_err(|message| format!("BRIDGE_INSTANCE_NAME: {message}")),
        None if variable("BRIDGE_BISCUIT_PUBLIC_KEY").is_some() => Err(format!(
            "BRIDGE_INSTANCE_NAME missing: tokens are on (BRIDGE_BISCUIT_PUBLIC_KEY set) and each token must be able to be restricted to this database. \
             Give the name of the database, {}, for example BRIDGE_INSTANCE_NAME=triplestore-a.",
            crate::tokens::INSTANCE_FORM
        )),
        None => Ok(None),
    }
}

/// The bridge's listening IP address (`BRIDGE_LISTEN_ADDRESS`), checked. `127.0.0.1` by default: a bridge started without this
/// setting can only be reached from the machine itself. Only a numeric address is admitted (IPv4 or IPv6,
/// without brackets or name): a name would be resolved somewhere other than where one thinks. `variable` returns `None`
/// for an absent or empty setting.
pub fn listen_address(
    variable: impl Fn(&str) -> Option<String>,
) -> Result<std::net::IpAddr, String> {
    match variable("BRIDGE_LISTEN_ADDRESS") {
        None => Ok(std::net::IpAddr::V4(std::net::Ipv4Addr::LOCALHOST)),
        Some(text) => text.parse().map_err(|_| {
            format!("BRIDGE_LISTEN_ADDRESS: \"{text}\" is not a numeric IP address. Examples: 127.0.0.1 (the machine alone), 0.0.0.0 (all interfaces), ::1, ::.")
        }),
    }
}

/// The bridge's listening port (`PORT`, set by the platform), checked: a decimal integer from 0 to 65535, without a
/// leading zero. 8080 by default; 0 lets the system pick a free port, for tests. Fail fast: a mistyped port is refused
/// when the setting is read, not at listening time by a low-level message.
/// `variable` returns `None` for an absent or empty setting.
pub fn port(variable: impl Fn(&str) -> Option<String>) -> Result<u16, String> {
    let Some(text) = variable("PORT") else {
        return Ok(8080);
    };
    let digits = !text.is_empty()
        && text.len() <= 5
        && text.bytes().all(|b| b.is_ascii_digit())
        && (text == "0" || !text.starts_with('0'));
    match text.parse::<u16>() {
        Ok(port) if digits => Ok(port),
        _ => Err(format!(
            "PORT: \"{text}\" is not a port number: it must be a decimal integer from 0 to 65535"
        )),
    }
}

/// The number of first launches of compute processes the bridge refuses as a saturated system would
/// (`BRIDGE_TEST_LAUNCH_REFUSALS`), for tests. 0: absent. A decimal integer from 1 to 100; any other form stops
/// the start-up. Bounded: it never makes the bridge refuse more than these first requests, then the bridge serves as
/// without it. `variable` returns `None` for an absent or empty setting.
pub fn launch_refusals(variable: impl Fn(&str) -> Option<String>) -> Result<u64, String> {
    let Some(text) = variable("BRIDGE_TEST_LAUNCH_REFUSALS") else {
        return Ok(0);
    };
    let digits = !text.is_empty()
        && text.len() <= 3
        && text.bytes().all(|b| b.is_ascii_digit())
        && !text.starts_with('0');
    match text.parse::<u64>() {
        Ok(count) if digits && count <= 100 => Ok(count),
        _ => Err(format!(
            "BRIDGE_TEST_LAUNCH_REFUSALS: \"{text}\" is not a number of launches: it must be a decimal integer from 1 to 100. Test setting: do not set it in production."
        )),
    }
}

/// The bridge with tokens and no password account. A request without anything would read, write and delete a graph
/// through it, while the operator who turns tokens on believes they are required. This bridge does not start, except
/// with `BRIDGE_PUBLIC_READ=1` for a public read-only bridge: without a GreyCat write account, it never writes, even
/// with a token.
/// `tokens`: tokens are on; `open`: the bridge has no password account protecting reads;
/// `writable`: it has a GreyCat write account; `free`: `BRIDGE_PUBLIC_READ=1`.
pub fn open_with_tokens(
    tokens: bool,
    open: bool,
    writable: bool,
    free: bool,
) -> Result<(), String> {
    match (tokens && open, free) {
        (true, false) => Err("tokens are on (BRIDGE_BISCUIT_PUBLIC_KEY) but the bridge has no password account: a request without a token or an account would read, write and delete everything through it. \
             Set SPARQL_USER and SPARQL_PASSWORD (or SPARQL_ACCOUNTS) so that the token is required, or BRIDGE_PUBLIC_READ=1 for a public read-only bridge, without GREYCAT_WRITE_USER."
            .into()),
        (true, true) if writable => Err("BRIDGE_PUBLIC_READ=1 is a public read-only bridge: remove GREYCAT_WRITE_USER and GREYCAT_WRITE_PASSWORD, or set a password account (SPARQL_USER, SPARQL_PASSWORD) instead of BRIDGE_PUBLIC_READ.".into()),
        (false, true) => Err("BRIDGE_PUBLIC_READ=1 is only valid for a bridge with tokens (BRIDGE_BISCUIT_PUBLIC_KEY) and no password account: remove it.".into()),
        _ => Ok(()),
    }
}

/// A range of addresses: an address and the length of its prefix (32 or 128 for a single address).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Range {
    pub base: std::net::IpAddr,
    pub prefix: u8,
}

impl Range {
    /// Is the address in the range? An IPv6 address that carries an IPv4 (`::ffff:a.b.c.d`, listening on `::`) is
    /// compared as that IPv4.
    pub fn holds(&self, address: std::net::IpAddr) -> bool {
        use std::net::IpAddr::{V4, V6};
        let bits = |kept: u32, width: u32| {
            if kept == 0 {
                0
            } else {
                u128::MAX << (width - kept)
            }
        };
        match (self.base, address.to_canonical()) {
            (V4(base), V4(address)) => {
                let mask = bits(u32::from(self.prefix), 32);
                (u128::from(u32::from(base)) & mask) == (u128::from(u32::from(address)) & mask)
            }
            (V6(base), V6(address)) => {
                let mask = bits(u32::from(self.prefix), 128);
                (u128::from(base) & mask) == (u128::from(address) & mask)
            }
            _ => false,
        }
    }

    /// Do the two ranges share an address? One then contains the other.
    pub fn overlaps(&self, other: &Range) -> bool {
        Range {
            base: self.base,
            prefix: self.prefix.min(other.prefix),
        }
        .holds(other.base)
    }
}

/// Reads a numeric IP address, or a CIDR range. Strict form, so that a mistake does not make the bridge
/// believe `X-Forwarded-For` from a wider range than intended: an empty item, an unreadable address, a prefix outside
/// 1 to 32 (IPv4) or 1 to 128 (IPv6), or an address with bits outside the prefix (`10.0.0.5/16`) is refused. `Err`:
/// the item and the reason, without the setting's name.
fn range_of(element: &str) -> Result<Range, String> {
    let said = |why: &str| format!("\"{element}\" {why}");
    if element.is_empty() {
        return Err("an item is empty (extra comma?)".to_owned());
    }
    let (address, prefix) = element
        .split_once('/')
        .map_or((element, None), |(address, prefix)| (address, Some(prefix)));
    let base: std::net::IpAddr = address
        .parse()
        .map_err(|_| said("is not a numeric IP address"))?;
    if base.to_canonical() != base {
        return Err(said(&format!(
            "carries an IPv4: write {}",
            base.to_canonical()
        )));
    }
    let width = if base.is_ipv4() { 32 } else { 128 };
    let prefix = match prefix {
        None => width,
        Some(digits)
            if !digits.is_empty()
                && digits.len() <= 3
                && digits.bytes().all(|b| b.is_ascii_digit())
                && (digits == "0" || !digits.starts_with('0')) =>
        {
            digits
                .parse::<u8>()
                .map_err(|_| said("has an unreadable prefix"))?
        }
        Some(_) => return Err(said("has an unreadable prefix")),
    };
    if prefix == 0 || prefix > width {
        return Err(said(&format!(
            "has a prefix outside 1 to {width} (a /0 would believe X-Forwarded-For from everyone)"
        )));
    }
    // the range's address has no bit outside the prefix: it is the first address of the range
    let first = match base {
        std::net::IpAddr::V4(v4) => std::net::IpAddr::V4(
            (u32::from(v4) & (u32::MAX.checked_shl(u32::from(width - prefix)).unwrap_or(0))).into(),
        ),
        std::net::IpAddr::V6(v6) => std::net::IpAddr::V6(
            (u128::from(v6)
                & (u128::MAX
                    .checked_shl(u32::from(width - prefix))
                    .unwrap_or(0)))
            .into(),
        ),
    };
    if first != base {
        return Err(said(&format!(
            "has bits outside its prefix: write {first}/{prefix}"
        )));
    }
    Ok(Range { base, prefix })
}

/// The widest range both lists admit: a /16 in IPv4, a /48 in IPv6. Load balancers are exact addresses. Refusing
/// `/0` alone is not enough: two `/1` ranges would believe `X-Forwarded-For` from all of IPv4.
/// Kept for `CC_REVERSE_PROXY_IPS`: the platform gives exact addresses, so the bound refuses it nothing, and a list
/// that carried a wide range (a platform fault) would make the bridge believe `X-Forwarded-For` from a whole swathe of
/// the internet or of other clients' networks, which the overlap check against the application's private networks
/// alone does not see.
pub const WIDEST_V4: u8 = 16;
pub const WIDEST_V6: u8 = 48;

/// The variable in which Clever Cloud gives each instance the addresses of its load balancers, separated by commas.
/// The bridge reads it at each start-up: its presence also says that the bridge runs on the platform.
pub const PLATFORM_PROXIES: &str = "CC_REVERSE_PROXY_IPS";
/// The identifier the platform sets on every instance: with `CC_REVERSE_PROXY_IPS`, it shows the bridge runs on the
/// platform, where the test settings stop start-up.
pub const PLATFORM_INSTANCE: &str = "INSTANCE_ID";
/// The variable Kubernetes sets in every pod: the launcher and the GreyCat installer read it too, so that the three
/// recognise the same platforms.
pub const PLATFORM_POD: &str = "KUBERNETES_SERVICE_HOST";

/// The action to take when the platform's list is refused: it cannot be corrected by a bridge setting.
const PLATFORM_ADVICE: &str = "This list comes from the platform: the bridge does not know which load balancers to believe, and does not start. \
                               Notify Clever Cloud support with this message";

/// Reads a list of load balancers, `CC_REVERSE_PROXY_IPS` or `BRIDGE_TRUSTED_PROXY_ADDRESSES` (`setting`): numeric IP
/// addresses, or CIDR ranges, separated by commas, in the strict form of `range_of`, blanks around each item
/// admitted, duplicates counted once. A range wider than a /16 in IPv4 or a /48 in IPv6 also stops start-up. A `/0`
/// range would believe `X-Forwarded-For` from everyone. Each refusal states the action to take.
pub fn proxy_sources(setting: &str, text: &str) -> Result<Vec<Range>, String> {
    let advice = if setting == PLATFORM_PROXIES {
        PLATFORM_ADVICE
    } else {
        "Give numeric IP addresses or CIDR ranges, separated by commas (192.0.2.10,198.51.100.0/24)"
    };
    let mut ranges = Vec::new();
    for element in text.split(',').map(str::trim) {
        let range = range_of(element).map_err(|why| format!("{setting}: {why}. {advice}"))?;
        let widest = if range.base.is_ipv4() {
            WIDEST_V4
        } else {
            WIDEST_V6
        };
        if range.prefix < widest {
            return Err(format!(
                "{setting}: \"{element}\" is a range wider than a /{widest}. Load balancers are exact addresses. {advice}"
            ));
        }
        if !ranges.contains(&range) {
            ranges.push(range);
        }
    }
    Ok(ranges)
}

/// The ranges no list of load balancers admits, except with `BRIDGE_TEST_LOCAL_TRUSTED_PROXIES=1`. A connection from the
/// machine itself comes from a local relay (Request Flow, Varnish), which the private network also reaches. With
/// `127.0.0.1` admitted behind Request Flow, a member of the private network would pass for the load balancer. The
/// application's private networks are read from the machine at start-up: see `private_networks`.
const NEVER_PROXIES: [(Range, &str); 2] = [
    (
        Range {
            base: std::net::IpAddr::V4(std::net::Ipv4Addr::new(127, 0, 0, 0)),
            prefix: 8,
        },
        "is an address of the machine itself (127.0.0.0/8): a local connection comes from a relay, such as the Varnish of Request Flow, which the private network also reaches",
    ),
    (
        Range {
            base: std::net::IpAddr::V6(std::net::Ipv6Addr::LOCALHOST),
            prefix: 128,
        },
        "contains the address of the machine itself (::1): a local connection comes from a relay, such as the Varnish of Request Flow, which the private network also reaches",
    ),
];

/// The start of the name of WireGuard interfaces. Clever Cloud adds to each instance one interface per Network Group
/// of its application, named `wg-` followed by the end of the group's identifier (platform documentation, Network
/// Groups). Outside the platform, a WireGuard peer also reaches the bridge's port.
pub const PRIVATE_INTERFACE: &str = "wg";

/// In IPv4, the private network of a WireGuard interface is at least the /16 that contains its address: a Network
/// Group has a `10.x.0.0/16` range, and a WireGuard interface may carry only its own address (/32), the rest of the
/// group going through its routes.
pub const PRIVATE_NETWORK_LEAST_V4: u8 = 16;

/// An address of a network interface of the machine: the interface's name, the address, and the prefix length of
/// its netmask (`None`: netmask absent or unreadable).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Interface {
    pub name: String,
    pub address: std::net::IpAddr,
    pub prefix: Option<u8>,
}

/// The range of length `prefix` that contains `address`.
fn network_of(address: std::net::IpAddr, prefix: u8) -> Range {
    let base = match address {
        std::net::IpAddr::V4(v4) => std::net::IpAddr::V4(
            (u32::from(v4)
                & u32::MAX
                    .checked_shl(32 - u32::from(prefix.min(32)))
                    .unwrap_or(0))
            .into(),
        ),
        std::net::IpAddr::V6(v6) => std::net::IpAddr::V6(
            (u128::from(v6)
                & u128::MAX
                    .checked_shl(128 - u32::from(prefix.min(128)))
                    .unwrap_or(0))
            .into(),
        ),
    };
    Range { base, prefix }
}

/// The application's private networks: the subnet of each address of a WireGuard interface of the machine
/// (`PRIVATE_INTERFACE`), at least a /16 in IPv4 (`PRIVATE_NETWORK_LEAST_V4`). A WireGuard interface address without a
/// readable netmask stops start-up: the bridge would not know which private network to keep out.
pub fn private_networks(interfaces: &[Interface]) -> Result<Vec<(String, Range)>, String> {
    let mut networks = Vec::new();
    for interface in interfaces
        .iter()
        .filter(|interface| interface.name.starts_with(PRIVATE_INTERFACE))
    {
        let Some(prefix) = interface.prefix else {
            return Err(format!(
                "interface {}: the address {} has no readable netmask, the bridge does not know which private network it opens and does not start. Read the interface with \"ip address show {}\"",
                interface.name, interface.address, interface.name
            ));
        };
        let prefix = if interface.address.is_ipv4() {
            prefix.min(PRIVATE_NETWORK_LEAST_V4)
        } else {
            prefix
        };
        let network = (
            interface.name.clone(),
            network_of(interface.address, prefix),
        );
        if !networks.contains(&network) {
            networks.push(network);
        }
    }
    Ok(networks)
}

/// Reads the addresses of the machine's network interfaces (`getifaddrs`). A failed read stops start-up: without
/// them, the bridge does not know which private networks to keep out of the list of load balancers.
pub fn machine_interfaces() -> Result<Vec<Interface>, String> {
    use std::net::{IpAddr, Ipv4Addr, Ipv6Addr};
    // The address of a socket structure, IPv4 or IPv6; `None` for any other family or a null pointer.
    // SAFETY: `raw` comes from `getifaddrs` and stays valid until `freeifaddrs`; its family gives its layout.
    unsafe fn address_of(raw: *const libc::sockaddr) -> Option<IpAddr> {
        if raw.is_null() {
            return None;
        }
        match i32::from(unsafe { (*raw).sa_family }) {
            libc::AF_INET => Some(IpAddr::V4(Ipv4Addr::from(u32::from_be(unsafe {
                (*raw.cast::<libc::sockaddr_in>()).sin_addr.s_addr
            })))),
            libc::AF_INET6 => Some(IpAddr::V6(Ipv6Addr::from(unsafe {
                (*raw.cast::<libc::sockaddr_in6>()).sin6_addr.s6_addr
            }))),
            _ => None,
        }
    }
    let mut first: *mut libc::ifaddrs = std::ptr::null_mut();
    // SAFETY: `getifaddrs` fills the list, released by `freeifaddrs` below
    if unsafe { libc::getifaddrs(&mut first) } != 0 {
        return Err(format!(
            "the machine's network interfaces are unreadable ({}): the bridge does not know which private networks to keep out of the list of load balancers, and does not start",
            std::io::Error::last_os_error()
        ));
    }
    let mut found = Vec::new();
    let mut current = first;
    while !current.is_null() {
        // SAFETY: each element of the list is valid until `freeifaddrs`
        let entry = unsafe { &*current };
        current = entry.ifa_next;
        let Some(address) = (unsafe { address_of(entry.ifa_addr) }) else {
            continue;
        };
        let name = if entry.ifa_name.is_null() {
            String::new()
        } else {
            unsafe { std::ffi::CStr::from_ptr(entry.ifa_name) }
                .to_string_lossy()
                .into_owned()
        };
        // the netmask is read in the address's family: in another family, it is unreadable
        let prefix = match unsafe { address_of(entry.ifa_netmask) } {
            Some(IpAddr::V4(mask)) if address.is_ipv4() => {
                Some(u8::try_from(u32::from(mask).leading_ones()).unwrap_or(32))
            }
            Some(IpAddr::V6(mask)) if address.is_ipv6() => {
                Some(u8::try_from(u128::from(mask).leading_ones()).unwrap_or(128))
            }
            _ => None,
        };
        found.push(Interface {
            name,
            address,
            prefix,
        });
    }
    // SAFETY: the list returned by `getifaddrs`, released once
    unsafe { libc::freeifaddrs(first) };
    Ok(found)
}

/// The minimum length of a bridge account password, in characters (not bytes).
pub const PASSWORD_LEAST: usize = 32;
/// The minimum number of distinct characters in a bridge account password.
pub const PASSWORD_DISTINCT_LEAST: usize = 8;

/// Checks a bridge account password (`SPARQL_PASSWORD`, `SPARQL_WRITE_PASSWORD`, each account of `SPARQL_ACCOUNTS`).
/// `Err`: the message, with the name of the setting `setting`, never the value.
/// A two-character password is found in 394 attempts. A password of fewer than 32 characters, or with fewer than
/// 8 distinct characters (32 times `a`), stops start-up: the same rule as `run.sh` for GreyCat accounts. The length
/// is counted in characters: 11 `€` make 33 bytes and 11 characters.
pub fn account_password(setting: &str, password: &str) -> Result<(), String> {
    let count = password.chars().count();
    let distinct = password
        .chars()
        .collect::<std::collections::HashSet<char>>()
        .len();
    if count < PASSWORD_LEAST {
        return Err(format!(
            "{setting}: the password has {count} characters, at least {PASSWORD_LEAST} are required. The bridge is on the internet: a short password can be guessed there. Generate one with \"openssl rand -hex 32\""
        ));
    }
    if distinct < PASSWORD_DISTINCT_LEAST {
        return Err(format!(
            "{setting}: the password has only {distinct} distinct characters, at least {PASSWORD_DISTINCT_LEAST} are required. Generate one with \"openssl rand -hex 32\""
        ));
    }
    Ok(())
}

/// A year, in seconds: the longest duration a setting accepts.
pub const YEAR: u64 = 31_536_000;

impl Config {
    /// Reads the settings. `variable` returns the value of an environment variable, `None` if it is absent or empty.
    pub fn read(variable: impl Fn(&str) -> Option<String>) -> Result<Config, String> {
        // each setting has an upper bound: a huge value would overflow a computation, or silently mean "no limit"
        let number = |name: &str, default: u64, least: u64, most: u64| -> Result<u64, String> {
            match variable(name) {
                None => Ok(default),
                Some(text) => match text.trim().parse::<u64>() {
                    Ok(value) if value > most => {
                        Err(format!("{name}: {value} is too large, {most} at most"))
                    }
                    Ok(value) if value >= least => Ok(value),
                    Ok(value) => Err(format!("{name}: {value} is too small, {least} at least")),
                    Err(_) => Err(format!("{name}: \"{text}\" is not an integer")),
                },
            }
        };
        let request_seconds = number("BRIDGE_REQUEST_TIMEOUT_SECONDS", 300, 0, YEAR)?;
        let log_json = match variable("BRIDGE_LOG_FORMAT").as_deref() {
            None | Some("json") => true,
            Some("text") => false,
            Some(other) => {
                return Err(format!(
                    "BRIDGE_LOG_FORMAT: \"{other}\" is neither json nor text"
                ));
            }
        };
        // The test settings lift protections (proxy refusals, private `LOAD` targets, `https` for federation): in
        // production, they would lift them with nothing in the log to show it. On the platform, they stop start-up.
        let platform_proxies = variable(PLATFORM_PROXIES);
        let manual_proxies = variable("BRIDGE_TRUSTED_PROXY_ADDRESSES");
        let local_test = variable("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES").as_deref() == Some("1");
        let private_load_targets =
            variable("BRIDGE_TEST_PRIVATE_LOAD_TARGETS").as_deref() == Some("1");
        let federation_http = variable("BRIDGE_TEST_FEDERATION_HTTP").as_deref() == Some("1");
        let launch_refusals_set = variable("BRIDGE_TEST_LAUNCH_REFUSALS").is_some();
        // The platform is recognised by its load balancers or by the instance identifier it sets on every instance:
        // either one is enough, so that an application without a domain is recognised too.
        let platform_marker = if platform_proxies.is_some() {
            Some(PLATFORM_PROXIES)
        } else if variable(PLATFORM_INSTANCE).is_some() {
            Some(PLATFORM_INSTANCE)
        } else if variable(PLATFORM_POD).is_some() {
            Some(PLATFORM_POD)
        } else {
            None
        };
        if let Some(marker) = platform_marker {
            for (on, name, lifted) in [
                (
                    local_test,
                    "BRIDGE_TEST_LOCAL_TRUSTED_PROXIES",
                    "it would let a local relay or a member of the private network pass for the load balancer there",
                ),
                (
                    private_load_targets,
                    "BRIDGE_TEST_PRIVATE_LOAD_TARGETS",
                    "it would let LOAD read the private network and the machine itself",
                ),
                (
                    federation_http,
                    "BRIDGE_TEST_FEDERATION_HTTP",
                    "the identity a client gives for another instance outside the private network would be sent unencrypted over http",
                ),
                (
                    launch_refusals_set,
                    "BRIDGE_TEST_LAUNCH_REFUSALS",
                    "it would refuse the first requests with 503 as if the system were overloaded",
                ),
            ] {
                if on {
                    return Err(format!(
                        "{name}: test setting, refused on the platform ({marker} is set): {lifted}. Do not set it in production: remove it from the bridge's environment"
                    ));
                }
            }
        }
        // read once: the per-client limit is derived from it
        let workers = number("BRIDGE_CONCURRENT_REQUESTS", 8, 1, 1024)?;
        let config = Config {
            workers: usize::try_from(workers)
                .map_err(|e| format!("BRIDGE_CONCURRENT_REQUESTS: {e}"))?,
            request_time: (request_seconds > 0).then(|| Duration::from_secs(request_seconds)),
            greycat_time: Duration::from_secs(number(
                "BRIDGE_GREYCAT_CALL_TIMEOUT_SECONDS",
                600,
                1,
                YEAR,
            )?),
            calls_max: number("BRIDGE_GREYCAT_CALLS_MAX", 200_000, 0, u64::MAX)?,
            rows_max: number("BRIDGE_TRIPLES_READ_MAX", 50_000_000, 0, u64::MAX)?,
            answer_max: number("BRIDGE_RESPONSE_MAX_MIB", 64, 1, 1 << 20)? * MEBIBYTE,
            body_max: number("BRIDGE_UPLOAD_MAX_MIB", 48, 1, 1 << 20)? * MEBIBYTE,
            document_max: number("BRIDGE_FETCHED_DOCUMENT_MAX_MIB", 256, 1, 1 << 20)? * MEBIBYTE,
            rate_per_minute: number("BRIDGE_CLIENT_REQUESTS_PER_MINUTE", 0, 0, u64::MAX)?,
            // by default, a client takes no more than half of the worker threads
            client_running_max: number(
                "BRIDGE_CLIENT_CONCURRENCY_LIMIT",
                (workers / 2).max(1),
                0,
                u64::MAX,
            )?,
            log_json,
            cors_origin: match variable("BRIDGE_CORS_ORIGIN") {
                // an origin that cannot be written in a header would be ignored silently
                Some(origin)
                    if origin.chars().any(|c| c.is_control() || c.is_whitespace())
                        || !origin.is_ascii() =>
                {
                    return Err("BRIDGE_CORS_ORIGIN: the origin cannot be written in a header (space, line break or non-ASCII character)".into());
                }
                origin => origin,
            },
            metrics_open: variable("BRIDGE_METRICS_OPEN").as_deref() == Some("1"),
            metrics_local: variable("BRIDGE_METRICS_LOCAL").as_deref() == Some("1"),
            stop_time: Duration::from_secs(number("BRIDGE_SHUTDOWN_GRACE_SECONDS", 30, 0, YEAR)?),
            revoked_every: Duration::from_secs(number(
                "BRIDGE_REVOKED_LIST_REFRESH_SECONDS",
                30,
                1,
                YEAR,
            )?),
            trusted_proxies: usize::try_from(number("BRIDGE_TRUSTED_PROXIES", 0, 0, 16)?)
                .map_err(|e| format!("BRIDGE_TRUSTED_PROXIES: {e}"))?,
            // the platform's list, when set, is the list; the hand-made copy is ignored. If they were compared, the bridge
            // would stop when the platform changes its load balancers
            proxy_sources: match (&platform_proxies, &manual_proxies) {
                (Some(listed), _) => proxy_sources(PLATFORM_PROXIES, listed)?,
                (None, Some(written)) => proxy_sources("BRIDGE_TRUSTED_PROXY_ADDRESSES", written)?,
                (None, None) => Vec::new(),
            },
            proxy_setting_ignored: platform_proxies.is_some() && manual_proxies.is_some(),
            proxies_from_platform: platform_proxies.is_some(),
            private_networks: Vec::new(),
            local_test,
            private_load_targets,
            federation_http,
            failures_per_minute: number("BRIDGE_REFUSED_CREDENTIALS_PER_MINUTE", 30, 0, u64::MAX)?,
            failures_per_48_per_minute: number(
                "BRIDGE_REFUSED_CREDENTIALS_PER_MINUTE_48",
                120,
                0,
                u64::MAX,
            )?,
            read_max: Duration::from_millis(
                match variable("BRIDGE_REQUEST_READ_TIMEOUT_MILLISECONDS") {
                    // strict form: digits, no blank, no sign, no leading zero
                    Some(text)
                        if text.is_empty()
                            || !text.bytes().all(|b| b.is_ascii_digit())
                            || text.starts_with('0') =>
                    {
                        return Err(format!(
                            "BRIDGE_REQUEST_READ_TIMEOUT_MILLISECONDS: \"{text}\" is not a number of milliseconds: it must be a decimal integer from 100 to 600000"
                        ));
                    }
                    _ => number(
                        "BRIDGE_REQUEST_READ_TIMEOUT_MILLISECONDS",
                        2000,
                        100,
                        600_000,
                    )?,
                },
            ),
            health_time: Duration::from_secs(number(
                "BRIDGE_HEALTH_CHECK_TIMEOUT_SECONDS",
                5,
                1,
                YEAR,
            )?),
            queue_max: usize::try_from(number("BRIDGE_QUEUE_MAX", 64, 1, 100_000)?)
                .map_err(|e| format!("BRIDGE_QUEUE_MAX: {e}"))?,
            write_wait: Duration::from_secs(number("BRIDGE_WRITE_LOCK_WAIT_SECONDS", 30, 0, YEAR)?),
            // without this bound, computing an update would hold the lock until the deadline (300 s)
            lock_max: Duration::from_secs(match variable("BRIDGE_WRITE_LOCK_HOLD_MAX_SECONDS") {
                // strict form: digits, no blank, no sign, no leading zero
                Some(text)
                    if text.is_empty()
                        || !text.bytes().all(|b| b.is_ascii_digit())
                        || text.starts_with('0') =>
                {
                    return Err(format!(
                        "BRIDGE_WRITE_LOCK_HOLD_MAX_SECONDS: \"{text}\" is not a number of seconds: it must be a decimal integer from 1 to 86400"
                    ));
                }
                _ => number("BRIDGE_WRITE_LOCK_HOLD_MAX_SECONDS", 10, 1, 86_400)?,
            }),
            connections_max: usize::try_from(number("BRIDGE_CONNECTIONS_MAX", 1000, 1, 1_000_000)?)
                .map_err(|e| format!("BRIDGE_CONNECTIONS_MAX: {e}"))?,
            head_time: Duration::from_secs(number("BRIDGE_HEADERS_TIMEOUT_SECONDS", 10, 1, YEAR)?),
            body_time: Duration::from_secs(number("BRIDGE_BODY_TIMEOUT_SECONDS", 60, 1, YEAR)?),
            write_time: Duration::from_secs(number("BRIDGE_SEND_RATE_GRACE_SECONDS", 30, 1, YEAR)?),
            send_time: Duration::from_secs(number("BRIDGE_SEND_TIMEOUT_SECONDS", 300, 1, YEAR)?),
            text_max: usize::try_from(
                number("BRIDGE_QUERY_TEXT_MAX_KIB", 64, 1, TEXT_MAX_KIB_HELD)? << 10,
            )
            .map_err(|e| format!("BRIDGE_QUERY_TEXT_MAX_KIB: {e}"))?,
            complexity_max: number("BRIDGE_QUERY_COMPLEXITY_MAX", 2000, 0, u64::MAX)?,
            tree_max: usize::try_from(number("BRIDGE_QUERY_TREE_HEIGHT_MAX", 2000, 1, 100_000)?)
                .map_err(|e| format!("BRIDGE_QUERY_TREE_HEIGHT_MAX: {e}"))?,
            memory_max: number("BRIDGE_REQUEST_MEMORY_MAX_MIB", 256, 0, 1 << 20)? * MEBIBYTE,
            open_per_client: number("BRIDGE_CLIENT_CONNECTIONS_MAX", 8, 0, 1_000_000)?,
            held_max: number("BRIDGE_PENDING_MEMORY_MAX_MIB", 512, 1, 1 << 20)? * MEBIBYTE,
            tokens_greycat_native: variable("BRIDGE_TOKENS_GREYCAT_NATIVE").as_deref() == Some("1"),
            // 10 by default, below the 30 refusals per minute a called instance admits per address
            // (`BRIDGE_REFUSED_CREDENTIALS_PER_MINUTE`): above it, a single client would make it shut this bridge out for all its clients.
            federation_per_minute: number("BRIDGE_FEDERATION_CALLS_PER_MINUTE", 10, 1, 1_000_000)?,
            // counted per /48 too: a client without an account that holds a /48 would change /64 at each request
            federation_per_48_per_minute: number(
                "BRIDGE_FEDERATION_CALLS_PER_MINUTE_48",
                20,
                1,
                1_000_000,
            )?,
            injected_max: usize::try_from(number(
                "BRIDGE_FEDERATION_SOLUTIONS_MAX",
                10_000,
                1,
                10_000_000,
            )?)
            .map_err(|e| format!("BRIDGE_FEDERATION_SOLUTIONS_MAX: {e}"))?,
            rewritten_max: usize::try_from(
                number("BRIDGE_FEDERATION_QUERY_TEXT_MAX_KIB", 512, 1, 1 << 20)? << 10,
            )
            .map_err(|e| format!("BRIDGE_FEDERATION_QUERY_TEXT_MAX_KIB: {e}"))?,
            token_max: usize::try_from(number("BRIDGE_TOKEN_MAX_KIB", 8, 1, 64)? << 10)
                .map_err(|e| format!("BRIDGE_TOKEN_MAX_KIB: {e}"))?,
            iri_max: match variable("BRIDGE_IRI_MAX_BYTES") {
                // strict form: digits, no blank, no sign, no leading zero
                Some(text)
                    if text.is_empty()
                        || !text.bytes().all(|b| b.is_ascii_digit())
                        || text.starts_with('0') =>
                {
                    return Err(format!(
                        "BRIDGE_IRI_MAX_BYTES: \"{text}\" is not a number of bytes: it must be a decimal integer from {} to {}",
                        crate::source::IRI_MAX_LEAST,
                        crate::source::IRI_MAX_MOST
                    ));
                }
                _ => usize::try_from(number(
                    "BRIDGE_IRI_MAX_BYTES",
                    crate::source::IRI_MAX_DEFAULT as u64,
                    crate::source::IRI_MAX_LEAST as u64,
                    crate::source::IRI_MAX_MOST as u64,
                )?)
                .map_err(|e| format!("BRIDGE_IRI_MAX_BYTES: {e}"))?,
            },
            // The safety net against a full disk: always on, 0 does not exist. 64 MiB let through in one minute the
            // largest document an upload accepts (48 MiB): no honest write of today is refused.
            write_volume_per_minute: match variable("BRIDGE_WRITE_MIB_PER_MINUTE") {
                Some(text)
                    if text.is_empty()
                        || !text.bytes().all(|b| b.is_ascii_digit())
                        || text.starts_with('0') =>
                {
                    return Err(format!(
                        "BRIDGE_WRITE_MIB_PER_MINUTE: \"{text}\" is not a number of mebibytes: it must be a decimal integer from 1 to 65536. The write volume quota cannot be turned off."
                    ));
                }
                _ => number("BRIDGE_WRITE_MIB_PER_MINUTE", 64, 1, 65_536)? * MEBIBYTE,
            },
            storage_every: Duration::from_secs(match variable("BRIDGE_STORE_SIZE_POLL_SECONDS") {
                Some(text)
                    if text.is_empty()
                        || !text.bytes().all(|b| b.is_ascii_digit())
                        || text.starts_with('0') =>
                {
                    return Err(format!(
                        "BRIDGE_STORE_SIZE_POLL_SECONDS: \"{text}\" is not a number of seconds: it must be a decimal integer from 1 to 3600"
                    ));
                }
                _ => number("BRIDGE_STORE_SIZE_POLL_SECONDS", 15, 1, 3600)?,
            }),
            greycat_user: variable("GREYCAT_USER").unwrap_or_else(|| "reader".into()),
            union_default_graph: variable("BRIDGE_UNION_DEFAULT_GRAPH").as_deref() == Some("1"),
            public_url: variable("BRIDGE_PUBLIC_URL"),
            engine_greycat: variable("BRIDGE_ENGINE").as_deref() == Some("greycat"),
            public_read: variable("BRIDGE_PUBLIC_READ").as_deref() == Some("1"),
            trace_calls: variable("BRIDGE_TRACE_GREYCAT_CALLS").as_deref() == Some("1"),
        };
        // With two equal bounds, a write that arrives during a costly computation would lose the race against it. A
        // computation bound that is not below the wait is refused at start-up.
        if !config.write_wait.is_zero() && config.lock_max >= config.write_wait {
            return Err(format!(
                "BRIDGE_WRITE_LOCK_HOLD_MAX_SECONDS ({} s) must stay below BRIDGE_WRITE_LOCK_WAIT_SECONDS ({} s): otherwise a write that arrives during the computation of another waits longer than its allowed wait and receives 503",
                config.lock_max.as_secs(),
                config.write_wait.as_secs()
            ));
        }
        // The private network (another instance of a federation, an automated client, the operator's workstation as a
        // WireGuard peer) reaches the same port as the load balancer: believed from any connection, `X-Forwarded-For`
        // would let one of its members write another client's address. The header is only believed from admitted addresses.
        if config.trusted_proxies > 0 && config.proxy_sources.is_empty() {
            return Err(format!(
                "BRIDGE_TRUSTED_PROXIES={} requires the list of load balancers, the only ones believed on X-Forwarded-For: on Clever Cloud, the platform gives it to \
                 the instance in {PLATFORM_PROXIES}; elsewhere, set it in BRIDGE_TRUSTED_PROXY_ADDRESSES. Never the range of the Network Group",
                config.trusted_proxies
            ));
        }
        if config.trusted_proxies == 0 && platform_proxies.is_some() {
            return Err(format!(
                "{PLATFORM_PROXIES} is set: the bridge is behind the platform's load balancers. Set BRIDGE_TRUSTED_PROXIES=1: without it, \
                 all the clients that pass through the same load balancer are counted as one"
            ));
        }
        if config.trusted_proxies == 0 && manual_proxies.is_some() {
            return Err("BRIDGE_TRUSTED_PROXY_ADDRESSES is only valid with BRIDGE_TRUSTED_PROXIES of at least 1: set BRIDGE_TRUSTED_PROXIES, or remove BRIDGE_TRUSTED_PROXY_ADDRESSES".into());
        }
        // With Request Flow, Varnish holds the port the private network also reaches, and talks to the bridge from
        // 127.0.0.1. Admitted with BRIDGE_TRUSTED_PROXIES=2, it would let any member of the private network pass for the load
        // balancer. Request Flow is not supported in front of the bridge: a single proxy, never local.
        if local_test && manual_proxies.is_none() {
            return Err("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES is only valid with BRIDGE_TRUSTED_PROXY_ADDRESSES: remove it. Test setting: do not set it in production.".into());
        }
        if !local_test {
            if config.trusted_proxies > 1 {
                return Err(format!(
                    "BRIDGE_TRUSTED_PROXIES={}: a single proxy is supported in front of the bridge, the platform's load balancer (BRIDGE_TRUSTED_PROXIES=1). \
                     Request Flow is not supported: Varnish holds the port the private network also reaches, and talks to the bridge from 127.0.0.1, \
                     so that a member of the private network would pass for the load balancer there. Remove Request Flow and set BRIDGE_TRUSTED_PROXIES=1",
                    config.trusted_proxies
                ));
            }
            for range in &config.proxy_sources {
                if let Some((_, why)) = NEVER_PROXIES
                    .iter()
                    .find(|(never, _)| never.overlaps(range))
                {
                    return Err(if platform_proxies.is_some() {
                        format!(
                            "{PLATFORM_PROXIES}: \"{}/{}\" {why}. {PLATFORM_ADVICE}",
                            range.base, range.prefix
                        )
                    } else {
                        format!(
                            "BRIDGE_TRUSTED_PROXY_ADDRESSES: \"{}/{}\" {why}. Admit only the addresses of the load balancers. Request Flow is not supported in front of the bridge",
                            range.base, range.prefix
                        )
                    });
                }
            }
        }
        Ok(config)
    }

    /// Refuses an admitted load balancer that falls within a private network of the application (`networks`, read from
    /// the machine by `private_networks`): a member of this network (another instance, an automated client, a WireGuard
    /// peer) reaches the same port as the load balancer, and would pass for it. The platform's addresses are believed,
    /// even in `10.x`: only this overlap stops start-up. The test setting `BRIDGE_TEST_LOCAL_TRUSTED_PROXIES=1` lifts this
    /// refusal, like that of local addresses. Returns the configuration with its private networks, for the start-up log.
    pub fn outside_private_networks(
        mut self,
        networks: Vec<(String, Range)>,
    ) -> Result<Config, String> {
        if !self.local_test {
            for range in &self.proxy_sources {
                if let Some((name, network)) =
                    networks.iter().find(|(_, network)| network.overlaps(range))
                {
                    let met = format!(
                        "\"{}/{}\" falls within the private network {}/{} of the interface {name} (Network Group or WireGuard peer of the application): a member of the private network would pass for a load balancer there",
                        range.base, range.prefix, network.base, network.prefix
                    );
                    return Err(if self.proxies_from_platform {
                        format!("{PLATFORM_PROXIES}: {met}. {PLATFORM_ADVICE}")
                    } else {
                        format!(
                            "BRIDGE_TRUSTED_PROXY_ADDRESSES: {met}. Admit only the addresses of the load balancers"
                        )
                    });
                }
            }
        }
        self.private_networks = networks;
        Ok(self)
    }

    /// Does the connection come from a trusted proxy? Then, and only then, `X-Forwarded-For` is believed, and its
    /// client's place is taken at its first request. Any other connection is its own client, counted by its address
    /// from its acceptance.
    pub fn comes_from_proxy(&self, peer: std::net::IpAddr) -> bool {
        self.trusted_proxies > 0 && self.proxy_sources.iter().any(|range| range.holds(peer))
    }

    /// The maximum size of a document written through the Graph Store protocol: `BRIDGE_UPLOAD_MAX_MIB`, or less if the
    /// memory of a request is not enough to write it. Beyond it: 413, before any read.
    pub fn upload_max(&self) -> u64 {
        if self.memory_max == 0 {
            self.body_max
        } else {
            self.body_max.min(self.memory_max / DOCUMENT_TIMES)
        }
    }

    /// The settings on one line, for the start-up log.
    pub fn summary(&self) -> String {
        let limit = |value: u64| {
            if value == 0 {
                "no limit".to_owned()
            } else {
                value.to_string()
            }
        };
        format!(
            "{} simultaneous requests, request {}, call to GreyCat {} s, {} calls and {} triples per request, response {} MiB, body {} MiB (document to write: {} MiB), document {} MiB, \
             per client: {} per minute and {} at the same time, log {}, CORS {}, /metrics {}, {} trusted proxy(ies) ({}), private networks kept out ({}), \
             {} refusals per minute and per address, {} per IPv6 /48, read {} ms at most, queue of {}, write lock awaited {} s and held {} s at most, \
             {} connections at most, headers {} s, body {} s, send {} s, \
             SPARQL text {} KiB, complexity {}, memory {} MiB per request, computation in one process per request, \
             writes {} MiB per minute and per client at most, GreyCat storage read every {} s",
            self.workers,
            self.request_time.map_or_else(
                || "without maximum duration".to_owned(),
                |d| format!("{} s at most", d.as_secs())
            ),
            self.greycat_time.as_secs(),
            limit(self.calls_max),
            limit(self.rows_max),
            self.answer_max / MEBIBYTE,
            self.body_max / MEBIBYTE,
            self.upload_max() / MEBIBYTE,
            self.document_max / MEBIBYTE,
            limit(self.rate_per_minute),
            limit(self.client_running_max),
            if self.log_json { "json" } else { "text" },
            self.cors_origin.as_deref().unwrap_or("off"),
            if self.metrics_open {
                "open"
            } else {
                "behind an account"
            },
            self.trusted_proxies,
            if self.proxy_sources.is_empty() {
                "no address admitted".to_owned()
            } else {
                self.proxy_sources
                    .iter()
                    .map(|range| format!("{}/{}", range.base, range.prefix))
                    .collect::<Vec<_>>()
                    .join(", ")
            },
            if self.private_networks.is_empty() {
                "none".to_owned()
            } else {
                self.private_networks
                    .iter()
                    .map(|(name, range)| format!("{name} {}/{}", range.base, range.prefix))
                    .collect::<Vec<_>>()
                    .join(", ")
            },
            limit(self.failures_per_minute),
            limit(self.failures_per_48_per_minute),
            self.read_max.as_millis(),
            self.queue_max,
            self.write_wait.as_secs(),
            self.lock_max.as_secs(),
            self.connections_max,
            self.head_time.as_secs(),
            self.body_time.as_secs(),
            self.write_time.as_secs(),
            self.text_max >> 10,
            limit(self.complexity_max),
            limit(self.memory_max / MEBIBYTE),
            self.write_volume_per_minute / MEBIBYTE,
            self.storage_every.as_secs(),
        )
    }
}

#[cfg(test)]
mod tests {
    /// A bridge account password has at least 32 characters, counted in characters, at least 8 of them distinct.
    /// The message names the setting, never the value.
    #[test]
    fn a_short_or_monotonous_password_of_the_bridge_is_refused() {
        for (password, said) in [
            ("k7", "2 characters"),
            (&"a".repeat(31) as &str, "31 characters"),
            (&"€".repeat(11), "11 characters"),
        ] {
            let refused = super::account_password("SPARQL_PASSWORD", password).unwrap_err();
            assert!(
                refused.starts_with("SPARQL_PASSWORD: ")
                    && refused.contains(said)
                    && refused.contains("at least 32"),
                "{refused}"
            );
            assert!(
                password.len() < 3 || !refused.contains(password),
                "{refused}"
            );
        }
        let monotonous =
            super::account_password("SPARQL_ACCOUNTS, account 2 (bob)", &"ab".repeat(20))
                .unwrap_err();
        assert!(
            monotonous.starts_with("SPARQL_ACCOUNTS, account 2 (bob): ")
                && monotonous.contains("2 distinct characters, at least 8")
                && !monotonous.contains("abab"),
            "{monotonous}"
        );
        assert!(super::account_password("SPARQL_PASSWORD", "abcdefg".repeat(5).as_str()).is_err());
        assert!(super::account_password("SPARQL_PASSWORD", "abcdefgh".repeat(4).as_str()).is_ok());
        // 32 three-byte characters, all distinct: counted in characters, accepted
        assert!(
            super::account_password(
                "SPARQL_PASSWORD",
                &('\u{4e00}'..='\u{4e1f}').collect::<String>()
            )
            .is_ok()
        );
    }

    use super::*;

    fn from(pairs: &[(&str, &str)]) -> Result<Config, String> {
        Config::read(|name| {
            pairs
                .iter()
                .find(|(key, _)| *key == name)
                .map(|(_, value)| (*value).to_owned())
        })
    }

    /// The settings of the bridge are read by `Config::read`, each with its default in one place.
    #[test]
    fn the_settings_of_the_bridge_are_read_in_one_place() {
        let default = from(&[]).unwrap();
        assert_eq!(default.greycat_user, "reader");
        assert!(
            !default.union_default_graph
                && !default.engine_greycat
                && !default.public_read
                && !default.trace_calls
        );
        assert_eq!(default.public_url, None);
        let set = from(&[
            ("GREYCAT_USER", "bridge"),
            ("BRIDGE_UNION_DEFAULT_GRAPH", "1"),
            ("BRIDGE_PUBLIC_URL", "https://example.org/sparql"),
            ("BRIDGE_ENGINE", "greycat"),
            ("BRIDGE_PUBLIC_READ", "1"),
            ("BRIDGE_TRACE_GREYCAT_CALLS", "1"),
        ])
        .unwrap();
        assert_eq!(set.greycat_user, "bridge");
        assert!(
            set.union_default_graph && set.engine_greycat && set.public_read && set.trace_calls
        );
        assert_eq!(
            set.public_url.as_deref(),
            Some("https://example.org/sparql")
        );
        assert!(
            !from(&[("BRIDGE_ENGINE", "oxigraph")])
                .unwrap()
                .engine_greycat
        );
        // the per-client limit is derived from the one reading of BRIDGE_CONCURRENT_REQUESTS
        assert_eq!(from(&[]).unwrap().client_running_max, 4);
        assert_eq!(
            from(&[("BRIDGE_CONCURRENT_REQUESTS", "1")])
                .unwrap()
                .client_running_max,
            1
        );
        assert_eq!(
            from(&[("BRIDGE_CONCURRENT_REQUESTS", "20")])
                .unwrap()
                .client_running_max,
            10
        );
    }

    /// The length ceiling of written IRIs: 4096 bytes by default, a decimal integer from 256 to 16,384. Any other
    /// form stops start-up, 0 included: a missing ceiling would reopen GreyCat's blocks to giant names. A ceiling of
    /// 32,768 makes GreyCat's blocks leak from about 75 graphs.
    #[test]
    fn the_iri_ceiling_is_read_strictly() {
        assert_eq!(from(&[]).unwrap().iri_max, 4096);
        assert_eq!(
            from(&[("BRIDGE_IRI_MAX_BYTES", "256")]).unwrap().iri_max,
            256
        );
        assert_eq!(
            from(&[("BRIDGE_IRI_MAX_BYTES", "16384")]).unwrap().iri_max,
            16_384
        );
        for wrong in [
            "0", "255", "16385", "32768", "32769", "", " 4096", "04096", "4k", "-1", "4096.0",
        ] {
            let refused = from(&[("BRIDGE_IRI_MAX_BYTES", wrong)]).unwrap_err();
            assert!(
                refused.starts_with("BRIDGE_IRI_MAX_BYTES: "),
                "{wrong}: {refused}"
            );
        }
        assert!(KNOWN.contains(&"BRIDGE_IRI_MAX_BYTES"));
    }

    /// The write volume quota: 64 MiB per minute by default, a decimal integer from 1 to 65,536. It cannot be turned
    /// off: 0 stops start-up, like any other form. The storage reading: 15 s by default, from 1 to 3,600.
    #[test]
    fn the_write_volume_and_the_storage_survey_are_read_strictly() {
        assert_eq!(from(&[]).unwrap().write_volume_per_minute, 64 << 20);
        assert_eq!(
            from(&[("BRIDGE_WRITE_MIB_PER_MINUTE", "1")])
                .unwrap()
                .write_volume_per_minute,
            1 << 20
        );
        assert_eq!(
            from(&[("BRIDGE_WRITE_MIB_PER_MINUTE", "65536")])
                .unwrap()
                .write_volume_per_minute,
            65_536 << 20
        );
        for wrong in ["0", "65537", "", " 64", "064", "64M", "-1", "6.4"] {
            let refused = from(&[("BRIDGE_WRITE_MIB_PER_MINUTE", wrong)]).unwrap_err();
            assert!(
                refused.starts_with("BRIDGE_WRITE_MIB_PER_MINUTE: "),
                "{wrong}: {refused}"
            );
        }
        assert_eq!(from(&[]).unwrap().storage_every, Duration::from_secs(15));
        assert_eq!(
            from(&[("BRIDGE_STORE_SIZE_POLL_SECONDS", "1")])
                .unwrap()
                .storage_every,
            Duration::from_secs(1)
        );
        for wrong in ["0", "3601", "", "015", "1s"] {
            let refused = from(&[("BRIDGE_STORE_SIZE_POLL_SECONDS", wrong)]).unwrap_err();
            assert!(
                refused.starts_with("BRIDGE_STORE_SIZE_POLL_SECONDS: "),
                "{wrong}: {refused}"
            );
        }
        assert!(
            KNOWN.contains(&"BRIDGE_WRITE_MIB_PER_MINUTE")
                && KNOWN.contains(&"BRIDGE_STORE_SIZE_POLL_SECONDS")
        );
    }

    /// `X-Forwarded-For` is only believed from the addresses of `BRIDGE_TRUSTED_PROXY_ADDRESSES`, mandatory as soon as
    /// `BRIDGE_TRUSTED_PROXIES=1`, in strict form, never from the private network.
    #[test]
    fn x_forwarded_for_is_believed_only_from_the_admitted_proxies() {
        let ip = |text: &str| text.parse::<std::net::IpAddr>().unwrap();
        // without an admitted address, a proxy stops start-up, and says what to set
        let refused = from(&[("BRIDGE_TRUSTED_PROXIES", "1")]).unwrap_err();
        assert!(
            refused.starts_with("BRIDGE_TRUSTED_PROXIES=1 requires the list of load balancers")
                && refused.contains("CC_REVERSE_PROXY_IPS")
                && refused.contains("BRIDGE_TRUSTED_PROXY_ADDRESSES")
                && refused.contains("Network Group"),
            "{refused}"
        );
        // addresses without a proxy: refused too, nothing is set silently
        assert!(
            from(&[("BRIDGE_TRUSTED_PROXY_ADDRESSES", "192.0.2.10")])
                .unwrap_err()
                .starts_with(
                    "BRIDGE_TRUSTED_PROXY_ADDRESSES is only valid with BRIDGE_TRUSTED_PROXIES"
                )
        );
        let config = from(&[
            ("BRIDGE_TRUSTED_PROXIES", "1"),
            (
                "BRIDGE_TRUSTED_PROXY_ADDRESSES",
                "192.0.2.10, 198.51.100.0/24,2001:db8:5::/48",
            ),
        ])
        .unwrap();
        for admitted in [
            "192.0.2.10",
            "198.51.100.0",
            "198.51.100.255",
            "2001:db8:5:ffff::1",
            "::ffff:192.0.2.10",
        ] {
            assert!(config.comes_from_proxy(ip(admitted)), "{admitted}");
        }
        // the private network, the machine itself, a neighbouring address: their header is ignored
        for direct in [
            "10.2.0.6",
            "127.0.0.1",
            "192.0.2.11",
            "203.0.113.1",
            "2001:db8:6::1",
            "::1",
            "::ffff:10.2.0.6",
        ] {
            assert!(!config.comes_from_proxy(ip(direct)), "{direct}");
        }
        assert!(
            config
                .summary()
                .contains("1 trusted proxy(ies) (192.0.2.10/32, 198.51.100.0/24, 2001:db8:5::/48)"),
            "{}",
            config.summary()
        );
        // without a proxy, nobody is believed
        assert!(!from(&[]).unwrap().comes_from_proxy(ip("192.0.2.10")));
        // strict form: a mistake never believes a wider range than intended
        for (wrong, said) in [
            ("0.0.0.0/0", "outside 1 to 32"),
            ("::/0", "outside 1 to 128"),
            ("192.0.2.10/33", "outside 1 to 32"),
            ("10.0.0.5/16", "write 10.0.0.0/16"),
            ("2001:db8::1/64", "write 2001:db8::/64"),
            ("192.0.2.10,", "item is empty"),
            ("192.0.2.10,,198.51.100.7", "item is empty"),
            ("lb.example.org", "is not a numeric IP address"),
            ("192.0.2.0/024", "unreadable prefix"),
            ("192.0.2.0/", "unreadable prefix"),
            ("192.0.2.0/ 24", "unreadable prefix"),
            ("::ffff:192.0.2.10", "write 192.0.2.10"),
            ("", "item is empty"),
        ] {
            let refused = from(&[
                ("BRIDGE_TRUSTED_PROXIES", "1"),
                ("BRIDGE_TRUSTED_PROXY_ADDRESSES", wrong),
            ])
            .unwrap_err();
            assert!(
                refused.starts_with("BRIDGE_TRUSTED_PROXY_ADDRESSES: ") && refused.contains(said),
                "{wrong:?}: {refused}"
            );
        }
        // a setting that is set but empty is refused before it is even read
        assert!(
            checked_environment(
                [("BRIDGE_TRUSTED_PROXY_ADDRESSES".to_owned(), " ".to_owned())].into_iter()
            )
            .unwrap_err()
            .contains("set but empty")
        );
    }

    /// With Request Flow, Varnish holds the port the private network also reaches, and talks to the bridge from
    /// `127.0.0.1`: admitting `127.0.0.1` with `BRIDGE_TRUSTED_PROXIES=2` would let a member of the private network get a
    /// public client refused, throttle its passwords, and hold 200 connections. Request Flow is not supported: this
    /// setting does not start.
    #[test]
    fn a_local_relay_or_the_private_network_is_never_an_admitted_proxy() {
        let with = |count: &str, addresses: &str| {
            from(&[
                ("BRIDGE_TRUSTED_PROXIES", count),
                ("BRIDGE_TRUSTED_PROXY_ADDRESSES", addresses),
            ])
        };
        // the Request Flow setting: refused, and the message says why
        let refused = with("2", "192.0.2.10,127.0.0.1").unwrap_err();
        assert!(
            refused.starts_with("BRIDGE_TRUSTED_PROXIES=2: a single proxy")
                && refused.contains("Request Flow is not supported")
                && refused.contains("127.0.0.1"),
            "{refused}"
        );
        assert!(
            with("16", "192.0.2.10")
                .unwrap_err()
                .starts_with("BRIDGE_TRUSTED_PROXIES=16: ")
        );
        // the machine itself, alone or within a range: refused
        for (wrong, said) in [
            (
                "192.0.2.10,127.0.0.1",
                "\"127.0.0.1/32\" is an address of the machine itself",
            ),
            (
                "127.1.0.0/16",
                "\"127.1.0.0/16\" is an address of the machine itself",
            ),
            (
                "::1",
                "\"::1/128\" contains the address of the machine itself",
            ),
            (
                "::/96",
                "\"::/96\" contains the address of the machine itself",
            ),
        ] {
            let refused = with("1", wrong).unwrap_err();
            assert!(
                refused.starts_with("BRIDGE_TRUSTED_PROXY_ADDRESSES: ")
                    && refused.contains(said)
                    && refused.contains("Request Flow is not supported"),
                "{wrong}: {refused}"
            );
        }
        // neighbours stay admitted: an address in 10.x (outside the machine's private networks, read at start-up),
        // a documentation address, ::2
        assert!(with("1", "10.2.0.6,11.0.0.1,192.0.2.0/24,::2").is_ok());
        // the test setting lifts these refusals, to act as a load balancer on the machine itself; alone, it is refused
        let local_test = |count: &str, addresses: &str| {
            from(&[
                ("BRIDGE_TRUSTED_PROXIES", count),
                ("BRIDGE_TRUSTED_PROXY_ADDRESSES", addresses),
                ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
            ])
        };
        assert!(
            local_test("1", "127.0.0.1")
                .unwrap()
                .comes_from_proxy("127.0.0.1".parse().unwrap())
        );
        assert!(local_test("2", "::1,10.2.0.6").is_ok());
        assert!(
            from(&[("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1")])
                .unwrap_err()
                .starts_with(
                    "BRIDGE_TEST_LOCAL_TRUSTED_PROXIES is only valid with BRIDGE_TRUSTED_PROXY_ADDRESSES"
                )
        );
        assert!(
            checked_environment(
                [(
                    "BRIDGE_TEST_LOCAL_TRUSTED_PROXIES".to_owned(),
                    "yes".to_owned()
                )]
                .into_iter()
            )
            .unwrap_err()
            .contains("neither 1 (on) nor 0 (off)")
        );
    }

    /// Refusing `/0` alone is not enough: two `/1` ranges would believe `X-Forwarded-For` from all of IPv4. Load
    /// balancers are exact addresses:
    /// a range wider than a /16 in IPv4 or a /48 in IPv6 stops start-up, test setting included.
    #[test]
    fn a_range_wider_than_a_16_or_a_48_is_refused() {
        for (wrong, widest) in [
            ("0.0.0.0/1", 16),
            ("::/1", 48),
            ("172.16.0.0/12", 16),
            ("2001:db8::/47", 48),
            ("2001:db8::/32", 48),
            ("10.0.0.0/8", 16),
        ] {
            for local_test in ["0", "1"] {
                let refused = from(&[
                    ("BRIDGE_TRUSTED_PROXIES", "1"),
                    ("BRIDGE_TRUSTED_PROXY_ADDRESSES", wrong),
                    ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", local_test),
                ])
                .unwrap_err();
                assert!(
                    refused.starts_with("BRIDGE_TRUSTED_PROXY_ADDRESSES: ")
                        && refused.contains(&format!("range wider than a /{widest}"))
                        && refused.contains("exact addresses"),
                    "{wrong}: {refused}"
                );
            }
        }
        assert!(
            from(&[
                ("BRIDGE_TRUSTED_PROXIES", "1"),
                (
                    "BRIDGE_TRUSTED_PROXY_ADDRESSES",
                    "192.0.0.0/16,2001:db8::/48"
                )
            ])
            .is_ok()
        );
    }

    /// The test setting `BRIDGE_TEST_LOCAL_TRUSTED_PROXIES=1` lifts the refusals of the local relay and of the private
    /// network. In production, set with the Request Flow setting, it would let a member of the private network pass for
    /// the load balancer without anything in the log naming it. On the platform, it stops start-up; elsewhere, the
    /// configuration keeps it for the start-up log.
    #[test]
    fn the_local_test_is_refused_on_the_platform() {
        for settings in [
            &[
                ("CC_REVERSE_PROXY_IPS", "127.0.0.1"),
                ("BRIDGE_TRUSTED_PROXIES", "1"),
                ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
                ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
            ][..],
            &[
                ("CC_REVERSE_PROXY_IPS", "192.0.2.10"),
                ("BRIDGE_TRUSTED_PROXIES", "2"),
                ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "192.0.2.10,127.0.0.1"),
                ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
            ],
            &[
                ("CC_REVERSE_PROXY_IPS", "192.0.2.10"),
                ("BRIDGE_TRUSTED_PROXIES", "1"),
                ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
            ],
        ] {
            let refused = from(settings).unwrap_err();
            assert!(refused.starts_with("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES: test setting, refused on the platform (CC_REVERSE_PROXY_IPS is set)") && refused.contains("remove it"), "{settings:?}: {refused}");
        }
        // an instance of the platform without a domain, so without load balancers, is recognised by its identifier
        let refused = from(&[
            ("INSTANCE_ID", "instance-1"),
            ("BRIDGE_TRUSTED_PROXIES", "1"),
            ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
            ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
        ])
        .unwrap_err();
        assert!(
            refused.starts_with("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES: test setting, refused on the platform (INSTANCE_ID is set)"),
            "{refused}"
        );
        // outside the platform: it is used by the tests, and the configuration keeps it for the start-up log
        let local_test = from(&[
            ("BRIDGE_TRUSTED_PROXIES", "1"),
            ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "127.0.0.1"),
            ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
        ])
        .unwrap();
        assert!(local_test.local_test && local_test.comes_from_proxy("127.0.0.1".parse().unwrap()));
        assert!(
            !from(&[
                ("BRIDGE_TRUSTED_PROXIES", "1"),
                ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "192.0.2.10"),
                ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "0")
            ])
            .unwrap()
            .local_test
        );
    }

    /// `BRIDGE_TEST_PRIVATE_LOAD_TARGETS=1` lets `LOAD` read the private network and the machine itself. On the
    /// platform (`CC_REVERSE_PROXY_IPS` or `INSTANCE_ID` set), it stops start-up, named; elsewhere, the
    /// configuration keeps it for the start-up log and for the `LOAD` client.
    #[test]
    fn the_private_load_targets_test_is_refused_on_the_platform() {
        for platform in [
            &[
                ("CC_REVERSE_PROXY_IPS", "192.0.2.10"),
                ("BRIDGE_TRUSTED_PROXIES", "1"),
            ][..],
            &[("INSTANCE_ID", "instance-1")],
        ] {
            let mut settings = platform.to_vec();
            settings.push(("BRIDGE_TEST_PRIVATE_LOAD_TARGETS", "1"));
            let refused = from(&settings).unwrap_err();
            assert!(
                refused.starts_with(&format!(
                    "BRIDGE_TEST_PRIVATE_LOAD_TARGETS: test setting, refused on the platform ({} is set)",
                    platform[0].0
                )) && refused.contains("LOAD read the private network")
                    && refused.contains("remove it"),
                "{settings:?}: {refused}"
            );
            settings.pop();
            settings.push(("BRIDGE_TEST_PRIVATE_LOAD_TARGETS", "0"));
            assert!(
                !from(&settings).unwrap().private_load_targets,
                "{settings:?}"
            );
        }
        assert!(
            from(&[("BRIDGE_TEST_PRIVATE_LOAD_TARGETS", "1")])
                .unwrap()
                .private_load_targets
        );
        assert!(!from(&[]).unwrap().private_load_targets);
    }

    /// `BRIDGE_TEST_FEDERATION_HTTP=1` lets an instance outside the private network use `http`: the identity a client
    /// gives for it would be sent unencrypted over http. On the platform (`CC_REVERSE_PROXY_IPS` or `INSTANCE_ID` set), it stops the
    /// start-up, named; elsewhere, the configuration keeps it for the start-up log and for the list of instances.
    #[test]
    fn the_http_federation_test_is_refused_on_the_platform() {
        for platform in [
            &[
                ("CC_REVERSE_PROXY_IPS", "192.0.2.10"),
                ("BRIDGE_TRUSTED_PROXIES", "1"),
            ][..],
            &[("INSTANCE_ID", "instance-1")],
        ] {
            let mut settings = platform.to_vec();
            settings.push(("BRIDGE_TEST_FEDERATION_HTTP", "1"));
            let refused = from(&settings).unwrap_err();
            assert!(
                refused.starts_with(&format!(
                    "BRIDGE_TEST_FEDERATION_HTTP: test setting, refused on the platform ({} is set)",
                    platform[0].0
                )) && refused.contains("would be sent unencrypted over http")
                    && refused.contains("remove it"),
                "{settings:?}: {refused}"
            );
            settings.pop();
            assert!(!from(&settings).unwrap().federation_http, "{settings:?}");
        }
        assert!(
            from(&[("BRIDGE_TEST_FEDERATION_HTTP", "1")])
                .unwrap()
                .federation_http
        );
    }

    /// The platform changes its `CC_REVERSE_PROXY_IPS` list while restarting the applications itself: compared with a
    /// hand-made copy, `BRIDGE_TRUSTED_PROXY_ADDRESSES`, it would stop the bridge at this restart, then at each new
    /// instance. The platform's list, when set, is the list of load balancers; the hand-made copy is only used
    /// elsewhere.
    #[test]
    fn the_list_of_the_platform_is_the_list_of_the_load_balancers() {
        let ip = |text: &str| text.parse::<std::net::IpAddr>().unwrap();
        let platform = |listed: &str| {
            from(&[
                ("CC_REVERSE_PROXY_IPS", listed),
                ("BRIDGE_TRUSTED_PROXIES", "1"),
            ])
        };
        // a load balancer added by the platform: admitted, without any setting to change
        let config = platform("192.0.2.10,192.0.2.11").unwrap();
        assert!(
            config.comes_from_proxy(ip("192.0.2.11"))
                && config.comes_from_proxy(ip("192.0.2.10"))
                && !config.proxy_setting_ignored
        );
        assert!(
            !config.comes_from_proxy(ip("192.0.2.12")) && !config.comes_from_proxy(ip("10.2.0.5"))
        );
        // the forms accepted at start-up: blanks around items, end of line, duplicate, IPv6 in upper case or written in full
        let config = platform(" 192.0.2.10 , 2001:DB8:5:0:0:0:0:7,192.0.2.10\n").unwrap();
        assert_eq!(config.proxy_sources.len(), 2);
        assert!(config.comes_from_proxy(ip("2001:db8:5::7")));
        assert!(
            config
                .summary()
                .contains("1 trusted proxy(ies) (192.0.2.10/32, 2001:db8:5::7/128)"),
            "{}",
            config.summary()
        );
        // both set: only the platform's list counts, the setting is ignored (and the log records it)
        let both = from(&[
            ("CC_REVERSE_PROXY_IPS", "192.0.2.10,192.0.2.11"),
            ("BRIDGE_TRUSTED_PROXIES", "1"),
            ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "198.51.100.9"),
        ])
        .unwrap();
        assert!(
            both.proxy_setting_ignored
                && both.comes_from_proxy(ip("192.0.2.11"))
                && !both.comes_from_proxy(ip("198.51.100.9"))
        );
        // the other forms, and the addresses the bridge never admits: refused, and the message states the action
        for (listed, said) in [
            ("192.0.2.10,", "item is empty"),
            (",192.0.2.10", "item is empty"),
            ("192.0.2.10 192.0.2.11", "is not a numeric IP address"),
            ("192.0.2.10;192.0.2.11", "is not a numeric IP address"),
            ("192.0.2.10:443", "is not a numeric IP address"),
            ("[2001:db8::7]", "is not a numeric IP address"),
            ("::ffff:192.0.2.10", "write 192.0.2.10"),
            ("192.0.2.10/29", "bits outside its prefix"),
            ("100.64.0.0/10", "range wider than a /16"),
            (
                "192.0.2.10,127.0.0.1",
                "\"127.0.0.1/32\" is an address of the machine itself",
            ),
            ("::1", "contains the address of the machine itself"),
        ] {
            let refused = platform(listed).unwrap_err();
            assert!(
                refused.starts_with("CC_REVERSE_PROXY_IPS: ")
                    && refused.contains(said)
                    && refused.contains("Notify Clever Cloud support"),
                "{listed:?}: {refused}"
            );
        }
        // on the platform, without a proxy: refused, all the clients of a load balancer would be one
        assert!(from(&[("CC_REVERSE_PROXY_IPS", "192.0.2.10")]).unwrap_err().starts_with("CC_REVERSE_PROXY_IPS is set: the bridge is behind the platform's load balancers. Set BRIDGE_TRUSTED_PROXIES=1"));
        // outside the platform: the hand-made setting, with the same refusals
        assert!(
            from(&[
                ("BRIDGE_TRUSTED_PROXIES", "1"),
                ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "192.0.2.10")
            ])
            .unwrap()
            .comes_from_proxy(ip("192.0.2.10"))
        );
    }

    /// A `CC_REVERSE_PROXY_IPS` list of the form the platform gives, with invented addresses: dozens of exact addresses
    /// in `10.x`. The rule that refused all of `10.0.0.0/8` stopped the bridge on the platform.
    pub(crate) fn observed_platform_list() -> String {
        let mut listed = vec!["10.3.0.250".to_owned(), "10.4.0.17".to_owned()];
        listed.extend((0..=64).map(|last| format!("10.4.7.{last}")));
        listed.join(",")
    }

    /// A simulated interface of the machine.
    fn interface(name: &str, address: &str, prefix: Option<u8>) -> Interface {
        Interface {
            name: name.to_owned(),
            address: address.parse().unwrap(),
            prefix,
        }
    }

    /// The bridge believes the addresses the platform gives, even in `10.x`, and only refuses those that fall within a
    /// private network of the application: the subnet of a Network Group interface of the machine (`wg-…`).
    #[test]
    fn the_load_balancers_of_the_platform_are_believed_outside_the_private_networks() {
        let ip = |text: &str| text.parse::<std::net::IpAddr>().unwrap();
        let listed = observed_platform_list();
        let config = from(&[
            ("CC_REVERSE_PROXY_IPS", listed.as_str()),
            ("BRIDGE_TRUSTED_PROXIES", "1"),
        ])
        .unwrap();
        assert_eq!(config.proxy_sources.len(), 67);
        assert!(
            config.proxies_from_platform
                && config.comes_from_proxy(ip("10.3.0.250"))
                && config.comes_from_proxy(ip("10.4.7.64"))
                && !config.comes_from_proxy(ip("10.4.7.65"))
        );
        // the platform's machine: its main interface, the loopback, and the interface of its Network Group
        let machine = [
            interface("lo", "127.0.0.1", Some(8)),
            interface("lo", "::1", Some(128)),
            interface("eth0", "10.4.7.200", Some(16)),
            interface("wg-0a1b2c3d", "10.120.0.5", Some(16)),
            interface("eth0", "fe80::1", Some(64)),
        ];
        let networks = private_networks(&machine).unwrap();
        assert_eq!(
            networks,
            vec![(
                "wg-0a1b2c3d".to_owned(),
                Range {
                    base: ip("10.120.0.0"),
                    prefix: 16
                }
            )]
        );
        // the list is admitted: none of its addresses is in the private network
        let started = config
            .clone()
            .outside_private_networks(networks.clone())
            .unwrap();
        assert!(
            started
                .summary()
                .contains("private networks kept out (wg-0a1b2c3d 10.120.0.0/16)"),
            "{}",
            started.summary()
        );
        assert!(
            config
                .clone()
                .outside_private_networks(Vec::new())
                .unwrap()
                .summary()
                .contains("private networks kept out (none)")
        );
        // an address of the list in the Network Group's network: refused, the message names the address, the network and the interface
        let met = from(&[
            (
                "CC_REVERSE_PROXY_IPS",
                format!("{listed},10.120.4.7").as_str(),
            ),
            ("BRIDGE_TRUSTED_PROXIES", "1"),
        ])
        .unwrap();
        let refused = met.outside_private_networks(networks.clone()).unwrap_err();
        assert!(
            refused.starts_with("CC_REVERSE_PROXY_IPS: \"10.120.4.7/32\" falls within the private network 10.120.0.0/16 of the interface wg-0a1b2c3d")
                && refused.contains("would pass for a load balancer")
                && refused.contains("Notify Clever Cloud support"),
            "{refused}"
        );
        // a WireGuard interface that carries only its own address: its network is at least the group's /16
        let alone = private_networks(&[interface("wg-1", "10.114.0.9", Some(32))]).unwrap();
        assert_eq!(
            alone,
            vec![(
                "wg-1".to_owned(),
                Range {
                    base: ip("10.114.0.0"),
                    prefix: 16
                }
            )]
        );
        let near = from(&[
            ("CC_REVERSE_PROXY_IPS", "10.114.200.1"),
            ("BRIDGE_TRUSTED_PROXIES", "1"),
        ])
        .unwrap();
        assert!(
            near.outside_private_networks(alone)
                .unwrap_err()
                .contains("falls within the private network 10.114.0.0/16 of the interface wg-1")
        );
        // in IPv6, the interface's prefix is the network
        let v6 = private_networks(&[interface("wg-2", "fd00:1:2::5", Some(64))]).unwrap();
        let refused = from(&[
            ("CC_REVERSE_PROXY_IPS", "fd00:1:2::9"),
            ("BRIDGE_TRUSTED_PROXIES", "1"),
        ])
        .unwrap()
        .outside_private_networks(v6.clone())
        .unwrap_err();
        assert!(refused.contains("\"fd00:1:2::9/128\" falls within the private network fd00:1:2::/64 of the interface wg-2"), "{refused}");
        assert!(
            from(&[
                ("CC_REVERSE_PROXY_IPS", "fd00:1:3::9"),
                ("BRIDGE_TRUSTED_PROXIES", "1")
            ])
            .unwrap()
            .outside_private_networks(v6)
            .is_ok()
        );
        // the hand-made setting: the same refusal, with its own action
        let manual = from(&[
            ("BRIDGE_TRUSTED_PROXIES", "1"),
            ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "10.120.0.0/24"),
        ])
        .unwrap();
        let refused = manual
            .outside_private_networks(networks.clone())
            .unwrap_err();
        assert!(refused.starts_with("BRIDGE_TRUSTED_PROXY_ADDRESSES: \"10.120.0.0/24\" falls within the private network 10.120.0.0/16") && refused.contains("Admit only the addresses of the load balancers"), "{refused}");
        // the test setting lifts this refusal, like that of local addresses
        let local_test = from(&[
            ("BRIDGE_TRUSTED_PROXIES", "1"),
            ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "10.120.0.5"),
            ("BRIDGE_TEST_LOCAL_TRUSTED_PROXIES", "1"),
        ])
        .unwrap();
        assert!(local_test.outside_private_networks(networks).is_ok());
        // a WireGuard interface without a readable netmask: fail fast, nothing is guessed
        let refused = private_networks(&[interface("wg-3", "10.115.0.2", None)]).unwrap_err();
        assert!(
            refused.starts_with("interface wg-3: the address 10.115.0.2 has no readable netmask")
                && refused.contains("does not start"),
            "{refused}"
        );
        // another interface without a netmask does not count
        assert_eq!(
            private_networks(&[interface("eth1", "10.115.0.2", None)]).unwrap(),
            Vec::new()
        );
    }

    /// Reading the machine's interfaces works here: the loopback is there, with its netmask.
    #[test]
    fn the_interfaces_of_the_machine_are_read() {
        let interfaces = machine_interfaces().unwrap();
        assert!(
            interfaces.iter().any(|interface| interface.address
                == std::net::IpAddr::V4(std::net::Ipv4Addr::LOCALHOST)
                && interface.prefix == Some(8)),
            "{interfaces:?}"
        );
    }

    #[test]
    fn every_setting_has_a_default() {
        let config = from(&[]).unwrap();
        assert_eq!(config.workers, 8);
        assert_eq!(config.request_time, Some(Duration::from_secs(300)));
        assert_eq!(config.greycat_time, Duration::from_secs(600));
        assert_eq!((config.calls_max, config.rows_max), (200_000, 50_000_000));
        assert_eq!(
            (config.answer_max, config.body_max, config.document_max),
            (64 << 20, 48 << 20, 256 << 20)
        );
        // the body accepted by default is a document that the memory of a request can write
        assert_eq!(
            (config.upload_max(), config.memory_max),
            (48 << 20, 256 << 20)
        );
        let small = from(&[
            ("BRIDGE_UPLOAD_MAX_MIB", "128"),
            ("BRIDGE_REQUEST_MEMORY_MAX_MIB", "100"),
        ])
        .unwrap();
        assert_eq!((small.body_max, small.upload_max()), (128 << 20, 20 << 20));
        assert!(
            small
                .summary()
                .contains("body 128 MiB (document to write: 20 MiB)"),
            "{}",
            small.summary()
        );
        assert_eq!(
            from(&[
                ("BRIDGE_UPLOAD_MAX_MIB", "128"),
                ("BRIDGE_REQUEST_MEMORY_MAX_MIB", "0")
            ])
            .unwrap()
            .upload_max(),
            128 << 20
        );
        assert_eq!(config.send_time, Duration::from_secs(300));
        // operations: a client takes no more than half of the threads, JSON log, no CORS, /metrics behind an account
        assert_eq!((config.rate_per_minute, config.client_running_max), (0, 4));
        assert_eq!(
            from(&[("BRIDGE_CONCURRENT_REQUESTS", "1")])
                .unwrap()
                .client_running_max,
            1
        );
        assert_eq!((config.open_per_client, config.held_max), (8, 512 << 20));
        assert!(config.log_json && !config.metrics_open && config.cors_origin.is_none());
        assert_eq!(config.stop_time, Duration::from_secs(30));
        assert_eq!(config.revoked_every, Duration::from_secs(30));
        assert_eq!(
            from(&[("BRIDGE_REVOKED_LIST_REFRESH_SECONDS", "5")])
                .unwrap()
                .revoked_every,
            Duration::from_secs(5)
        );
        assert!(from(&[("BRIDGE_REVOKED_LIST_REFRESH_SECONDS", "0")]).is_err());
        // the bounds of the federated queries of the GreyCat-native architecture
        assert_eq!(
            (config.injected_max, config.rewritten_max),
            (10_000, 512 << 10)
        );
        let federated = from(&[
            ("BRIDGE_FEDERATION_SOLUTIONS_MAX", "50"),
            ("BRIDGE_FEDERATION_QUERY_TEXT_MAX_KIB", "8"),
        ])
        .unwrap();
        assert_eq!(
            (federated.injected_max, federated.rewritten_max),
            (50, 8 << 10)
        );
        assert!(from(&[("BRIDGE_FEDERATION_SOLUTIONS_MAX", "0")]).is_err());
        // the ceiling of federated calls per client and per minute: strict form,
        // below the default 30 refusals per minute of a called instance
        assert_eq!(config.federation_per_minute, 10);
        assert!(
            config.federation_per_minute < config.failures_per_minute,
            "{} {}",
            config.federation_per_minute,
            config.failures_per_minute
        );
        assert_eq!(
            from(&[("BRIDGE_FEDERATION_CALLS_PER_MINUTE", "5")])
                .unwrap()
                .federation_per_minute,
            5
        );
        for wrong in ["0", "-1", "five", "1e3", "1000001"] {
            assert!(
                from(&[("BRIDGE_FEDERATION_CALLS_PER_MINUTE", wrong)]).is_err(),
                "{wrong}"
            );
            assert!(
                from(&[("BRIDGE_FEDERATION_CALLS_PER_MINUTE_48", wrong)]).is_err(),
                "{wrong}"
            );
        }
        // the ceiling of a /48 also stays below the 30 refusals of a called instance
        assert_eq!(
            (
                config.federation_per_48_per_minute,
                from(&[("BRIDGE_FEDERATION_CALLS_PER_MINUTE_48", "7")])
                    .unwrap()
                    .federation_per_48_per_minute
            ),
            (20, 7)
        );
        assert!(
            config.federation_per_minute < config.federation_per_48_per_minute
                && config.federation_per_48_per_minute < config.failures_per_minute
        );
    }

    #[test]
    fn the_settings_of_operation_are_read_too() {
        let config = from(&[
            ("BRIDGE_CLIENT_REQUESTS_PER_MINUTE", "600"),
            ("BRIDGE_CLIENT_CONCURRENCY_LIMIT", "4"),
            ("BRIDGE_LOG_FORMAT", "text"),
            ("BRIDGE_CORS_ORIGIN", "*"),
            ("BRIDGE_METRICS_OPEN", "1"),
            ("BRIDGE_SHUTDOWN_GRACE_SECONDS", "5"),
        ])
        .unwrap();
        assert_eq!(
            (config.rate_per_minute, config.client_running_max),
            (600, 4)
        );
        assert!(!config.log_json && config.metrics_open);
        assert_eq!(config.cors_origin.as_deref(), Some("*"));
        assert_eq!(config.stop_time, Duration::from_secs(5));
        assert!(config.summary().contains("per client: 600 per minute and 4 at the same time, log text, CORS *, /metrics open, 0 trusted proxy(ies)"));
        assert_eq!(
            from(&[("BRIDGE_LOG_FORMAT", "xml")]).unwrap_err(),
            "BRIDGE_LOG_FORMAT: \"xml\" is neither json nor text"
        );
    }

    #[test]
    fn the_proxy_queue_failure_and_read_settings_have_safe_defaults() {
        let config = from(&[]).unwrap();
        // without a setting, the X-Forwarded-For header is not believed
        assert_eq!(
            (
                config.trusted_proxies,
                config.queue_max,
                config.failures_per_minute
            ),
            (0, 64, 30)
        );
        // the read timeout: 2 s by default, strict form
        assert_eq!(
            (
                config.read_max,
                from(&[("BRIDGE_REQUEST_READ_TIMEOUT_MILLISECONDS", "500")])
                    .unwrap()
                    .read_max
            ),
            (Duration::from_millis(2000), Duration::from_millis(500))
        );
        assert!(
            config.summary().contains("read 2000 ms at most"),
            "{}",
            config.summary()
        );
        for wrong in [
            "0",
            "99",
            "600001",
            "-5",
            "+5",
            " 500",
            "500 ",
            "0500",
            "5e2",
            "2s",
            "two thousand",
            "1.5",
        ] {
            let refused = from(&[("BRIDGE_REQUEST_READ_TIMEOUT_MILLISECONDS", wrong)]).unwrap_err();
            assert!(
                refused.starts_with("BRIDGE_REQUEST_READ_TIMEOUT_MILLISECONDS: "),
                "{wrong}: {refused}"
            );
        }
        // a text longer than what the stack holds is refused at start-up
        assert_eq!(
            from(&[("BRIDGE_QUERY_TEXT_MAX_KIB", "80")])
                .unwrap()
                .text_max,
            80 << 10
        );
        assert_eq!(
            from(&[("BRIDGE_QUERY_TEXT_MAX_KIB", "2048")]).unwrap_err(),
            "BRIDGE_QUERY_TEXT_MAX_KIB: 2048 is too large, 80 at most"
        );
        assert_eq!(
            (
                config.write_wait,
                from(&[("BRIDGE_WRITE_LOCK_WAIT_SECONDS", "15")])
                    .unwrap()
                    .write_wait
            ),
            (Duration::from_secs(30), Duration::from_secs(15))
        );
        // the computation time under the lock has its bound, strict form
        assert_eq!(
            (
                config.lock_max,
                from(&[("BRIDGE_WRITE_LOCK_HOLD_MAX_SECONDS", "2")])
                    .unwrap()
                    .lock_max
            ),
            (Duration::from_secs(10), Duration::from_secs(2))
        );
        assert!(
            config
                .summary()
                .contains("write lock awaited 30 s and held 10 s at most"),
            "{}",
            config.summary()
        );
        for wrong in [
            "0", "86401", "-5", "+5", " 30", "30 ", "030", "3e1", "30s", "thirty", "1.5", "",
        ] {
            let refused = from(&[("BRIDGE_WRITE_LOCK_HOLD_MAX_SECONDS", wrong)]).unwrap_err();
            assert!(
                refused.starts_with("BRIDGE_WRITE_LOCK_HOLD_MAX_SECONDS: "),
                "{wrong:?}: {refused}"
            );
        }
        // the bound of the computation under the lock stays below the wait for the lock, or the bridge does not start;
        // without a wait (0), nothing to compare
        assert!(config.lock_max < config.write_wait);
        for (lock, wait) in [("30", "30"), ("31", "30"), ("10", "10"), ("5", "2")] {
            let refused = from(&[
                ("BRIDGE_WRITE_LOCK_HOLD_MAX_SECONDS", lock),
                ("BRIDGE_WRITE_LOCK_WAIT_SECONDS", wait),
            ])
            .unwrap_err();
            assert!(
                refused.starts_with("BRIDGE_WRITE_LOCK_HOLD_MAX_SECONDS (")
                    && refused.contains("must stay below BRIDGE_WRITE_LOCK_WAIT_SECONDS"),
                "{lock} {wait}: {refused}"
            );
        }
        assert_eq!(
            from(&[("BRIDGE_WRITE_LOCK_WAIT_SECONDS", "5")]).unwrap_err(),
            "BRIDGE_WRITE_LOCK_HOLD_MAX_SECONDS (10 s) must stay below BRIDGE_WRITE_LOCK_WAIT_SECONDS (5 s): otherwise a write that arrives during the computation of another waits longer than its allowed wait and receives 503"
        );
        assert_eq!(
            from(&[
                ("BRIDGE_WRITE_LOCK_HOLD_MAX_SECONDS", "29"),
                ("BRIDGE_WRITE_LOCK_WAIT_SECONDS", "30")
            ])
            .unwrap()
            .lock_max,
            Duration::from_secs(29)
        );
        assert_eq!(
            from(&[("BRIDGE_WRITE_LOCK_WAIT_SECONDS", "0")])
                .unwrap()
                .write_wait,
            Duration::ZERO
        );
        assert_eq!(config.health_time, Duration::from_secs(5));
        let set = from(&[
            ("BRIDGE_TRUSTED_PROXIES", "1"),
            ("BRIDGE_TRUSTED_PROXY_ADDRESSES", "192.0.2.10"),
            ("BRIDGE_HEALTH_CHECK_TIMEOUT_SECONDS", "2"),
            ("BRIDGE_QUEUE_MAX", "8"),
            ("BRIDGE_REFUSED_CREDENTIALS_PER_MINUTE", "5"),
        ])
        .unwrap();
        assert_eq!(
            (
                set.trusted_proxies,
                set.queue_max,
                set.health_time,
                set.failures_per_minute
            ),
            (1, 8, Duration::from_secs(2), 5)
        );
        // a second count of refusals, per /48, higher than that of an address
        assert_eq!(
            (
                config.failures_per_48_per_minute,
                from(&[("BRIDGE_REFUSED_CREDENTIALS_PER_MINUTE_48", "0")])
                    .unwrap()
                    .failures_per_48_per_minute
            ),
            (120, 0)
        );
        assert!(config.failures_per_48_per_minute > config.failures_per_minute);
        assert!(
            config
                .summary()
                .contains("30 refusals per minute and per address, 120 per IPv6 /48"),
            "{}",
            config.summary()
        );
        // an unreadable origin is not ignored silently
        assert!(
            from(&[("BRIDGE_CORS_ORIGIN", "https://a.test\nX: y")])
                .unwrap_err()
                .starts_with("BRIDGE_CORS_ORIGIN")
        );
        assert!(from(&[("BRIDGE_CORS_ORIGIN", "https://example.test")]).is_ok());
    }

    #[test]
    fn the_environment_changes_each_setting() {
        let config = from(&[
            ("BRIDGE_CONCURRENT_REQUESTS", "32"),
            ("BRIDGE_REQUEST_TIMEOUT_SECONDS", "60"),
            ("BRIDGE_GREYCAT_CALL_TIMEOUT_SECONDS", "45"),
            ("BRIDGE_GREYCAT_CALLS_MAX", "10"),
            ("BRIDGE_TRIPLES_READ_MAX", " 1000 "),
            ("BRIDGE_RESPONSE_MAX_MIB", "8"),
            ("BRIDGE_UPLOAD_MAX_MIB", "2"),
            ("BRIDGE_FETCHED_DOCUMENT_MAX_MIB", "3"),
        ])
        .unwrap();
        assert_eq!(config.workers, 32);
        assert_eq!(config.request_time, Some(Duration::from_secs(60)));
        assert_eq!(config.greycat_time, Duration::from_secs(45));
        assert_eq!((config.calls_max, config.rows_max), (10, 1000));
        assert_eq!(
            (config.answer_max, config.body_max, config.document_max),
            (8 << 20, 2 << 20, 3 << 20)
        );
        assert!(
            config
                .summary()
                .contains("32 simultaneous requests, request 60 s at most")
        );
    }

    #[test]
    fn zero_takes_a_limit_away_where_that_makes_sense() {
        let config = from(&[
            ("BRIDGE_REQUEST_TIMEOUT_SECONDS", "0"),
            ("BRIDGE_GREYCAT_CALLS_MAX", "0"),
            ("BRIDGE_TRIPLES_READ_MAX", "0"),
        ])
        .unwrap();
        assert_eq!(config.request_time, None);
        assert_eq!((config.calls_max, config.rows_max), (0, 0));
        assert!(config.summary().contains("without maximum duration"));
        assert!(config.summary().contains("no limit calls"));
    }

    #[test]
    fn a_setting_that_cannot_be_read_stops_the_start() {
        assert_eq!(
            from(&[("BRIDGE_REQUEST_TIMEOUT_SECONDS", "5 min")]).unwrap_err(),
            "BRIDGE_REQUEST_TIMEOUT_SECONDS: \"5 min\" is not an integer"
        );
        assert_eq!(
            from(&[("BRIDGE_CONCURRENT_REQUESTS", "0")]).unwrap_err(),
            "BRIDGE_CONCURRENT_REQUESTS: 0 is too small, 1 at least"
        );
        assert!(from(&[("BRIDGE_RESPONSE_MAX_MIB", "-1")]).is_err());
        assert!(from(&[("BRIDGE_UPLOAD_MAX_MIB", "0")]).is_err());
    }

    /// A huge setting is refused with its name: silently misread, it would give a ceiling of 0, or a panic at each
    /// request.
    #[test]
    fn a_setting_too_large_is_refused_with_its_name() {
        for (name, value) in [
            ("BRIDGE_UPLOAD_MAX_MIB", "18446744073709551615"),
            ("BRIDGE_RESPONSE_MAX_MIB", "17592186044416"),
            ("BRIDGE_REQUEST_TIMEOUT_SECONDS", "18446744073709551615"),
            ("BRIDGE_GREYCAT_CALL_TIMEOUT_SECONDS", "99999999999"),
            ("BRIDGE_CONCURRENT_REQUESTS", "100000"),
            ("BRIDGE_SHUTDOWN_GRACE_SECONDS", "18446744073709551615"),
            ("BRIDGE_QUEUE_MAX", "99999999999"),
        ] {
            let refused = from(&[(name, value)]).unwrap_err();
            assert!(
                refused.starts_with(name) && refused.contains("too large"),
                "{refused}"
            );
        }
        // the largest admitted values overflow no computation
        let config = from(&[
            ("BRIDGE_UPLOAD_MAX_MIB", "1048576"),
            ("BRIDGE_REQUEST_TIMEOUT_SECONDS", "31536000"),
        ])
        .unwrap();
        assert_eq!(config.body_max, 1 << 40);
        assert!(
            std::time::Instant::now()
                .checked_add(config.request_time.unwrap())
                .is_some()
        );
    }

    #[test]
    fn the_connections_have_their_own_limits() {
        let config = from(&[]).unwrap();
        assert_eq!(
            (
                config.connections_max,
                config.head_time,
                config.body_time,
                config.write_time
            ),
            (
                1000,
                Duration::from_secs(10),
                Duration::from_secs(60),
                Duration::from_secs(30)
            )
        );
        let set = from(&[
            ("BRIDGE_CONNECTIONS_MAX", "50"),
            ("BRIDGE_HEADERS_TIMEOUT_SECONDS", "2"),
            ("BRIDGE_BODY_TIMEOUT_SECONDS", "3"),
            ("BRIDGE_SEND_RATE_GRACE_SECONDS", "4"),
        ])
        .unwrap();
        assert_eq!(
            (
                set.connections_max,
                set.head_time,
                set.body_time,
                set.write_time
            ),
            (
                50,
                Duration::from_secs(2),
                Duration::from_secs(3),
                Duration::from_secs(4)
            )
        );
        assert!(from(&[("BRIDGE_CONNECTIONS_MAX", "0")]).is_err());
    }

    /// A bridge with tokens and no password account does not start, except as a public read-only bridge
    /// (`BRIDGE_PUBLIC_READ=1`, without a GreyCat write account). A bridge without tokens is not concerned.
    #[test]
    fn a_bridge_with_tokens_and_no_account_starts_only_public_and_read_only() {
        // (tokens, no account, GreyCat write account, BRIDGE_PUBLIC_READ)
        let refused = open_with_tokens(true, true, true, false).unwrap_err();
        assert!(
            refused.contains("no password account") && refused.contains("BRIDGE_PUBLIC_READ=1"),
            "{refused}"
        );
        assert!(open_with_tokens(true, true, false, false).is_err());
        assert!(
            open_with_tokens(true, true, true, true)
                .unwrap_err()
                .contains("remove GREYCAT_WRITE_USER")
        );
        assert_eq!(open_with_tokens(true, true, false, true), Ok(()));
        // with an account, or without tokens (local test bench, bridge without an account of the public federation): starts
        for writable in [false, true] {
            assert_eq!(open_with_tokens(true, false, writable, false), Ok(()));
            assert_eq!(open_with_tokens(false, true, writable, false), Ok(()));
            assert_eq!(open_with_tokens(false, false, writable, false), Ok(()));
        }
        // a pointless setting is reported
        assert!(
            open_with_tokens(false, true, false, true).is_err()
                && open_with_tokens(true, false, false, true).is_err()
        );
    }

    /// `BRIDGE_INSTANCE_NAME`: optional without tokens, mandatory with them, and of strict form in every case.
    #[test]
    fn the_name_of_the_instance_is_required_with_tokens_and_has_a_strict_form() {
        let of = |pairs: &[(&str, &str)]| {
            instance(|name| {
                pairs
                    .iter()
                    .find(|(key, _)| *key == name)
                    .map(|(_, value)| (*value).to_owned())
            })
        };
        assert_eq!(of(&[]), Ok(None));
        assert_eq!(
            of(&[("BRIDGE_INSTANCE_NAME", "triplestore-a")]),
            Ok(Some("triplestore-a".into()))
        );
        assert_eq!(
            of(&[
                ("BRIDGE_INSTANCE_NAME", "triplestore-b"),
                ("BRIDGE_BISCUIT_PUBLIC_KEY", "abcd")
            ]),
            Ok(Some("triplestore-b".into()))
        );
        // tokens on without a name: the bridge does not start, and the message says what to do
        let missing = of(&[("BRIDGE_BISCUIT_PUBLIC_KEY", "abcd")]).unwrap_err();
        assert!(
            missing.starts_with("BRIDGE_INSTANCE_NAME missing")
                && missing.contains("BRIDGE_INSTANCE_NAME=triplestore-a")
                && missing.contains("lower-case"),
            "{missing}"
        );
        for wrong in ["Triplestore-A", "base a", "a_b", "é", " triplestore-a"] {
            for with_tokens in [false, true] {
                let mut pairs = vec![("BRIDGE_INSTANCE_NAME", wrong)];
                if with_tokens {
                    pairs.push(("BRIDGE_BISCUIT_PUBLIC_KEY", "abcd"));
                }
                assert!(
                    of(&pairs)
                        .unwrap_err()
                        .starts_with("BRIDGE_INSTANCE_NAME: "),
                    "{wrong}"
                );
            }
        }
    }

    /// `BRIDGE_LISTEN_ADDRESS`: the machine alone by default, otherwise a numeric IP address, and nothing else.
    #[test]
    fn the_listen_address_is_the_machine_itself_by_default_and_has_a_strict_form() {
        let of = |pairs: &[(&str, &str)]| {
            listen_address(|name| {
                pairs
                    .iter()
                    .find(|(key, _)| *key == name)
                    .map(|(_, value)| (*value).to_owned())
            })
        };
        assert_eq!(of(&[]), Ok("127.0.0.1".parse().unwrap()));
        for given in ["0.0.0.0", "10.2.3.4", "::", "::1", "fd00::1"] {
            assert_eq!(
                of(&[("BRIDGE_LISTEN_ADDRESS", given)]),
                Ok(given.parse().unwrap()),
                "{given}"
            );
        }
        for wrong in [
            "localhost",
            "[::1]",
            "0.0.0.0:8080",
            " 127.0.0.1",
            "127.0.0.01",
            "127.1",
            "fe80::1%en0",
            "everything",
        ] {
            assert!(
                of(&[("BRIDGE_LISTEN_ADDRESS", wrong)])
                    .unwrap_err()
                    .starts_with("BRIDGE_LISTEN_ADDRESS: "),
                "{wrong}"
            );
        }
        // set but empty: refused at start-up, rather than silently falling back on the default
        let given = |pairs: &[(&str, &str)]| {
            checked_environment(
                pairs
                    .iter()
                    .map(|(name, value)| ((*name).to_owned(), (*value).to_owned())),
            )
        };
        assert!(given(&[("BRIDGE_LISTEN_ADDRESS", "0.0.0.0")]).is_ok());
        assert!(
            given(&[("BRIDGE_LISTEN_ADDRESS", "")])
                .unwrap_err()
                .contains("set but empty")
        );
    }

    /// `PORT`: 8080 by default, otherwise a decimal integer from 0 to 65535 (0: a port picked by the system).
    #[test]
    fn the_port_is_8080_by_default_and_has_a_strict_form() {
        let of = |pairs: &[(&str, &str)]| {
            port(|name| {
                pairs
                    .iter()
                    .find(|(key, _)| *key == name)
                    .map(|(_, value)| (*value).to_owned())
            })
        };
        assert_eq!(of(&[]), Ok(8080));
        for (given, expected) in [("0", 0), ("1", 1), ("8080", 8080), ("65535", 65535)] {
            assert_eq!(of(&[("PORT", given)]), Ok(expected), "{given}");
        }
        for wrong in [
            "00", "08080", "65536", "99999999", "-1", "+80", " 80", "80 ", "eight", "0x50",
        ] {
            assert!(
                of(&[("PORT", wrong)]).unwrap_err().starts_with("PORT: "),
                "{wrong}"
            );
        }
    }

    /// `BRIDGE_TEST_LAUNCH_REFUSALS`: absent, no refusal; set, a decimal integer from 1 to 100, any other form stops
    /// the start-up.
    #[test]
    fn the_launch_refusals_for_tests_are_bounded_and_have_a_strict_form() {
        let of = |pairs: &[(&str, &str)]| {
            launch_refusals(|name| {
                pairs
                    .iter()
                    .find(|(key, _)| *key == name)
                    .map(|(_, value)| (*value).to_owned())
            })
        };
        assert_eq!(of(&[]), Ok(0));
        for (given, expected) in [("1", 1), ("2", 2), ("100", 100)] {
            assert_eq!(
                of(&[("BRIDGE_TEST_LAUNCH_REFUSALS", given)]),
                Ok(expected),
                "{given}"
            );
        }
        for wrong in ["0", "01", "101", "1000", "-1", "+1", " 1", "un", "1.0"] {
            assert!(
                of(&[("BRIDGE_TEST_LAUNCH_REFUSALS", wrong)])
                    .unwrap_err()
                    .starts_with("BRIDGE_TEST_LAUNCH_REFUSALS: "),
                "{wrong}"
            );
        }
    }

    /// A misspelt setting, or one turned on with "true", is not ignored silently: it stops start-up.
    #[test]
    fn an_unknown_setting_or_an_odd_flag_stops_the_start() {
        let given = |pairs: &[(&str, &str)]| {
            checked_environment(
                pairs
                    .iter()
                    .map(|(name, value)| ((*name).to_owned(), (*value).to_owned())),
            )
        };
        assert!(
            given(&[
                ("BRIDGE_REQUEST_TIMEOUT_SECONDS", "5"),
                ("PATH", "/bin"),
                ("BRIDGE_TRACE_GREYCAT_CALLS", "1"),
                ("BRIDGE_FEDERATION", "0"),
                ("BRIDGE_ENGINE", "greycat")
            ])
            .is_ok()
        );
        assert!(
            given(&[("BRIDGE_REQUESTS_TIMEOUT_SECONDS", "5")])
                .unwrap_err()
                .starts_with("BRIDGE_REQUESTS_TIMEOUT_SECONDS")
        );
        assert!(given(&[("BRIDGE_CONCURRENT_REQUEST", "2")]).is_err());
        assert!(given(&[("SPARQL_USERNAME", "x")]).is_err());
        // a name outside the controlled prefixes is not the bridge's: it is left to whoever reads it
        assert!(given(&[("OTHER_TOOL_SETTING", "x")]).is_ok());
        // GreyCat's settings too, the private key never, a secret never empty
        assert!(
            given(&[("GREYCAT_WRITE_USR", "x")]).is_err()
                && given(&[("GREYCAT_PASSWORDS", "x")]).is_err()
        );
        assert!(
            given(&[("BRIDGE_BISCUIT_PRIVATE_KEY", "abcd")])
                .unwrap_err()
                .contains("must not be set")
        );
        for name in [
            "SPARQL_PASSWORD",
            "SPARQL_USER",
            "BRIDGE_BISCUIT_PUBLIC_KEY",
            "GREYCAT_PASSWORD",
            "GREYCAT_URL",
        ] {
            assert!(
                given(&[(name, "")]).unwrap_err().contains("set but empty"),
                "{name}"
            );
            assert!(given(&[(name, "  ")]).is_err(), "{name}");
        }
        for (name, value) in [
            ("BRIDGE_METRICS_OPEN", "true"),
            ("BRIDGE_TEST_PRIVATE_LOAD_TARGETS", "yes"),
            ("BRIDGE_ENGINE", "GreyCat"),
        ] {
            assert!(
                given(&[(name, value)]).unwrap_err().starts_with(name),
                "{name}"
            );
        }
        assert!(
            given(&[("BRIDGE_INSTANCE_NAME", "")])
                .unwrap_err()
                .contains("set but empty")
        );
        // each setting read by `Config::read` is in the list of known settings
        let source = include_str!("config.rs");
        for part in source.split("number(\"").skip(1) {
            let name = part.split('"').next().unwrap();
            assert!(KNOWN.contains(&name), "{name} is missing from KNOWN");
        }
    }

    /// A pod is recognised as the platform by `KUBERNETES_SERVICE_HOST`, as the launcher and the GreyCat installer
    /// recognise it: every test setting is refused there, named with this variable.
    #[test]
    fn a_kubernetes_pod_is_recognised_as_the_platform() {
        for test_setting in [
            "BRIDGE_TEST_PRIVATE_LOAD_TARGETS",
            "BRIDGE_TEST_FEDERATION_HTTP",
            "BRIDGE_TEST_LAUNCH_REFUSALS",
        ] {
            let refused =
                from(&[("KUBERNETES_SERVICE_HOST", "10.0.0.1"), (test_setting, "1")]).unwrap_err();
            assert!(
                refused.starts_with(&format!(
                    "{test_setting}: test setting, refused on the platform (KUBERNETES_SERVICE_HOST is set)"
                )),
                "{refused}"
            );
        }
        assert!(from(&[("KUBERNETES_SERVICE_HOST", "10.0.0.1")]).is_ok());
    }
}
