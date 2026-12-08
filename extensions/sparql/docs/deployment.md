# Deploying the triple store

This page is for the person who installs the triple store: it shows how to run it on a workstation, what any hosting provider must offer, and what the extension adds on Clever Cloud.
Settings are in [settings.md](settings.md), day-to-day procedures in [operations.md](operations.md).

## 1. What you deploy

| Component | Folder | Needs |
|---|---|---|
| GreyCat with the triple store program | `extensions/sparql/server/` | A persistent disk (35 GB held 347 million triples on GreyCat 8.4.665, 16 cores and 32 GB; plus room for backups), memory for `GC_CACHE` (1 GB by default), port `GC_PORT` (8080). |
| The bridge, the only public entry | `extensions/sparql/bridge/` | Rust 1.95 or later. No disk. Up to about 2.5 GiB of memory with the default limits. Port `PORT` (8080). |
| The loading tools, optional | `extensions/sparql/tools/` | Python 3.15 and `uv`, working space for sorting. |

The bridge reaches GreyCat over a private network with the `reader` and `writer` accounts; the tools use `automate`. Clients only ever see the bridge.
GreyCat listens on every interface: keep its port off the internet. The bridge listens on `127.0.0.1` unless `BRIDGE_LISTEN_ADDRESS` says otherwise.

