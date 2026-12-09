# Triple store: settings

This page is for the operator who installs or tunes the triple store: it lists every setting of the bridge, of GreyCat and of the tools, with its default and when to change it.
Every setting is an environment variable. Most keep their default. To get started, see [deployment.md](deployment.md); for the procedures that use these settings, see [operations.md](operations.md).

## The settings to set first

| Setting | Default | Why you set it |
|---|---|---|
| `GREYCAT_URL` | Required | GreyCat's address on the private network, for the bridge. |
| `GREYCAT_USER`, `GREYCAT_PASSWORD` | `reader` | The bridge's read account in GreyCat. |
| `GREYCAT_WRITE_USER`, `GREYCAT_WRITE_PASSWORD` | None: read-only bridge | The bridge's write account, `writer`. |
| `SPARQL_USER`, `SPARQL_PASSWORD`, `SPARQL_WRITE_USER`, `SPARQL_WRITE_PASSWORD` or `SPARQL_ACCOUNTS` | None: **open access** | The accounts clients use. |
| `GC_ADMIN_PASSWORD`, `GC_AUTOMATE_PASSWORD`, `GC_READER_PASSWORD`, `GC_WRITER_PASSWORD`, `GC_EDITOR_PASSWORD` | None | The GreyCat accounts. At least 32 characters. `editor` (role `full_admin`) exists only with its password. |
| `GC_STORE_DIR` | `store` | The storage folder, on the persistent volume. |
| `GC_CACHE` | `1GB` | GreyCat's cache: set it from the machine's memory. |
| `GREYCAT_REQUEST_TTL` | `7200s` | GreyCat's last-resort deadline: set it from the bridge's timeouts ([Timeouts](#timeouts-from-the-outside-in)). |
| `BRIDGE_LISTEN_ADDRESS` | `127.0.0.1` | `0.0.0.0` behind a load balancer. |
| `BRIDGE_TRUSTED_PROXIES` | 0 | 1 behind the platform's load balancer. |
| `BRIDGE_PUBLIC_URL` | None | The public address of the endpoint. |
| `BRIDGE_CLIENT_REQUESTS_PER_MINUTE` | 0 (off) | A rate per client, once the service is live. |
| `BRIDGE_WRITE_MIB_PER_MINUTE` | 64 | Write volume per client, set from the disk size. |
| `BRIDGE_BISCUIT_PUBLIC_KEY`, `BRIDGE_INSTANCE_NAME` | None | To accept tokens. |

## How settings are read

| Where | When | A bad value |
|---|---|---|
| Bridge (`BRIDGE_`, `SPARQL_`, `GREYCAT_`) | At start-up | Stops the bridge, naming the variable, never its value. An unknown name with these prefixes stops it too. |
| GreyCat launcher (`GC_`, `GREYCAT_`, `LOCK_`) | At start-up | Stops start-up. An unknown or misspelt name stops it too. |
| GreyCat program (`TRIPLESTORE_`) | Checked by the launcher at start-up, then read by GreyCat on every request | Not a whole number, or out of range: start-up stops. |
| Tools | When each tool starts | Stops the tool, naming the variable. |

<details>
<summary>What the GreyCat launcher also refuses</summary>

- The only `GREYCAT_` names accepted on GreyCat are those listed in this page. Any other stops start-up: set on GreyCat, `GREYCAT_USER` would serve anonymous requests under that account, and `GREYCAT_URL` would send the root token elsewhere.
- A `.env` file in the server folder stops start-up, even empty: GreyCat would read it and bypass these checks.
- A control character (line feed, tab) in a `GC_`, `TRIPLESTORE_` or `GREYCAT_` value stops start-up.
- `run.sh` calls GreyCat on `127.0.0.1` without any proxy: `http_proxy`, `ALL_PROXY` and `~/.curlrc` have no effect.
- `GREYCAT_PORT` is refused: use `GC_PORT`. Backups always go to `GC_STORE_DIR/backups`.

</details>

## Bridge

On Clever Cloud, `extensions/sparql/deploy` takes these settings in its `bridge_settings` variable, except those its `variables.tf` refuses. `examples/sparql` passes its own `bridge_settings` variable to it and always adds `BRIDGE_UNION_DEFAULT_GRAPH=1`.

The last column says what the client gets when the limit is reached.

### Limits of a request

| Name | Default | Meaning | When exceeded |
|---|---|---|---|
| `BRIDGE_REQUEST_TIMEOUT_SECONDS` | 300 | Longest request. 0: none. | 504 |
| `BRIDGE_GREYCAT_CALL_TIMEOUT_SECONDS` | 600 | Longest call to GreyCat. On a write, a 502 means the write may have gone through. | 502 |
| `BRIDGE_GREYCAT_CALLS_MAX` | 200,000 | Calls to GreyCat per request on `/sparql`. 0: none. | 500 |
| `BRIDGE_TRIPLES_READ_MAX` | 50,000,000 | Triples read from GreyCat per request on `/sparql`. 0: none. | 500 |
| `BRIDGE_RESPONSE_MAX_MIB` | 64 | Largest response. Keep it under a third of `BRIDGE_REQUEST_MEMORY_MAX_MIB` and a quarter of `BRIDGE_PENDING_MEMORY_MAX_MIB`. | 500 |
| `BRIDGE_UPLOAD_MAX_MIB` | 48 | Largest document sent to `/store`. The applied limit is at most a fifth of `BRIDGE_REQUEST_MEMORY_MAX_MIB`, stated at start-up. | 413 |
| `BRIDGE_FETCHED_DOCUMENT_MAX_MIB` | 256 | Largest document fetched by `LOAD`, or `SERVICE` response. A fetch also stops after 30 s, after 10 s with no byte, or below 64 KiB/s. | 502 |
| `BRIDGE_REQUEST_READ_TIMEOUT_MILLISECONDS` | 2000 | Time to read the query text and its documents, whole request. 100 to 600,000. Raise it with `BRIDGE_REQUEST_MEMORY_MAX_MIB`. | 400 (502 for a `LOAD` document) |
| `BRIDGE_QUERY_TREE_HEIGHT_MAX` | 2000 | Deepest parsed query on `/sparql`. | 400 |
| `BRIDGE_QUERY_TEXT_MAX_KIB` | 64 | Largest query or update text. 80 at most. | 413 |
| `BRIDGE_IRI_MAX_BYTES` | 4,096 | Longest IRI or blank node label in a write. 256 to 16,384. Keep it equal to `TRIPLESTORE_IRI_MAX_BYTES`. Language tags are capped at 64 bytes. | 400 |
| `BRIDGE_QUERY_COMPLEXITY_MAX` | 2000 | Query complexity on `/sparql`: 16 points per triple pattern, 8 per path step, 1 per operator. 0: none. | 400 |
| `BRIDGE_REQUEST_MEMORY_MAX_MIB` | 256 | Memory of one request. Keep `BRIDGE_CONCURRENT_REQUESTS` times this within the machine's memory. 0: none. | 500 |
| `BRIDGE_HEALTH_CHECK_TIMEOUT_SECONDS` | 5 | Longest `/health` check. Its answer is reused for 2 s. | 503 |

<details>
<summary>The read timeout and JSON-LD documents (<code>BRIDGE_REQUEST_READ_TIMEOUT_MILLISECONDS</code>)</summary>

The timeout does not grow with what is read, so it cannot be bought with padding. An honest 47 MiB JSON-LD document, the largest that can be uploaded, passes on a loaded machine.

Known limit: a JSON-LD 1.1 document with a context scoped to a type or a property (as ActivityStreams and Verifiable Credentials use) is read in a time that follows the number of context terms times the number of objects. On a 16-core Linux x86_64 machine, with a context the size of schema.org's (2,700 terms), 8,000 objects (711 KB) do not pass the default timeout. The refusal names this form and this setting. Convert such documents to N-Triples, send them in parts, or raise this timeout.

</details>

### Clients and concurrency

| Name | Default | Meaning | When exceeded |
|---|---|---|---|
| `BRIDGE_CONCURRENT_REQUESTS` | 8 | Requests processed at once. | Queued |
| `BRIDGE_QUEUE_MAX` | 64 | Requests waiting for a worker thread, and writes waiting for the write lock. | 503 |
| `BRIDGE_CLIENT_REQUESTS_PER_MINUTE` | 0 (off) | Requests per minute per client. Set it once live. | 429 |
| `BRIDGE_CLIENT_CONCURRENCY_LIMIT` | Half of `BRIDGE_CONCURRENT_REQUESTS` (4) | Requests in progress per client. 0: off. | 429 |
| `BRIDGE_WRITE_MIB_PER_MINUTE` | 64 | Bytes a client may write per sliding minute: bodies (at least 64 KiB each), `LOAD` documents and the triples GreyCat writes or removes. 1 to 65,536, always on. Set it from the disk size ([operations.md](operations.md#the-safety-net-against-disk-exhaustion)). | 429 with `Retry-After: 60`; 413 for a write larger than the quota; 409 if an update needs more on its second run |
| `BRIDGE_STORE_SIZE_POLL_SECONDS` | 15 | How often the bridge reads GreyCat's storage size for `/metrics`. 1 to 3,600. | |
| `BRIDGE_REFUSED_CREDENTIALS_PER_MINUTE` | 30 | Refused passwords or tokens per minute per address (IPv6: per /64). | 429 |
| `BRIDGE_REFUSED_CREDENTIALS_PER_MINUTE_48` | 120 | The same for a whole IPv6 /48. An account that logged in from a /64 within the hour is exempt there. 0: off. | 429 |
| `BRIDGE_WRITE_LOCK_WAIT_SECONDS` | 30 | Longest wait for the write lock on `/sparql` and `/store`. 0: 503 at once. | 503 with `Retry-After: 1` |
| `BRIDGE_WRITE_LOCK_HOLD_MAX_SECONDS` | 10 | Longest time a write may compute and send under the lock. 1 to 86,400, below `BRIDGE_WRITE_LOCK_WAIT_SECONDS`. | 413, nothing written |
| `BRIDGE_PENDING_MEMORY_MAX_MIB` | 512 | Memory for bodies received and responses not yet sent. One client holds at most a quarter. | 503 with `Retry-After` |
| `BRIDGE_CLIENT_CONNECTIONS_MAX` | 8 | Open connections per client (IPv4 address or IPv6 /64), idle ones included. An IPv6 /48 gets four times this, at most 32 by default. 0: none. | 429, connection closed |
| `BRIDGE_CONNECTIONS_MAX` | 1000 | Open connections in total. Keep it below the process's file limit. | Connection closed |
| `BRIDGE_HEADERS_TIMEOUT_SECONDS` | 10 | Time to read headers, and idle time between requests on a kept connection. | Connection closed |
| `BRIDGE_BODY_TIMEOUT_SECONDS` | 60 | Time to read a request body. | 408 |
| `BRIDGE_SEND_RATE_GRACE_SECONDS` | 30 | Time before the sending rate of a response is judged. | Send cut |
| `BRIDGE_SEND_TIMEOUT_SECONDS` | 300 | Time to send a large response: the required rate is its size divided by this, at least 32 KiB/s. | Send cut |
| `BRIDGE_SHUTDOWN_GRACE_SECONDS` | 30 | Time given to running requests at shutdown. Exit code 1 if anything is cut. | 503 during shutdown |

A client is its verified account, or else its address: an IPv4 address or an IPv6 /64.
Known limit: a few clients that read slowly, just above the required rate, can fill `BRIDGE_PENDING_MEMORY_MAX_MIB`; responses and uploads over 1 MiB are then refused. Lower `BRIDGE_SEND_TIMEOUT_SECONDS` or raise the budget if you see it.

### Network and service

| Name | Default | Meaning | When to change |
|---|---|---|---|
| `PORT` | 8080 | Listening port. | |
| `BRIDGE_LISTEN_ADDRESS` | `127.0.0.1` | Listening IP address (numeric). | `0.0.0.0` behind a load balancer |
| `BRIDGE_TRUSTED_PROXIES` | 0 | Proxies in front of the bridge. `X-Forwarded-For` is trusted only from a listed load balancer. 0 or 1. | 1 behind a load balancer |
| `BRIDGE_TRUSTED_PROXY_ADDRESSES` | None | Outside Clever Cloud: the proxy addresses or ranges, separated by commas. Never the machine's own addresses or a private network of the application; no range wider than /16 (IPv4) or /48 (IPv6). On Clever Cloud the bridge uses `CC_REVERSE_PROXY_IPS` and ignores this. | Behind a proxy elsewhere |
| `BRIDGE_PUBLIC_URL` | None | Public address of the endpoint. Needed for relative IRIs and `POST /store` without a graph. | Always in production |
| `BRIDGE_ENGINE` | None | `greycat`: `/sparql` answers with the native engine. | |
| `BRIDGE_UNION_DEFAULT_GRAPH` | Off | `1`: the default graph is the union of all graphs. | |
| `BRIDGE_CORS_ORIGIN` | None | Origin allowed for browsers, `*` for all. | For browser clients |
| `BRIDGE_LOG_FORMAT` | `json` | `json` or `text`. | |
| `BRIDGE_METRICS_OPEN` | Off | `1`: `/metrics` without an account, for a collector on the private network. | |
| `BRIDGE_METRICS_LOCAL` | Off | `1`: `/metrics` without an account from the machine itself only, for the platform's agent. | On Clever Cloud ([operations.md](operations.md#monitoring)) |
| `BRIDGE_TRACE_GREYCAT_CALLS` | Off | `1`: log every call to GreyCat. | To read a slow query |

### Accounts

| Name | Default | Meaning |
|---|---|---|
| `SPARQL_USER`, `SPARQL_PASSWORD` | None (open access) | The account clients must present. Required with tokens, unless `BRIDGE_PUBLIC_READ=1`. |
| `SPARQL_WRITE_USER`, `SPARQL_WRITE_PASSWORD` | None | The account required to write. Without it, the read account can write. |
| `SPARQL_ACCOUNTS` | None | More accounts: `name:right:password`, one per line or separated by `;`. The right is `read` or `write`. |
| `GREYCAT_URL` | Required | GreyCat's address, `http` or `https`, with no user name, password, query or fragment. |
| `GREYCAT_USER`, `GREYCAT_PASSWORD` | `reader` | GreyCat read account. The bridge refuses an account with more than `public` and `read`. |
| `GREYCAT_WRITE_USER`, `GREYCAT_WRITE_PASSWORD` | None (read-only) | GreyCat write account, `writer`. The bridge refuses an account with more than `public`, `read` and `write`. |

Client passwords follow the GreyCat rule: at least 32 characters, 8 distinct. A name without its password, or the reverse, stops start-up.
Until it has checked its GreyCat accounts, the bridge answers 503 to every request, and retries every second.

### Tokens

| Name | Default | Meaning |
|---|---|---|
| `BRIDGE_BISCUIT_PUBLIC_KEY` | None | The token issuer's public key. Without it, no token is accepted. |
| `BRIDGE_INSTANCE_NAME` | None | Name of this database (1 to 64 of `a-z`, `0-9`, `-`, `.`), stated to every token. Required with tokens. |
| `BRIDGE_BISCUIT_REVOKED_IDS` | None | Revoked token identifiers (128 hexadecimal digits each), read at start-up. |
| `BRIDGE_REVOKED_LIST_REFRESH_SECONDS` | 30 | How often the bridge rereads GreyCat's revoked list. Unread for three intervals, every token gets 503. |
| `BRIDGE_TOKENS_GREYCAT_NATIVE` | Off | `1`: tokens are accepted on `/greycat/…`. Otherwise 403 there. |
| `BRIDGE_TOKEN_MAX_KIB` | 8 | Largest token. Beyond it: 401. |
| `BRIDGE_PUBLIC_READ` | Off | `1`: a token bridge with no password account starts and serves public reads. It must have no GreyCat write account. |

### Federated queries

Off by default. How they are protected: [security.md](security.md#federated-queries). Each `BRIDGE_FEDERATION_…` setting needs `BRIDGE_FEDERATION=1`.

| Name | Default | Meaning |
|---|---|---|
| `BRIDGE_FEDERATION` | Off | `1`: `SERVICE` may call the listed instances. |
| `BRIDGE_FEDERATION_INSTANCES` | None | Full endpoint addresses, separated by commas. `https` outside the private network. |
| `BRIDGE_FEDERATION_PRIVATE_SUFFIXES` | None | Name suffixes of the private network (such as `.network.example`) whose instances may use `http`. |
| `BRIDGE_FEDERATION_CALLS_PER_MINUTE` | 10 | Remote calls one client may cause per sliding minute. Keep it below the `BRIDGE_REFUSED_CREDENTIALS_PER_MINUTE` of every instance called. |
| `BRIDGE_FEDERATION_CALLS_PER_MINUTE_48` | 20 | The same for a whole IPv6 /48, for clients without an account. |
| `BRIDGE_FEDERATION_SOLUTIONS_MAX` | 10000 | Remote solutions written into a query for `/greycat/sparql`. Beyond it: 502. |
| `BRIDGE_FEDERATION_QUERY_TEXT_MAX_KIB` | 512 | Largest rewritten query for `/greycat/sparql`. Keep it equal to `TRIPLESTORE_QUERY_TEXT_MAX_KIB`. |

### Test settings

Never in production. Each stops start-up on Clever Cloud or in a Kubernetes pod (`CC_REVERSE_PROXY_IPS`, `INSTANCE_ID` or `KUBERNETES_SERVICE_HOST` set), and the log records it elsewhere.

| Name | Meaning |
|---|---|
| `BRIDGE_TEST_FEDERATION_HTTP` | `1`: a federated instance outside the private network may use `http`. |
| `BRIDGE_TEST_PRIVATE_LOAD_TARGETS` | `1`: `LOAD` may reach private addresses and the machine itself. |
| `BRIDGE_TEST_LOCAL_TRUSTED_PROXIES` | `1`: the tests may act as a load balancer from `127.0.0.1`. |
| `BRIDGE_TEST_LAUNCH_REFUSALS` | N (1 to 100): the first N compute processes are refused, as on an overloaded system. |

## Settings of the program

Read by GreyCat on every request, checked by the launcher at start-up. 0 means no limit where the row says so.

| Name | Default | Meaning | When to change |
|---|---|---|---|
| `TRIPLESTORE_QUERY_TIMEOUT_SECONDS` | 120 | Longest query on `/greycat/sparql`. 0: none. | For longer queries ([Timeouts](#timeouts-from-the-outside-in)) |
| `TRIPLESTORE_SOLUTIONS_MAX` | 5,000,000 | Solutions one step of a query may hold. 0: none. | |
| `TRIPLESTORE_PAGE_MAX` | 100,000 | Triples per direct read call. | |
| `TRIPLESTORE_WORD_SEARCH_SUBJECTS_MAX` | 100,000 | Subjects one word search returns. | |
| `TRIPLESTORE_WORDS_PER_LITERAL_MAX` | 65,536 | Distinct words in one literal written through the bridge or the line loader. Beyond it: 413. 0: none. | |
| `TRIPLESTORE_WORD_INDEX_TURN_MILLISECONDS` | 250 | Length of one background word-indexing round (one round a second). 0: one literal per round. | |
| `TRIPLESTORE_QUERY_MEMORY_MAX_MIB` | 256 | Memory one query may hold in GreyCat. 0: none. | |
| `TRIPLESTORE_READ_WEIGHT_PERCENT` | 0 | Share of what a query reads from storage that counts in its memory. 0: reads not counted. | To refuse queries that would fill a worker's cache ([details](#what-a-query-reads)) |
| `TRIPLESTORE_VALUE_MAX_KIB` | 1024 | Largest value a query computes. 0: none. | |
| `TRIPLESTORE_QUERY_TEXT_MAX_KIB` | 512 | Largest SPARQL text GreyCat accepts. | With federation ([security.md](security.md#federated-queries)) |
| `TRIPLESTORE_RESPONSE_MAX_MIB` | 64 | Largest response GreyCat writes. Equal to `BRIDGE_RESPONSE_MAX_MIB`. | |
| `TRIPLESTORE_IRI_MAX_BYTES` | 4,096 | Longest IRI or blank node label. 256 to 16,384. Equal to `BRIDGE_IRI_MAX_BYTES`. | |
| `TRIPLESTORE_GRAPHS_MAX` | 100,000 | Most graphs, default graph included. A write that would create one more is refused whole (413). 1 to 1,000,000. | |
| `TRIPLESTORE_GRAPH_CREATIONS_PER_MINUTE` | 5,000 | Graph creations per minute for the bridge accounts together (a bucket of this size). Beyond it: 429. 1 to 1,000,000. | |

On Clever Cloud, `extensions/sparql/deploy` sets the three ceilings GreyCat shares with the bridge once, for both, in its `twin_ceilings` variable.

### What a query reads

<details>
<summary>How to choose <code>TRIPLESTORE_READ_WEIGHT_PERCENT</code></summary>

GreyCat keeps what a query reads in the cache of its worker until the query ends. A query that reads too much fails with "worker ran out of cache space" (503 through the bridge). With a share above 0, the engine counts the blocks its reads load (a block 512 KiB, a list 12 KiB, a list element 64 bytes), and counts that share in the query's memory budget. A query refused this way gets `execution: limit exceeded`, naming "storage read" (500 through the bridge).

The rule: (`TRIPLESTORE_QUERY_MEMORY_MAX_MIB` × 100 / share + 128 MiB) × R must stay under the cache of one request worker, where R is the largest ratio of a read's real memory to its count. With GreyCat 8.4.666 on a 16-core, 32 GB Clever Cloud instance, R is 0.51 on French DBpedia and up to 0.91 on synthetic graphs. On French DBpedia with `GC_CACHE=27GB` (a request worker of about 2.25 GB) and the default budget, that gives 7 or more. At 8, the worker is protected up to a ratio of about 0.64 (above the 0.51 found there, below the 0.91 of the synthetic graphs), but some queries that answer with the guard off, such as the count of people born in Paris, are refused. Measure your own queries first with `diagnostic::reads` (as `automate`), then choose.

Not counted, even with the guard on: direct reads of the bridge (`sparql_api::match`, `scan`), the word search of an unknown subject, `sparql_api::triples_held`, what the writes of an update load, and terms longer than 512 bytes.

</details>

## GreyCat and its launcher

Read by `run.sh` at start-up.

| Name | Default | Meaning | When to change |
|---|---|---|---|
| `GC_STORE_DIR` | `store`, in the server folder | Storage folder. The database is `gcdata` in it; `instance.lock`, `initialised`, `maintenance.log`, the markers, `files` and `backups` sit beside it. Mount the volume on it or above it. | Always in production |
| `GC_PORT` | 8080 | GreyCat's port, on every interface. 1 to 65,535. | For a local test |
| `GC_CACHE` | `1GB` | Total cache. | From the machine's memory (27GB on 32 GB) |
| `GC_STORE_SIZE` | `200GB` | Largest storage size. GreyCat does not honour it during a long write. | |
| `GC_BACKUPS_MAX` | 3 | Backup archives kept in `GC_STORE_DIR/backups`. 1 to 1,000. | |
| `GC_START_TIMEOUT_SECONDS` | 300 | Time GreyCat has to answer at start. A first start on network storage can take a few minutes. 1 to 86,400. | |
| `GC_STOP_TIMEOUT_SECONDS` | 3 × `GC_LOCK_EXPIRY_SECONDS` | Time GreyCat has to stop after `TERM`, before `KILL`. At least `GC_LOCK_EXPIRY_SECONDS`. | |
| `GC_MAINTENANCE` | Empty | `defrag` or `restore`, for one start ([operations.md](operations.md#maintenance-at-start-up)). | |
| `GC_RESTORE_URL` | None | Link to the archive `restore` downloads. A secret. | With `restore` |
| `GC_WARM_UP` | Off | `1`: run the queries of `GC_WARM_UP_FILE` (`hooks/warmup.txt`) after each start, as `GC_WARM_UP_ACCOUNT` (`reader`). A failure stops nothing. | To speed up first reads |
| `GC_WARM_UP_QUERY_TIMEOUT_SECONDS` | 120 | Time per warm-up query. 1 to 86,400. | |
| `GC_ADMIN_PASSWORD`, `GC_AUTOMATE_PASSWORD`, `GC_READER_PASSWORD`, `GC_WRITER_PASSWORD`, `GC_EDITOR_PASSWORD` | None | Account passwords, at least 32 characters and 8 distinct. No account without a password. `GC_EDITOR_PASSWORD` sets up `editor`, an Explorer account of role `full_admin`. | For an Explorer account that writes |
| `GC_ADMIN_ROLE` | `viewer` | Role of `admin`. `full_admin` to revoke tokens and see every task in the Explorer. | To revoke a token |
| `GREYCAT_REQUEST_TTL` | `7200s` | GreyCat cancels a direct request after this. | In production ([Timeouts](#timeouts-from-the-outside-in)) |
| `GREYCAT_WORKERS` | GreyCat's | Number of workers. | For a load: 3 |
| `GREYCAT_WORKERS_SMALL` | GreyCat's | Workers for direct requests. | For a load: 1 |
| `GREYCAT_WORKERS_LARGE` | GreyCat's | Workers for background tasks. | For a load: 1 |
| `GREYCAT_CACHE_RATIO_SMALL` | GreyCat's | Cache share of a request worker. | |
| `GREYCAT_CACHE_RATIO_LARGE` | GreyCat's | Cache share of the task worker. | For a load: 40 |
| `GREYCAT_METRICS` | GreyCat's | Metrics shown in the Explorer, such as `host,task,http`. | |
| `GREYCAT_VALIDITY` | `1day` | Lifetime of a GreyCat session. | |
| `GREYCAT_LOG` | GreyCat's | Passed to GreyCat as is. | |
| `GREYCAT_VERSION`, `GREYCAT_EXPLORER_VERSION` | The versions in `project.gcl` | Read at build time: `8.4.666-stable` or `latest`. | |
| `GREYCAT_ARCH` | `x64-linux` | Read at build time: `arm64-apple` on a Mac. | |
| `GREYCAT_TEST_ALLOW_UNLISTED_CHECKSUM` | Off | Tests only: accept an archive with no known checksum. Stops the build on a platform. | |

A serving example for 16 cores and 32 GB: `GREYCAT_REQUEST_TTL=300s`, `GREYCAT_WORKERS=8`, `GREYCAT_WORKERS_SMALL=6`, `GREYCAT_WORKERS_LARGE=1`, `GREYCAT_CACHE_RATIO_SMALL=1`, `GREYCAT_CACHE_RATIO_LARGE=2`, `GC_CACHE=27GB`.

`run.sh` removes the passwords, `GC_WARM_UP_PASSWORD` and `GC_RESTORE_URL` from every process environment, and sends passwords in request bodies, never as arguments.

<details>
<summary>Storage folders the launcher refuses (<code>GC_STORE_DIR</code>)</summary>

Start-up stops, saying why, when the storage folder:

- is `/`, `.`, `..`, starts with `-`, or is a link to nothing or to a file;
- is the server folder, holds it, or lies in one of its entries (`webroot`, `gcdata`, `files`, `bin`, `lib`, `src`, `scripts`);
- lies inside the database a leftover `gcdata` link points to (remove the link);
- holds a `gcdata` that is a link, a file, or on another device (a volume mounted on `gcdata` alone);
- is a database itself, or a folder inside another storage folder.

</details>

### The storage lock

The lock keeps a second GreyCat off the storage ([operations.md](operations.md#the-storage-lock)).

| Name | Default | Meaning |
|---|---|---|
| `GC_LOCK_EXPIRY_SECONDS` | 90 | Seconds without a heartbeat after which a lease counts as dead, on the volume's clock. 6 to 86,400, at least 3 × `GC_LOCK_HEARTBEAT_SECONDS` and 2 × (heartbeat + 2 s). Keep the default in service. |
| `GC_LOCK_HEARTBEAT_SECONDS` | 1 | Seconds between heartbeats. 1 to 5. |
| `LOCK_INSTANCE` | `INSTANCE_ID` or host name, plus process ID and a random number | Name written in each lease entry. |
| `LOCK_MARK` | Drawn by `run.sh` | 32 lowercase hexadecimal digits identifying one launch. Needed when calling `lock.sh` by hand. |
| `LOCK_CLOCK` | Chosen by `run.sh` | Refused if set: `run.sh` picks `/proc/uptime` where it exists. |

Any other `LOCK_` name stops start-up (for example a misspelt `LOCK_MARKS` or `LOCK_INSTANCES`).

The storage folder must be on NFS mounted `hard` and `sync` (with `acdirmax` and `acdirmin` at 60 s at most), or on a local file system: `ext2`, `ext3`, `ext4`, `xfs`, `btrfs`, `zfs`, `f2fs`, `tmpfs`, `overlay`, `fuse.fuse-overlayfs`. The server folder must be on one of those local file systems. A Clever Cloud FS Bucket (`vers=3,sync,hard,nolock`) passes; CIFS, SSHFS, Ceph, GlusterFS, WSL's `/mnt/c` and folders shared by a Podman or Docker machine do not.

Tests only, refused on a platform: `GC_TEST_LOCK_RETRY_SECONDS` (1 to 5 s between lock attempts, instead of 5), `GC_TEST_MOUNTS_FILE` (read instead of `/proc/mounts`), `GC_TEST_CLOCK_FILE` (read instead of `/proc/uptime`).

## Loading tools

Read when each tool of `extensions/sparql/tools` starts. A switch is `1`, `0` or empty.
Task inputs (`SOURCE_PREFIX`, `TARGET_GRAPH` and the like) are in [tools/README.md](../tools/README.md); benchmark settings (`BENCHMARK_…`) in [measurements.md](measurements.md).

| Name | Tools | Default | Meaning |
|---|---|---|---|
| `TARGET_URL` | `load_triples.py`, `bulk_load.py`, `verify.py`, `word_table.py` | Required | GreyCat's address on the private network. |
| `CELLAR_BUCKET` | All that use the Cellar | Required | Bucket of the sources and results. |
| `CELLAR_ADDON_HOST`, `CELLAR_ADDON_KEY_ID`, `CELLAR_ADDON_KEY_SECRET` | All that use the Cellar | Required | Address and keys of that Cellar. |
| `RECOVERY_WAIT_SECONDS` | All | 1800 | How long a tool waits for GreyCat: for `GET /ready` before it logs in, and for GreyCat to come back during a load. |
| `RETRY_PATIENCE_SECONDS` | Loader, `verify.py` | 900 | How long a failed read of a task's state, or a probe, is retried. |
| `RECOVERIES_MAX` | Loader | 10 | Resumptions within one launch. |
| `HOLD_LEASE_SECONDS` | `bulk_load.py` | 300 | Lease on the graph hold (120 to 86,400). Another launch may take over after this much silence. |
| `HEARTBEAT_TIMEOUT_SECONDS` | `bulk_load.py` | 30 | Timeout of one heartbeat (1 to 300). Leave it in production. |
| `TAKE_OVER_HOLD` | `bulk_load.py` | Empty | `1`: the holding loader is dead, take its hold now. Remove it once the load runs. |
| `RELEASE_HOLD` | `bulk_load.py` | Empty | `1`: reopen the graph and do nothing else, to abandon a load. |
| `NO_WORD_INDEX` | `verify.py` | Empty | `1`: the graph has no word index on purpose. |
| `WORK_DIR` | `load_triples.py`, `bulk_load.py`, `bulk_sort.py` | `work` | Local working folder. |
| `SOURCE_ORDER` | `load_triples.py`, `bulk_sort.py` | Empty | Name fragments, comma separated: files taken in that order, then by size. |
| `LINE_MAX_MIB` | Source readers | 16 | Longest source line. A longer one is rejected and counted. |
| `DISTRICT_SIZE` | `load_triples.py`, `bulk_load.py` | GreyCat's | Resources per district of a new graph. |
| `BATCH_LINES` | `load_triples.py` | 20,000 | Lines per batch, one transaction each. |
| `INITIAL_LOAD` | `load_triples.py` | Off | `1`: bracket the load with `begin_load` and `end_load`, and follow the tidying. |
| `UPLOAD_BATCHES` | `load_triples.py` | Off | `1`: upload each batch as a file and import it in the background. |
| `STOP_ON_REFUSAL` | `load_triples.py` | Off | `1`: stop at the first refused batch. Otherwise the load ends with code 4. |
| `READING_EVERY_BATCHES` | `load_triples.py` | 20 | Batches between two storage size readings. |
| `COMPACT_AFTER_GROWTH_GB` | `load_triples.py` | 20 | Growth that triggers an online compaction. 0: never. |
| `LOAD_STORE_LIMIT_GB` | `load_triples.py` | 0 (none) | Storage size at which the loader stops (code 3). |
| `TASK_CLASS` | `load_triples.py`, `bulk_load.py` | Empty, `large` for `bulk_load.py` | Worker class of background tasks: `small`, `medium` or `large`. |
| `CHUNK_LINES` | `bulk_load.py` | 4,000,000 | Lines per slice of a sorted file. |
| `LOAD_WORDS` | `bulk_load.py` | Off | `1`: load the word index from `words.gz`. Without it the graph has no word index. |
| `RELOAD_WORDS` | `bulk_load.py` | Off | `1`: empty the word index and rebuild it from `words.gz`, even without `LOAD_WORDS`. Use it when the loader reports `word index splitting: index built with …`: the graph's word index was split differently from the sorted set's `words.gz`. Nothing is emptied when the index is already built this way. |
| `RELOAD_VALUE_KEYS` | `bulk_load.py` | Off | `1`: empty the value index and rebuild it from `keys.gz`. Use it when the loader reports `value index key: index built with …`: the graph's value index was keyed differently from the sorted set's `keys.gz`. Nothing is emptied when the index is already built this way. |
| `LOAD_OBJECTS` | `bulk_load.py` | Not set: on when the manifest counts the object sets | `1`: load the object sets from `objects.gz`, after the other passes; the loader stops if the sorted set has none (sort it again with `SORT_OBJECTS_ONLY=1`). `0`: leave them out. Without them, `SELECT DISTINCT ?o WHERE { ?s <p> ?o }` reads every triple of the predicate. GreyCat refuses the pass on a graph edited since its sorted set, and the loader stops while the sets of the graph are not complete: relaunching the loader on such a graph with a sorted set that counts the object sets then needs `LOAD_OBJECTS=0`. |
| `RELOAD_OBJECTS` | `bulk_load.py` | Off | `1`: empty the object sets and load them again from `objects.gz`, even without `LOAD_OBJECTS`: the sets left stale by removals one by one are made again. Refused while the graph is `edited` (`load_api::stats`): it is proved first ([operations.md](operations.md#object-sets-on-a-graph-already-loaded)). The sets are emptied at every launch it is left on, unless their reload is under way, and each emptying leaves the former sets in the store as dead space: set it for one launch. |
| `SORT_MEMORY` | `bulk_sort.py` | `2G` | Memory for `sort -S`. |
| `SAMPLE_EVERY` | `verify.py` | 5,000 | One triple in this many is checked in GreyCat. |
| `INCOMING_LINKS_MAX` | `verify.py` | 100,000 | A sampled link is also checked from its object, unless the object has more links than this. The objects of the object sets are looked up among the triples under the same ceiling: those with more links are not, and the report counts them (`objects_members_not_probed`). |
| `DEST_PREFIX` | `convert_turtle.py` | Required | Cellar folder for the converted `.nt.gz` files. |
| `BASE_IRI` | `convert_turtle.py` | Required | Absolute IRI for the relative IRIs of a Turtle file. |
| `CONVERT_PROCESSES` | `convert_turtle.py` | 4 | Files converted in parallel. |

### The endpoint probe

`tools/endpoint_probe.py` ([operations.md](operations.md#the-endpoint-probe)).

| Name | Default | Meaning |
|---|---|---|
| `PROBE_URL` | Required | The bridge's address, without a path. |
| `PROBE_USER`, `PROBE_PASSWORD` | None | A bridge account, for the canary queries. |
| `PROBE_CANARY_QUERY` | `ASK { ?s ?p ?o }` | A short `ASK` query. |
| `PROBE_EXPECTED` | `true` | Its expected answer. |
| `PROBE_TIMEOUT_SECONDS` | 10 | Longest check (0.1 to 600). |
| `PROBE_SLOW_SECONDS` | 3 | Slowness threshold (0 to 600). |
| `PROBE_WEBHOOK` | None | Address that receives a JSON `{"text": …}` message when the state is not `ok`. |

## Timeouts, from the outside in

Each barrier must give way before the one that contains it, or the client gets a vague error. An example for queries of up to 5 minutes, over the private network:

| Barrier | Default | Example | Who answers |
|---|---|---|---|
| Hosting provider's load balancer | About 180 s on Clever Cloud | The same | 504 from the provider |
| `TRIPLESTORE_QUERY_TIMEOUT_SECONDS` | 120 | 290 | 504 from the bridge, with the engine's message |
| `BRIDGE_REQUEST_TIMEOUT_SECONDS` | 300 | 300 | 504 from the bridge |
| `BRIDGE_GREYCAT_CALL_TIMEOUT_SECONDS` | 600 | 310 | 502 from the bridge |
| `GREYCAT_REQUEST_TTL` | `7200s` | `300s` | GreyCat cancels the request, writes included: 504 from the bridge |

Through the public address, the load balancer cuts first: long queries need the private network or a dedicated load balancer.
