# SPARQL bridge

This folder is for contributors to the bridge and for operators who build it: it holds the Rust program that receives every SPARQL request over HTTP and answers it with GreyCat.
On `/sparql`, Oxigraph's engine evaluates the query inside the bridge and reads triples from GreyCat. On `/greycat/sparql`, the bridge passes the query to the engine written in GCL inside GreyCat. In both, the bridge handles accounts, tokens, limits and federation. See [design.md](../docs/design.md).

## Build and run

```bash
cd extensions/sparql/bridge
cargo build --release
PORT=8081 GREYCAT_URL=http://127.0.0.1:8080 \
  GREYCAT_USER=reader GREYCAT_PASSWORD="$GC_READER_PASSWORD" \
  GREYCAT_WRITE_USER=writer GREYCAT_WRITE_PASSWORD="$GC_WRITER_PASSWORD" \
  SPARQL_USER=client SPARQL_PASSWORD="$CLIENT_PASSWORD" \
  BRIDGE_PUBLIC_URL=http://127.0.0.1:8081/sparql BRIDGE_UNION_DEFAULT_GRAPH=1 \
  target/release/oxigraph-bridge
```

The bridge is ready once `GET /health` answers 200. Run one instance, on a private network with GreyCat. The full local setup is in [deployment.md](../docs/deployment.md); how to use the endpoint is in the [SPARQL guide](../docs/sparql-guide.md). `oxigraph-bridge token` makes keys and issues Biscuit tokens (see [security.md](../docs/security.md)).

Routes: `/sparql` for queries and updates, `/store` for whole graphs, `/health`, `/metrics`, and the same under `/greycat/…` for the GreyCat-native architecture. `BRIDGE_ENGINE=greycat` makes `/sparql` use it too. An update is written to GreyCat in one call, so it applies in full or not at all.

<details>
<summary>Main settings</summary>

| Variable | Default | Role |
|---|---|---|
| `GREYCAT_URL` | | GreyCat's address |
| `GREYCAT_USER`, `GREYCAT_PASSWORD` | | GreyCat `reader` account |
| `GREYCAT_WRITE_USER`, `GREYCAT_WRITE_PASSWORD` | | GreyCat `writer` account; without it, read-only |
| `SPARQL_USER`, `SPARQL_PASSWORD` | | Client account; without a password, access is open |
| `SPARQL_WRITE_USER`, `SPARQL_WRITE_PASSWORD` | | Client write account |
| `SPARQL_ACCOUNTS` | | Several client accounts with their permissions |
| `PORT` | 8080 | Listening port |
| `BRIDGE_LISTEN_ADDRESS` | `127.0.0.1` | Listening address; `0.0.0.0` behind the platform's load balancer |
| `BRIDGE_PUBLIC_URL` | | Public address; relative IRIs resolve against it |
| `BRIDGE_UNION_DEFAULT_GRAPH` | Off | `1`: the default graph is the union of all graphs |
| `BRIDGE_ENGINE` | | `greycat`: `/sparql` uses the GreyCat-native architecture |
| `BRIDGE_FEDERATION`, `BRIDGE_FEDERATION_INSTANCES` | Off | `1` and the endpoints `SERVICE` may call |
| `BRIDGE_TOKENS_GREYCAT_NATIVE` | Off | `1`: tokens accepted on the native routes |
| `BRIDGE_INSTANCE_NAME` | | Name of this database, required with tokens |

The other settings are in [settings.md](../docs/settings.md). An unreadable value stops the bridge at start-up.

</details>

<details>
<summary>Source files</summary>

| File | Role |
|---|---|
| `src/main.rs` | Entry point, `token` command, health, metrics |
| `src/config.rs` | Settings, read at start-up |
| `src/listen.rs` | HTTP layer on `hyper` |
| `src/protocol.rs` | SPARQL protocol, whole graphs, service description |
| `src/update.rs`, `src/overlay.rs` | Updates, held in memory until sent |
| `src/dataset.rs`, `src/greycat.rs`, `src/source.rs` | Oxigraph's engine on top of GreyCat, page by page |
| `src/isolate.rs` | Runs each computation in a separate process |
| `src/parse.rs`, `src/shape.rs`, `src/mem.rs` | Parsing time, query shape and memory limits |
| `src/ops.rs` | Identity, throttles, metrics, request log |
| `src/federation.rs`, `src/tokens.rs`, `src/cli.rs` | Federation, Biscuit tokens, the `token` command |

</details>

## Tests

```bash
cargo nextest run
```

The tests use an in-memory source instead of GreyCat. They need cargo-nextest (`cargo install cargo-nextest --locked`). Each test has a 30 s timeout and the first failure stops the run. Tests against a real GreyCat are in `../tools/test_integration_*.py`.

## Known limits

- On `/sparql`, each simple lookup is an HTTP call to GreyCat, so a large join makes many calls.
- Oxigraph's engine does not know the real sizes in GreyCat when it orders joins.
- Oxigraph's deviations from the standard apply to `/sparql` (see [w3c-conformance/README.md](../w3c-conformance/README.md)).
- An update stays in the bridge's memory until it is sent.