The settings to start with are in [settings.md](settings.md#the-settings-to-set-first). Every password has at least 32 characters (`openssl rand -hex 32`). Without `SPARQL_USER`, the bridge is open to anyone. An unknown or unreadable setting stops either process, naming it.

## 2. Locally, step by step

This walkthrough builds GreyCat 8.4.666 and the bridge, starts them, loads nine triples, queries them, and stops everything. It needs `bash`, `curl`, `openssl`, `unzip`, `sha256sum` or `shasum`, a C compiler and Rust. Run every block in one `bash` terminal from the repository root (on a Mac, type `bash` first). The full verification runs these blocks as written ([verification.md](../../../docs/verification.md)).

### Build

`link_launcher.sh` links the shared launcher into the server folder; `install_greycat.sh` downloads GreyCat, checks its checksums and compiles the program. On Linux x86_64:

<!-- walkthrough machine="Linux x86_64" timeout=600 -->
```bash
scripts/link_launcher.sh extensions/sparql/server
cd extensions/sparql/server
./scripts/install_greycat.sh
cd ../../..
```

On a Mac with Apple Silicon:

<!-- walkthrough machine="Darwin arm64" timeout=600 -->
```bash
scripts/link_launcher.sh extensions/sparql/server
cd extensions/sparql/server
GREYCAT_ARCH=arm64-apple ./scripts/install_greycat.sh
cd ../../..
```

An Intel Mac needs `GREYCAT_ARCH=x64-apple` and `GREYCAT_TEST_ALLOW_UNLISTED_CHECKSUM=1`. Linux on ARM is not supported.

<!-- walkthrough -->
```bash
extensions/sparql/server/bin/greycat --version
# 8.4.666-stable
```

<!-- walkthrough timeout=1800 -->
```bash
cd extensions/sparql/bridge
cargo build --release
cd ../../..
```

After changing the GreyCat program, run `bin/greycat build` in the server folder; `hooks/generate_tests.sh` then `bin/greycat test` runs its tests.

### Ports and passwords

<!-- walkthrough -->
```bash
free_port() {
  local port code
  for port in $(seq "$1" $(( $1 + 99 ))); do
    code=0
    curl -q --noproxy '*' -s -o /dev/null --max-time 2 "http://127.0.0.1:$port/" || code=$?
    if [ "$code" = 7 ]; then echo "$port"; return 0; fi
  done
  echo "no free port from $1 to $(( $1 + 99 ))" >&2
  return 1
}
greycat_port="$(free_port 18080)"
bridge_port="$(free_port $(( greycat_port + 1 )))"
echo "GreyCat on port $greycat_port, the bridge on port $bridge_port"
```

<!-- walkthrough -->
```bash
GC_READER_PASSWORD="$(openssl rand -hex 24)"
GC_WRITER_PASSWORD="$(openssl rand -hex 24)"
export GC_READER_PASSWORD GC_WRITER_PASSWORD
CLIENT_PASSWORD="$(openssl rand -hex 24)"
WRITER_PASSWORD="$(openssl rand -hex 24)"
mkdir -p "$HOME/triplestore-local"
```

### Start GreyCat, then the bridge

<!-- walkthrough -->
```bash
cd extensions/sparql/server
GC_PORT="$greycat_port" GC_STORE_DIR="$HOME/triplestore-local/store" GC_CACHE=1GB GC_STORE_SIZE=2GB \
  ./scripts/run.sh > "$HOME/triplestore-local/greycat.log" 2>&1 &
greycat_pid=$!
cd ../../..
```

<!-- walkthrough timeout=420 -->
```bash
wait_for() {
  local attempt
  for attempt in $(seq 120); do
    if curl -q --noproxy '*' -s -f -o /dev/null --max-time 2 "$1"; then return 0; fi
    if ! kill -0 "$2" 2> /dev/null; then echo "process $2 has stopped: read its log" >&2; return 1; fi
    sleep 1
  done
  echo "no answer from $1 after 120 attempts" >&2
  return 1
}
wait_for "http://127.0.0.1:$greycat_port/" "$greycat_pid"
```

<!-- walkthrough timeout=420 -->
```bash
cd extensions/sparql/bridge
PORT="$bridge_port" GREYCAT_URL="http://127.0.0.1:$greycat_port" \
  GREYCAT_USER=reader GREYCAT_PASSWORD="$GC_READER_PASSWORD" \
  GREYCAT_WRITE_USER=writer GREYCAT_WRITE_PASSWORD="$GC_WRITER_PASSWORD" \
  SPARQL_USER=client SPARQL_PASSWORD="$CLIENT_PASSWORD" \
  SPARQL_WRITE_USER=writer SPARQL_WRITE_PASSWORD="$WRITER_PASSWORD" \
  BRIDGE_PUBLIC_URL="http://127.0.0.1:$bridge_port/sparql" BRIDGE_UNION_DEFAULT_GRAPH=1 BRIDGE_LOG_FORMAT=text \
  target/release/oxigraph-bridge > "$HOME/triplestore-local/bridge.log" 2>&1 &
bridge_pid=$!
cd ../../..
wait_for "http://127.0.0.1:$bridge_port/health" "$bridge_pid"
```

<!-- walkthrough -->
```bash
curl -q --noproxy '*' -s "http://127.0.0.1:$bridge_port/health"
# SPARQL bridge running, GreyCat reachable
```

### Load and query

<!-- walkthrough -->
```bash
curl -q --noproxy '*' -s -o /dev/null -w '%{http_code}\n' -u "writer:$WRITER_PASSWORD" \
  -X PUT -H 'Content-Type: text/turtle' --data-binary @extensions/sparql/docs/examples/example.ttl \
  "http://127.0.0.1:$bridge_port/store?graph=http://example.org/graph/cities"
# 201
```

Through Oxigraph's engine, then through GreyCat's:

<!-- walkthrough -->
```bash
curl -q --noproxy '*' -s -u "client:$CLIENT_PASSWORD" -H 'Accept: text/csv' \
  --data-urlencode 'query=PREFIX ex: <http://example.org/> PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
SELECT ?name WHERE { ?city ex:river ex:loire ; rdfs:label ?name } ORDER BY ?name' \
  "http://127.0.0.1:$bridge_port/sparql"
# name
# Nantes
# Orléans
```

<!-- walkthrough -->
```bash
curl -q --noproxy '*' -s -u "client:$CLIENT_PASSWORD" -H 'Accept: text/csv' \
  --data-urlencode 'query=SELECT (COUNT(*) AS ?n) WHERE { ?s ?p ?o }' \
  "http://127.0.0.1:$bridge_port/greycat/sparql"
# n
# 9
```

Without an account: 401. The read account writing: 403.

<!-- walkthrough -->
```bash
curl -q --noproxy '*' -s -o /dev/null -w '%{http_code}\n' --data-urlencode 'query=ASK {}' \
  "http://127.0.0.1:$bridge_port/sparql"
curl -q --noproxy '*' -s -o /dev/null -w '%{http_code}\n' -u "client:$CLIENT_PASSWORD" \
  -H 'Content-Type: application/sparql-update' \
  --data-binary 'INSERT DATA { <http://example.org/a> <http://example.org/b> <http://example.org/c> }' \
  "http://127.0.0.1:$bridge_port/sparql"
# 401
# 403
```

### Stop

Bridge first, then GreyCat:

<!-- walkthrough timeout=360 -->
```bash
kill -TERM "$bridge_pid"    # the bridge lets running requests finish (30 s at most)
wait "$bridge_pid" && echo "bridge stopped"
kill -TERM "$greycat_pid"   # run.sh stops GreyCat, then releases the storage lock
wait "$greycat_pid" && echo "GreyCat stopped"
# bridge stopped
# GreyCat stopped
```

<!-- walkthrough -->
```bash
tail -n 1 "$HOME/triplestore-local/bridge.log"
# ...shutdown: all requests in progress have finished
```

The data stays in `$HOME/triplestore-local/store` for the next launch. To start from scratch:

<!-- walkthrough -->
```bash
rm -rf extensions/sparql/server/gcdata extensions/sparql/server/files "$HOME/triplestore-local"
```

## 3. On any hosting provider

The repository has no `Dockerfile`. A provider must offer:

- one GreyCat and one bridge, each a single instance, the old GreyCat stopped before the new one starts;
- a persistent disk mounted on `GC_STORE_DIR` (or above it) before GreyCat starts;
- a private network between the bridge, the tools and GreyCat, which never gets a public address;
- HTTPS in front of the bridge, with `BRIDGE_TRUSTED_PROXIES` set to the number of proxies;
- settings as environment variables, secrets in the provider's secret store;
- long requests (loads, benchmarks) on the private network, since shared load balancers cut them after a few minutes.

| Process | Build | Start | Health check | Stop |
|---|---|---|---|---|
| GreyCat | `scripts/build.sh` in the server folder, once the launcher is linked | `scripts/run.sh` | `GET /ready` ([operations.md](operations.md#readiness)) | `TERM` |
| Bridge | `cargo build --release` | `oxigraph-bridge` | `GET /health` | `TERM` |
| Tools | `uv sync --locked` | `uv run --locked python <task>.py` | | `TERM`, relayed to the task |

The launcher is described in [deploy/launcher/README.md](../../../deploy/launcher/README.md). Security rules for a deployment are in [security.md](security.md).

## 4. On Clever Cloud

[examples/sparql](../../../examples/sparql/README.md) installs everything in one `tofu apply`: start there. It runs GreyCat with `deploy/linux` on an FS Bucket inside a Network Group, and adds the bridge and, optionally, the automation application with the module in [extensions/sparql/deploy](../deploy/README.md).

That module also gives `deploy/linux` the triple store's program declaration, the same as `hooks/project.sh`: the accounts `automate`, `reader` and `writer`, and `editor` (role `full_admin`) when `editor = true`, `viewer` as the role of `admin`, the `TRIPLESTORE_` settings and their limits, the start check `load_api::missing_registrations`, the warm-up list `hooks/warmup.txt`, backups on, and `files/` kept on the local disk.

Behind the platform's load balancer, the bridge listens on `0.0.0.0` with `BRIDGE_TRUSTED_PROXIES=1` and reads the load balancers' addresses from `CC_REVERSE_PROXY_IPS`. Do not set `BRIDGE_TRUSTED_PROXY_ADDRESSES` there, and do not turn on Request Flow. After each deployment or bridge restart, check that the `client` field of the bridge log holds a client's address, not a load balancer's; otherwise restart the bridge.

To check a deployment:

1. `curl -s https://<bridge domain>/health` answers `SPARQL bridge running, GreyCat reachable`. A 503 means the bridge cannot reach GreyCat.
2. GreyCat has no public domain.
3. The smoke test passes, run from the root of the repository:

   ```bash
   SMOKE_TEST_READER_USER=reader SMOKE_TEST_READER_PASSWORD="$(tofu -chdir=examples/sparql output -raw reader_password)" \
     scripts/smoke_test.sh https://<bridge domain>
   # smoke test passed
   ```

   With writes on (`writer_username = "writer"`), give it the write account too, and it also writes, reads back and drops a test graph:

   ```bash
   SMOKE_TEST_READER_USER=reader SMOKE_TEST_READER_PASSWORD="$(tofu -chdir=examples/sparql output -raw reader_password)" \
   SMOKE_TEST_WRITER_USER=writer SMOKE_TEST_WRITER_PASSWORD="$(tofu -chdir=examples/sparql output -raw writer_password)" \
     scripts/smoke_test.sh https://<bridge domain>
   # smoke test passed
   ```

To open the Explorer, join the Network Group from your workstation as a WireGuard peer, open `http://<GreyCat private address>:8080/explorer/` as `admin` (or `editor`, when it is on), then remove the peer.
