# Triple store: operations

This page is the operator's handbook: it gives the procedures to start, load, check, back up, restore, compact and monitor the triple store, and what to do when something goes wrong.
Settings are in [settings.md](settings.md), protections in [security.md](security.md). The commands for Clever Cloud live with [examples/sparql](../../../examples/sparql/README.md).

Tasks marked "on the instance" run `bin/greycat call` on the GreyCat machine, with the root token, through whatever shell access the platform gives (`clever ssh` on Clever Cloud).

## Start-up order

GreyCat first, then the bridge and the automation application.

1. Start GreyCat. Never start a second GreyCat on the same storage: stop the old one first.
2. Wait until `GET /ready` on GreyCat's port answers 200 (see [Readiness](#readiness)).
3. Start the bridge. It answers 503 until it has checked its GreyCat accounts, then serves.
4. Start the automation application. Each tool waits for `GET /ready` by itself (`RECOVERY_WAIT_SECONDS`).

To redeploy GreyCat: stop the automation application, then GreyCat, then deploy. A load under way survives a GreyCat restart: the loader waits and carries on.
Deploy GreyCat, the bridge and the tools from the same commit.

The bridge runs as one instance only ([How writes behave](#how-writes-behave)). Deploy it when nobody writes through `/sparql`, or with zero-downtime deployment turned off.

## Readiness

`GET /ready` on GreyCat's port answers 200 once the launcher has set up every account for this start, and 404 before that, during maintenance, after a failed start and while stopping. `GET /` answers as soon as the port is open, even if the start then fails: point the platform's health check at `/ready` (`CC_HEALTH_CHECK_PATH=/ready` on Clever Cloud), and remove it for a maintenance start.

Put nothing private in `webroot/` of the server folder: GreyCat serves it without an account.

## Maintenance at start-up

Set `GC_MAINTENANCE` for one start, then remove it. The log goes to `maintenance.log` in the storage folder.

| `GC_MAINTENANCE` | What it does |
|---|---|
| `defrag` | Compacts the storage with GreyCat stopped, then serves. See [Compaction](#compaction). |
| `restore` | Restores the archive at `GC_RESTORE_URL` beside the database, puts it in place, then exits without serving. See [Backup and restore](#backup-and-restore). |

If `busybox` is installed, a placeholder server answers on the port meanwhile, so the platform does not take the application for dead. The platform may therefore call the deployment a success while maintenance runs: always read `maintenance.log` and the application log afterwards.

The first start that sets up every account writes `initialised` beside the database. From then on, an empty or missing database stops start-up: GreyCat never serves an empty database in place of the real one. Restore the database, or, with GreyCat stopped, remove `initialised` to start afresh on purpose.

## Loading a dataset

Large datasets go through the automation application, not the bridge. The tools and their inputs: [tools/README.md](../tools/README.md).

1. Run the `bulk_sort` task, then `bulk_load`. Add `LOAD_WORDS=1` for a word index. The object sets are loaded by default (`LOAD_OBJECTS`, [settings.md](settings.md)).
2. Follow it with `bulk_api::bulk_progress` (rows written per pass), or the task log.
3. Run `verify` (`NO_WORD_INDEX=1` for a graph without a word index) and read its exit code below.

During a large load, use the load settings (the "For a load" column in [settings.md](settings.md)): stop GreyCat, set them, restart. Put the service settings back the same way afterwards.

To resume an interrupted load, run the same task again with the same settings. Do not reopen the graph. The loader waits for GreyCat (`RECOVERY_WAIT_SECONDS`), waits for a dead loader's lease to end (`HOLD_LEASE_SECONDS`), asks GreyCat how far it got, and carries on. Its log says "resumed at slice N" or "proof started again".
If it is still refused after three waits, and the other loader is dead, run again with `TAKE_OVER_HOLD=1`, then remove it.

To abandon a load, run `bulk_load` with `RELEASE_HOLD=1`, then `verify`: it lists the indexes left empty.

GreyCat holds the graph during a load and refuses every other write, a second loader, and any slice but the next one. `STOPPED: this launch no longer holds graph …` means another launch holds it: this loader has changed nothing since.

### Object sets on a graph already loaded

A graph loaded in bulk by version 1.2.0 or earlier, or loaded with `LOAD_OBJECTS=0`, answers `SELECT DISTINCT ?o WHERE { ?s <p> ?o }` by reading every triple of the predicate (see [data-model.md](data-model.md#object-sets)). Take a backup ([Backup and restore](#backup-and-restore)) before the upgrade that brings the sets, not after. To give such a graph its sets:

1. Read `edited` in `load_api::stats` for the graph. If it is `true`, the graph received or lost triples one by one since its sorted set, which then does not say what it holds: the pass is refused. The graph must first be proved against a sorted set of what it holds now (`bulk_api::bulk_adopt`, run by `bulk_load` on that sorted set). The proof compares terms number by number, so it passes only when the edits brought no new term and left no term without a triple (a resource whose last triple was removed); otherwise load the new sort into a new graph.
2. Run the `bulk_sort` task with `SORT_OBJECTS_ONLY=1` on the sorted set of the graph: it writes `objects.gz` and prints how many distinct objects the predicates have.
3. Run `bulk_load` with `LOAD_OBJECTS=1`: only this pass runs. The graph is closed to one-by-one writes for the pass, queries go on and read the triples until it ends.
4. Run `verify`: it compares the sets of the predicates of its sample with the triples.

A graph written one by one, never loaded in bulk, is bound to no sorted set and cannot take the pass: it gets sets once cleared (`CLEAR`) and written again, or copied into a new graph.

A set left `stale` by removals is made again by `RELOAD_OBJECTS=1`, which is refused while `edited` is `true`: a removal one by one sets it. The graph is then proved first as in step 1; when the removal left a term without a triple, the proof fails, and only a new graph loaded from the new sort gets its sets back.

Going back to version 1.2.0 (whose store is that of 1.1.0) means deploying it on the same store: it reads and writes the store, and drops the sets of every graph. Opened again by this version, every graph answers from its triples, and a graph loaded in bulk gets its sets back by the steps above; step 2 is needed only when its sorted set has no `objects.gz`.

## Exit codes of `verify`

| Code | Meaning | Action |
|---|---|---|
| 0 | Nothing missing in what was probed | None. The "not checked" line lists what was not probed. |
| 4 | Something is missing ("MISSING" line): a triple, a link, an index entry, a count | Read the report. Run the loader again if an index is incomplete. |
| 5 | Nothing missing, but a loader holds the graph | If no loader runs: run the loader again, or `RELEASE_HOLD=1`. |
| 6 | Some probes stayed in error ("INCONCLUSIVE" line) | Run `verify` again. |

A word search refused for its size counts as "not probed", not as missing.

## Backup and restore

GreyCat itself makes an archive only when asked: it schedules none. With `deploy/linux` (and `examples/sparql`), the `backup` setting schedules full archives and sends them, encrypted by restic, to object storage ([Backups](../../../deploy/linux/docs/backups.md)); restore those with [Restore](../../../deploy/linux/docs/restore.md). Elsewhere, frequency, place and retention are yours, with the steps below. An archive holds every account and the key that signs sessions: store it as a secret.
The examples take `GC_STORE_DIR=store`.

To back up, on the instance:

```bash
bin/greycat call runtime::Runtime::backup_full
```

GreyCat writes a full archive (`.gcbkp`) into `store/backups` and keeps the last `GC_BACKUPS_MAX`. Copy it to object storage. There is no incremental backup in GreyCat 8.4.666.

To restore:

1. Stop GreyCat.
2. Move the database aside, for example `store/gcdata` to `store/gcdata.before-restore`. Keep it until the restored one is checked. A restore only runs where the database is empty or missing.
3. If `store/gcdata.restoring` exists, an earlier restore did not finish: remove it.
4. Remove `CC_HEALTH_CHECK_PATH` if it is set.
5. Set `GC_MAINTENANCE=restore` and `GC_RESTORE_URL` (a link to the archive), and start once.
6. In `store/maintenance.log`, find the last `restore: downloading` line, then read the last `restore` line after it (ignore `restore refused` lines, which a platform restart may add). Do not rely on the exit code.
7. Once it says `restore: finished`, remove both variables (and set the health check path again), then start: GreyCat serves the restored database.
8. Revoke again every token revoked since the backup date: the restore brought the old revocation list back ([security.md](security.md#revoking-a-token)).
9. Check the data, then remove the database you moved aside.

| Last `restore` line | Meaning | Action |
|---|---|---|
| `restore: finished` | The restored database is in place. | Step 7. |
| `restore: the restored database is in` | In place, but a later step failed. | Do what the line says, then start again. |
| `restore failed:` | Nothing in place, unless the line ends `after the rename`: then it is in place but another instance may hold the storage. | Do what the line says: it names the folder to remove or move back. |
| `restore: download failed`, or `download stopped before it finished` | Nothing in place. | Check the link (a signed link expires), then start again. |
| `restore: downloading`, no end line | Killed during the download. Nothing in place. | Remove `store/gcdata.restoring`, start again. |
| `restore: … bytes, started`, no end line | Stopped after the download. | If `store/gcdata.restoring` is empty or gone and `store/gcdata` holds a database, it is in place: go to step 7. Otherwise remove `store/gcdata.restoring` and start again. |

<details>
<summary>How a restore works, and its limits</summary>

- The archive is restored into `store/gcdata.restoring`, checked with `greycat stats`, and renamed to `store/gcdata` only if the lock is still held and the database still empty. While `store/gcdata.restoring` exists, no start goes ahead.
- A restore replaces the session key, so every open session is refused once; the bridge logs in again by itself.
- On Clever Cloud, the platform may restart the application with the old settings a few minutes after the restore exits, and keep the deployment busy for about 17 minutes. Cancel it, check both variables are gone, then start.
- Known limit: the download and the restore have no time limit. A run that seems stuck shows `restore: … bytes, started` with no end line: stop the application, then remove `store/gcdata.restoring`.

</details>

## Compaction

GreyCat never rewrites a block in place: old copies stay as dead space. Compaction gives it back.

1. Take a backup.
2. Set `GC_MAINTENANCE=defrag` and start once: the launcher compacts, then GreyCat serves.
3. Remove the variable.

Online, on the instance: `bin/greycat call diagnostic::compact`. It does not always give space back; the offline compaction does. Neither gives back the space of a deleted graph.

The offline compaction writes into the live storage. It writes the marker `store/gcdata.compacting` first, and removes it only on success.

| Log line | What to do |
|---|---|
| `…/gcdata.compacting was left by a compaction that did not finish` | Compact again (`GC_MAINTENANCE=defrag`). |
| `gcdata.compacting is not the file a compaction writes` | Something else sits in its place: look at it, remove it, start again. |

To restore a backup instead, move the database aside and remove `store/gcdata.compacting` first.
A killed `greycat defrag` may leave the storage half compacted: the marker stays, and no start serves until a new compaction has finished.

## The storage lock

Two GreyCat instances on one storage corrupt it. The launcher holds a lease: the folder `instance.lock` in the storage folder, where each heartbeat (every second) creates the next numbered entry. A second instance waits until the last entry is older than `GC_LOCK_EXPIRY_SECONDS` (90 s), on the volume's clock. An instance that sees another entry kills its GreyCat within a second.

The lock is a safety net, not the rule: run one GreyCat, and stop the old instance before starting the new one.

Its limits: a machine frozen longer than the expiry, or a jump forward of the volume's clock, can let two instances write for about a second.

Before removing anything from the lock, check that no `run.sh` or `lock.sh keep` runs on any machine that mounts the storage.

### When the volume clock goes back

Start-up stops with:

```text
entry N of <lock folder> is dated D, after the volume's time T (its clock went back?): its lease counts as recent until U, start refused
```

The file server's clock went back. Wait until U, or, to open the storage sooner:

1. Check that no instance holds the storage.
2. Remove the folder `store/instance.lock`.
3. Start again.

### When a stop leaves the lease behind

After an instance was killed without releasing its lease, the next start logs `storage already opened by instance <name>, seen N s ago: start refused` every 5 s, then takes the lease over about 90 s after the last heartbeat. Nothing to do. If it happens at every stop on Clever Cloud, GreyCat takes longer to stop than the platform waits (about 20 s): find out why.

### When the lock is not a folder

Start-up stops when `store/instance.lock` is a file or a link: the lease is a plain folder. `lock.sh` exits with code 6 and logs `… is a file or a link, not a plain folder: remove it, then start again; start refused`; `run.sh` then logs `the lock folder is a file or a link, not a plain folder (code 6, lock.sh's message is above): start-up stopped, nothing is started` and exits with code 1. Check that no instance holds the storage, remove `store/instance.lock`, then start again.

### Calling the lock script by hand

Every call to `lock.sh` needs a fresh mark of its own:

```bash
LOCK_MARK="$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')"
```

Never reuse the mark of a launch or another call: two holders with one mark take each other's lease for their own.

## Accounts and sessions

| Task | Procedure |
|---|---|
| Add a client account | Add it to `SPARQL_ACCOUNTS`, restart the bridge. |
| Change a GreyCat password | Change the variable (32 characters at least), restart GreyCat, then the bridge if it is `reader` or `writer`. Open sessions stay valid. |
| After a stolen GreyCat session | 1. On the instance: `bin/greycat call runtime::Identity::remove <account>` (for `automate`, once no load runs). 2. Change its password variable. 3. Restart GreyCat, which recreates the account. 4. Restart the bridge if the account is `reader` or `writer`. |
| Remove an account turned off (`writer_username` back to null, `editor = false`) | GreyCat no longer sets it up at start, but keeps it with its password and sessions. On the instance: `bin/greycat call runtime::Identity::remove <account>`. For `editor`, first list the accounts with `bin/greycat call runtime::Identity::all`, and remove the same way every account it created. |
| Revoke a token | See [security.md](security.md#revoking-a-token). |

A stolen session lasts until it expires: one day by default, and up to ten years for `admin` with the `viewer` role and for `editor`, which can extend their own. Only removing the account closes it.

### Calling GreyCat from the private network

```bash
APP=http://<GreyCat private address>:8080
read -rs PASSWORD
TOKEN="$(curl -s -X POST "$APP/runtime::Identity::login" --data-binary @- <<< "[\"admin\",\"$PASSWORD\"]" | jq -r .)"
call() { curl -s -X POST "$APP/$1" -H "Authorization: $TOKEN" -d "$2" -w '\n%{time_total} s\n'; }

call load_api::stats '["example"]'
```

Each exposed function answers `POST /<module>::<function>`, with its arguments as a JSON array. The Explorer is at `/explorer/`, with the `admin` account.

## Monitoring

The product exposes signals but sends no alert itself (except the probe's webhook): thresholds and alert channels are yours. The probe catches an outage; `/metrics` catches a degradation.

| Endpoint | Answer | Account |
|---|---|---|
| `GET /` on the bridge | 200: the bridge runs | None |
| `GET /health` on the bridge | 200: GreyCat answers the bridge; 503 otherwise | None |
| `GET /metrics` on the bridge | Prometheus counters, readable even when every worker is busy | Any bridge account; none with `BRIDGE_METRICS_OPEN=1`, or from the machine itself with `BRIDGE_METRICS_LOCAL=1` |

Watch first the rate of 5xx in `bridge_requests_total`, the growth of `bridge_greycat_store_bytes` against free disk, `bridge_writes_refused_total`, and any `lock lost` or `start refused` line in the GreyCat log.

<details>
<summary>Every counter on <code>/metrics</code></summary>

Counters restart from zero with the bridge (`bridge_uptime_seconds` shows it): watch their rate. None carries an account name, token name or address.

| Name | What a rise means |
|---|---|
| `bridge_requests_total{architecture, status}`, `bridge_request_duration_seconds` | Errors by status; a slower service. `architecture` says who answered: `oxigraph` (embedded Oxigraph), `greycat` (GreyCat-native) or `bridge` (the bridge alone, such as its own endpoints). |
| `bridge_requests_processing`, `bridge_requests_open`, `bridge_rate_limited_total` | Requests waiting; clients throttled |
| `bridge_greycat_calls_total`, `bridge_triples_read_total`, `bridge_response_bytes_total`, `bridge_abandoned_reads` | Heavier queries; reads GreyCat computes for nobody |
| `bridge_connections_refused_total`, `bridge_sends_cut_total`, `bridge_pending_memory_bytes` | Too many connections; slow readers; memory for responses running out |
| `bridge_writes_replayed_total`, `bridge_writes_waiting`, `bridge_writes_refused_total` | Conflicting writes; long writes holding the write lock |
| `bridge_write_bytes_total{kind}`, `bridge_write_quota_refusals_total{kind}` | Writes against the quota, by `token`, `password` or `anonymous` |
| `bridge_greycat_store_bytes`, `bridge_greycat_store_poll_failures_total` | Real storage size on disk (watch this, not `GC_STORE_SIZE`); failed readings |
| `bridge_federation_calls_total`, `bridge_federation_failures_total`, `bridge_log_lines_lost_total` | Federated calls and failures; lost log lines |

GreyCat's own metrics (`GREYCAT_METRICS`) are read in the Explorer.

</details>

On Clever Cloud, set on the bridge `CC_METRICS_PROMETHEUS_PORT=8080`, `CC_METRICS_PROMETHEUS_PATH=/metrics` and `BRIDGE_METRICS_LOCAL=1`: the platform collects the counters every minute (prefix `prometheus.`), readable in Grafana, where you create the alert rules.

### The endpoint probe

`tools/endpoint_probe.py` checks the bridge (`GET /`), GreyCat (`GET /health`) and a canary query on each route, and prints one JSON line. Exit code 0: all well; 1: something slow, or a bad setting; 2: something down. Schedule it yourself, outside the bridge and GreyCat. Its settings are in [settings.md](settings.md).

### Log lines

The bridge logs one JSON line per request, with its `id` (the client's `X-Request-Id`), `account`, `client`, `architecture` (`oxigraph`, `greycat` or `bridge`, as in `bridge_requests_total`), `status` and duration. For a write, `detail` names the operations, never the data.

| Line | Meaning |
|---|---|
| `lock lost: the storage has passed to instance …` | Another instance took the storage, and this GreyCat was killed. Read the other instance's log. |
| `… start refused` | The lock could not be taken; the next line says why. |
| `no heartbeat for … s: this instance must stop` | The volume does not answer. Check it, then restart. |

## How writes behave

On `/sparql`, the bridge's write lock lets one write through at a time: 110 to 127 writes a second in all. The lock lives in the bridge, so the bridge runs as one instance (it refuses to start when Clever Cloud's `INSTANCE_NUMBER` is not 0). On `/greycat/sparql`, GreyCat refuses a conflicting write and the bridge retries it. Do not update the same data through both routes at once.

The word index is fed by a background round every second, and searches also read what is still queued. The words of removed texts stay in it: to shrink it, clear and reload the graph.

A deleted graph keeps its disk space, even after compaction ([data-model.md](data-model.md)). At most `TRIPLESTORE_GRAPHS_MAX` graphs (100,000) exist; when the limit is reached, find the graphs at fault with `sparql_api::graphs` and delete them with `load_api::drop_graph`. A graph whose name is longer than the IRI limit (stored while `TRIPLESTORE_IRI_MAX_BYTES` was higher) can only be removed that way, followed by a `defrag` start.

### The safety net against disk exhaustion

Each client may write `BRIDGE_WRITE_MIB_PER_MINUTE` (64 MiB) per sliding minute, counted on what GreyCat really writes or removes for it. At the default, one write account can grow the disk by at most about 1.2 GiB a minute: 2 h 48 min to fill 200 GiB. Set the quota from what clients really write, and the disk from the number of write accounts. Not covered: several accounts (each adds its quota), the `automate` and `editor` accounts (their loads through `load` are not counted), temporary peaks given back at rest, a GreyCat stopped before that space came back (only `defrag` reclaims it).

When the storage grows fast:

1. Read `bridge_write_bytes_total` by kind.
2. Find the account in the bridge log (`account` field of the writes).
3. Lower its quota or remove it.
4. If no client explains it, run `runtime::Runtime::store_stats` once, outside busy hours, then compact offline.

Before a planned stop, wait until `bridge_greycat_store_bytes` stops moving.

## Fallbacks

In these situations the triple store carries on instead of failing. Each one is deliberate.

| Situation | What happens | Log line |
|---|---|---|
| A `SERVICE SILENT` block whose instance fails (unreachable, refused, unreadable response) | The block gives no solution and the query continues. Three failures stop the request, even in a `SILENT` block: a 401, 403 or 429 from the instance, a response with no room in the bridge's memory, and, on `/greycat/sparql`, a response that cannot be written as `VALUES`. | `remote call to … failed: …` or `unreadable response from …` |
| `LOAD SILENT` of a document that does not load | Nothing is written for it and the update continues, as the standard requires. The client is not told. | `LOAD SILENT …: document not loaded, nothing written for it, the update continues as the standard requires: …` |
| `CLEAR SILENT` or `DROP SILENT` of a graph that does not exist | Nothing is done and the update continues. Without `SILENT`, the update is refused (`graph <…> does not exist`). | None |
| GreyCat refuses a call with 401 (expired session) | New login of the account, then the call, read or write, is sent again once on a new connection. A second refusal fails the request. | `GreyCat refuses the session of the account … (401): new login, … replayed once` |
| GreyCat answers a read with a 400 that has no body | The read is sent again once on a new connection. A write is never sent again. | `GreyCat answered a read 400 with no body (the leftover of an earlier refused call), replayed once on a new connection: …` |
| A read is cut before any response | The read is sent again once on a new connection. A cut write is never sent again: the client decides. | `call to GreyCat cut before any response, replayed once on a new connection: …` |
| The system refuses a new connection (no free descriptor, for example) | The bridge keeps running and listens again 50 ms later, with no limit on the number of attempts. | `connection not accepted, retrying in 50 ms: …` |
| The client leaves before the response | If it leaves during the wait, nothing is computed: 499. If it leaves while a read is computed, the computation is stopped: 499. A request that may write runs to its end, since GreyCat may apply it, and is logged with its real status, not 499. | The request's JSON line, `"status":499` |
| A reread of the revoked token list fails | The list already read is kept, so a revoked token stays revoked. Unread for three refresh intervals, or never read, every token is refused (503). | `revoked token list: read failed; …` |
| `load_triples.py` meets a line longer than `LINE_MAX_MIB` or not in UTF-8 | The line is rejected before sending and the load continues. Lines refused by GreyCat's parser are written to `rejects_<graph>.txt`. | `…: lines rejected before sending: …` at the end of each file |

## Troubleshooting

| Symptom | Likely cause | What to do |
|---|---|---|
| `/health` answers 503 | The bridge cannot reach GreyCat, or has not checked its accounts yet | Check the private network, `GREYCAT_URL`, and that `/ready` on GreyCat answers 200. |
| Bridge log: "GreyCat refuses the connection of the bridge's account" (502) | Account not set up yet, or password changed | Wait for `/ready`; check `GREYCAT_PASSWORD` or `GREYCAT_WRITE_PASSWORD`. |
| Bridge stops with code 2 at start | Its GreyCat account has more rights than its role, or a second instance | Give it `reader` or `writer`; run one instance. |
| GreyCat start stops naming a setting | Unknown, misspelt or out-of-range setting, `.env` file, short password | Fix what the message names. |
| GreyCat start stops on an empty database | `initialised` exists but the database is missing | Restore, or remove `initialised` on purpose. |
| `storage already opened by instance …` repeats | Another instance holds the storage, or a lease left behind | Check no other instance runs; the start takes over after the expiry. |
| Start refused with code 8 of the lock | The volume clock went back | [When the volume clock goes back](#when-the-volume-clock-goes-back). |
| Clients all appear with a load balancer's address | `CC_REVERSE_PROXY_IPS` out of date | Restart the bridge. |
| 503 "worker ran out of cache space" | A query read more than a worker's cache | Narrow the query, raise `GC_CACHE`, or set `TRIPLESTORE_READ_WEIGHT_PERCENT`. |
| 503 on writes, `bridge_writes_refused_total` rising | Long writes hold the write lock | Find the account in the log; withdraw its write right. |
| 429 on graph creation for every client | One account used up the shared creation rate | Find it in the log (`account`, status 429). |
| Word search finds nothing | Graph loaded without `LOAD_WORDS=1` | Reload with `LOAD_WORDS=1`. |
| `SELECT DISTINCT ?t WHERE { ?s a ?t }` refused for its size on `/greycat/sparql` | The graph keeps no object set for the predicate, or the set is `overflow`, `mixed` or `stale` (`load_api::objects_of`) | [Object sets on a graph already loaded](#object-sets-on-a-graph-already-loaded); a set beyond 4,096 objects is never kept. On `/sparql`, the embedded Oxigraph reads the sets of no graph: send the query to `/greycat/sparql`. |
| First queries after a restart take seconds | Cold cache | `GC_WARM_UP=1`, with a query list from real usage. |
| `restore refused: the database … is not empty` | A restart with the restore settings | Remove `GC_MAINTENANCE` and `GC_RESTORE_URL`. |

## Known limits

- One GreyCat instance and one bridge: a failure or redeployment interrupts the service.
- Online compaction does not always give space back.
- A query the bridge gives up on carries on in GreyCat until its own limit: keep `TRIPLESTORE_QUERY_TIMEOUT_SECONDS` below `BRIDGE_GREYCAT_CALL_TIMEOUT_SECONDS`.
- Each `/sparql` query opens its own connection to GreyCat; at very high rates, outgoing ports run out. Set `BRIDGE_CLIENT_REQUESTS_PER_MINUTE`.
- Responses are held whole in memory before sending.
