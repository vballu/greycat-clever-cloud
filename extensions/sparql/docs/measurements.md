# Triple store: measurements

This page is for anyone who sizes an installation, checks a figure quoted elsewhere, or measures again: it gives the benchmark protocol and the current results.
A figure holds for the machine, the version and the data it was measured on.

## Conditions

| Item | Value |
|---|---|
| GreyCat | 16 cores, 32 GB, persistent storage. The benchmark and the loads are measured on GreyCat 8.4.665; the limits and the reads from storage on GreyCat 8.4.666, the pinned version |
| Bridge | 4 cores, 4 GB |
| Standalone Oxigraph (baseline) | 16 cores, 32 GB, RocksDB |
| Network | All reached over the private network |
| Data | EuroVoc (4.2 million triples) and French DBpedia (343.1 million). Datasets and queries are in `examples/sparql`. |
| Test GreyCat | Some figures come from a GreyCat started by the tests on a workstation; their table says so |

## Benchmark protocol

The tool is `tools/benchmark.py`, run as the `benchmark` task of the automation application (`automate.tasks = ["benchmark"]` in `examples/sparql`). Its settings are in [tools/README.md](../tools/README.md).

1. Put the automation application on the private network of each target. The tool refuses any address it does not consider private.
2. Write a query file (`BENCHMARK_QUERIES_FILE`). A small example is [examples/example_queries.json](examples/example_queries.json).
3. Cold reads: restart one target and run it alone, with `BENCHMARK_CLIENTS=` empty. Repeat for each target: both product architectures share GreyCat, so each needs its own restart.
4. Warm reads and throughput: all targets in one launch, `BENCHMARK_CLIENTS=4,8,16,32`.
5. Writes: `BENCHMARK_WRITES=1`, `BENCHMARK_SKIP_READS=1`, a write account per target, nobody else writing.
6. Long queries: `BENCHMARK_LONG_QUERY=1`, `BENCHMARK_SKIP_READS=1`, service timeouts raised to 290 s (engine) and 300 s (bridge).
7. Read `summary.md` under `results/<TARGET_NAME>/<RESULTS_SUBFOLDER>/`. Give each launch its own `RESULTS_SUBFOLDER`.

<details>
<summary>How the tool measures, and what to watch for</summary>

- The targets take turns at every run, so time-of-day effects hit all of them alike.
- Each query runs once per value ("first", data read from disk), then `BENCHMARK_RUNS` times ("measured", data in memory). A parameterised query changes value at every run.
- Answers come as CSV. The row count and a hash of the sorted rows show when targets disagree. "Same row count, written differently" usually means Oxigraph rewrote a number (`2.0` as `2`).
- An empty first answer stops the benchmark, unless the query has `"may_be_empty": true`. The usual cause is a default graph that is not the union of the graphs.
- A query over `BENCHMARK_TIMEOUT_SECONDS` counts as a failure. Median and 95th percentile are reported.
- `ASK` answers cannot be checked: Oxigraph's CSV answer has no header.
- Truncated answers (`type`, `sort`, `grouping`, `words`) can disagree without any target being wrong.
- The bridge's per-client limit (`BRIDGE_CLIENT_CONCURRENCY_LIMIT`, 4) sees all the tool's clients as one: raise it for throughput and write tests, and say so in the report.
- Write tests only touch graphs named `urn:benchmark:graph-…`, dropped at the end. A failed clean-up is reported as "WARNING".
- Standalone Oxigraph is read-only by default; its write test needs the `writable` variable of `examples/sparql/compare-oxigraph`.

</details>

## Reads

| Criterion | Standalone Oxigraph | Embedded Oxigraph | GreyCat-native |
|---|---|---|---|
| Access by subject, warm, median | 0.004 s | 0.04 s | 0.02 s |
| Joins, warm, median | 0.04 s | 4.2 s | 0.41 s |
| Filter, warm | 0.01 s | 4.5 s | 0.46 s |
| Sort, warm | 0.07 s | 4.0 s | 0.47 s |
| Aggregate, warm | 0.04 s | 0.55 s | 0.26 s |
| Word search | Not available | 0.45 s | 0.23 s |
| Queries per second, 4 / 8 / 16 / 32 clients | 47 / 101 / 176 / 235 | 0.5 / 0.8 / 1.2 / 1.3 | 7.4 / 10.3 / 14.8 / 15.4 |
| First read of a DBpedia subject after a restart | 14.5 s | 47.8 s | 29.2 s |
| First join after a restart | 11.4 s | 69.7 s | 44.5 s |

- Joins are ten times slower in the embedded architecture: each pattern is a round trip to GreyCat.
- The native architecture levels off around 15 queries per second: GreyCat computes on 8 threads.
- The first read after a restart costs tens of seconds everywhere. Rereading the whole storage beforehand does not help.
- All three return the same answers on every query family.

## Writes

| Criterion | Standalone Oxigraph | Embedded Oxigraph | GreyCat-native |
|---|---|---|---|
| Writes per second, 1 client | 245 | 76 | 101 |
| Writes per second, 8 clients | 1,158 | 69 | 83, a few refusals to replay |
| Lost or duplicated writes | None | None | None |
| Upload of 10,000 triples | 0.29 s | 0.41 s | 0.40 s |
| Several clients update the same value | Wrong: 15,272 updates accepted, counter at about 2,400 | Correct | Correct |
| Reads during writes | Served, 13 to 19% slower | Served | Served |

- Standalone Oxigraph writes fastest, but loses concurrent updates of one value: it holds no lock between a read and the write that follows.
- The embedded write lock caps writes at one writer's rate (110 to 127 per second on a test GreyCat) and removes conflicts. A long upload makes the others wait (2.1 s for 100,000 triples).
- Native writes to one busy graph see 0.6 to 1.9% of refusals, which the bridge replays.
- Writing the same value through both architectures at once loses updates. Never do it.

## Safeguards

| Case | Standalone Oxigraph | Embedded Oxigraph | GreyCat-native |
|---|---|---|---|
| A long query | No limit: a 205 s query ran to the end | Cut at 300 s | Cut at 290 s |
| Query nested 2,000 levels deep | The server crashes | Refused (400) | Refused (400) |
| Aggregate of pure computation | No limit | Not stopped at the deadline (known limit) | Stopped at the deadline |
| Unbounded response | No ceiling | Abandoned at the ceiling | Stopped at the solution ceiling |

The platform's shared load balancer cuts every request at about 180 s.

## Loading, storage, backup

| Item | Value |
|---|---|
| GreyCat storage, 347 million triples | 35 GB (standalone Oxigraph: 102 GB) |
| Bulk load of EuroVoc | 1 min 18 s |
| Bulk load of French DBpedia | 2 h 44 min: sort 48 min, load 1 h 56 min. The sort removes 18.2 million duplicates. |
| Verification after a full reload of DBpedia | 0 difference over 343,136,799 triples, none missing among 72,290 sampled |
| DBpedia word index | 117.4 million word and subject pairs; sort 18 min, load 6 min |
| Reload of the DBpedia word index | Graph closed to writes for 6 h 18 min, reads served |
| Full GreyCat backup | 20.6 GB in 1 h 02 min |
| Restore | 21 min, identical counters and answers |
| Two successive archives in restic | About 1% of chunks shared; compression halves them |

Loading needs the 16 cores and 32 GB. Smaller machines for serving have not been measured.

<details>
<summary>Bulk load of DBpedia, pass by pass</summary>

| Pass | Lines | Duration | Worst slice |
|---|---|---|---|
| IRIs | 74,704,985 | 3 min 13 s | 15 s |
| Dictionary | 74,704,985 | 4 min 39 s | 21 s |
| Values | 76,474,661 | 9 min 35 s | 129 s |
| Outgoing links | 266,662,138 | 39 min | 128 s |
| Incoming links | 266,662,138 | 47 min | 138 s |
| Predicate index | 124,236,175 | 4 min 21 s | 18 s |
| Value index | 68,146,489 | 2 min 45 s | 14 s |

</details>

## Word search

| Search on DBpedia, one at a time | Embedded Oxigraph | GreyCat-native |
|---|---|---|
| "château ducs bretagne", French, label only (4 subjects) | 0.67 to 0.79 s | 0.35 to 0.37 s |
| "machines île", French (41 subjects) | 0.80 s | 1.0 s (3.4 s the first time) |

## The word index

Test GreyCat, `GC_CACHE=1GB`.

| Measured | Value |
|---|---|
| Background indexing | About 75,000 words per second; other writes meanwhile take 0.01 s |
| Search for a word whose literal is still queued | 0.5 s for 50,000 short labels, 6 s for 115 literals of 65,536 words |
| Search for a word whose text was added then removed | About 1 s per 8 MB of live values on the subjects concerned |
| Space kept by a cycle of 65,536 new words on one subject | About 7.3 MB, 6.6 to 6.8 times what the write quota counts |

## Object sets

Counts by construction and from the tests (`object_sets_test.gcl`), then the sort and the pass measured on a deployment of the Linux example: French DBpedia of 2022-03-01, 343,136,799 triples, GreyCat 8.4.666.

| Item | Value |
|---|---|
| Writes to the sets of one predicate, over the life of a graph | 4,097 at most: the set with its first object, 4,095 more objects, then one change of state |
| Work a triple adds to a write | One lookup of the set of its predicate, and of its object in an `exact` set |
| Memory of the sort of the object sets | At most 4,097 objects held per predicate with resource objects only: the number of such predicates times 4,097 entries at its peak; not measured |
| `SELECT DISTINCT ?t WHERE { ?s a ?t }`, 200 subjects of 3 types, every read counted | 3 list elements read: the set, not the 200 type triples |
| The same over 2,000 subjects, ceiling of 20 solutions a step | Answers from the set; read from the triples, refused |
| Size of a set | One reference per object (4,096 at most), and a node holding its state |

| French DBpedia, on a deployment | Value |
|---|---|
| Sort of the object sets alone (`SORT_OBJECTS_ONLY=1`), on an L instance of the automation application | 171 s; `objects.gz` of 321,747 lines, 1.4 MB |
| Predicates | 1,859 with an exact set, 131 beyond 4,096 objects, 25,289 with a literal object |
| Pass of the object sets (`bulk_load`, `LOAD_OBJECTS=1`) | One slice of 321,747 lines in 110 s; the graph closed to one-by-one writes for about 111 s, queries served meanwhile |
| `rdf:type` | An exact set of 757 types |
| `verify` after the pass, on an L instance of the automation application | Exit code 0, no difference over 343,136,799 triples, about 1 h 46 min in all, 12 min of it reading the 361 million source triples again. Not checked: 9,347 incoming links (objects with too many links), 2,368 values, 2 values of the word index, and 41,875 sample triples of the object sets (beyond 100 predicates) |

## Storage taken by writes

GreyCat never rewrites a block in place, so some writes leave dead space. These figures set the node size rules and the disk safety net described in [operations.md](operations.md).

| Measured on a test GreyCat | Value |
|---|---|
| 15 nodes of 512 KiB, then 10 small writes of the same type | 83 MB of files for 8 MB of data; only `greycat defrag`, server stopped, gives it back |
| A 4 MB index leaf, then 10 additions | 43.6 MB of files for 4.1 MB of data |
| 200,000 graphs with short names | 86 MB; listing them takes 1 s, a pattern across all of them 16 s per page |
| A burst of 330 graph creations with 4,096-byte names | 114.8 MB at peak, 2.0 MB at rest. Stop GreyCat before the space returns and it stays until `GC_MAINTENANCE=defrag`. |

## Federated queries

Two instances on one machine; A holds 500 people, B 10,000 cities; the query to A joins with a block on B.

| Local part | Block solutions | `/sparql` | `/greycat/sparql` |
|---|---|---|---|
| One pattern | 10 | 0.01 s | 0.02 s |
| One pattern | 10,000 | 0.11 s | 1.60 s |
| Join of two patterns | 10 | 0.13 s | 0.03 s |
| Join of two patterns | 10,000 | 0.17 s | 1.57 s |

A selective remote block suits `/greycat/sparql`, whose cost follows the rows injected. A large block with a simple local part suits `/sparql`, whose cost follows the local joins.

## Limits and platform observations

| Observation | Value |
|---|---|
| Largest upload | A 47 MiB JSON-LD document is read in time on a loaded machine |
| Upload of one million triples (43.8 MB) | Refused (413) in 0.67 s; another account's write meanwhile: 0.04 s |
| Queries and documents with exponential nesting | Refused in 2.0 s |
| Two clients without pause on `/sparql`, macOS | Outgoing ports exhausted after 17,000 queries, then 502 for everyone; not tested on Linux |
| Shared load balancer (Clever Cloud) | Cuts a request with no response after about 180 s |
| Private network | GreyCat reached in 5 to 7 ms; 113 MB per second upload |
| GreyCat memory | Given 27 GB of cache, it used 11.3 GB, beyond the 8 GB it announces |
| Online compaction (`diagnostic::compact`) | Does not always give space back; offline defragmentation does |
| First start on network storage | Up to 210 s |
| Restart after a restore (Clever Cloud) | The platform redeploys about 3 minutes after the launcher exits; that start is refused and the deployment hangs about 17 minutes |
| Sessions after a restore | Each session opened before the restore is refused once (401); the bridge logs in again |
| Loading worker profile used for serving | A broad query fails with `worker ran out of cache space` |
| A call past `GREYCAT_REQUEST_TTL` | 503, rolled back, nothing written |

## What a query reads from storage

These figures set `TRIPLESTORE_READ_WEIGHT_PERCENT`, the share of a query's storage reads counted against its memory budget (see [settings.md](settings.md)). The engine counts 512 KiB per block, 12 KiB per list and 64 bytes per element. The tool is `tools/measure_reads.sh`. On synthetic graphs, the count is 1.1 to 3.7 times the memory really used, and a block costs the same whatever share of it a query reads.

### French DBpedia

GreyCat 8.4.666 on a Clever Cloud 3XL instance (16 cores, 32 GB), `GC_CACHE=27GB`, serving profile (request worker of 2.25 GB), each query after a restart.

| Query | Counted | Memory | Ratio | Time |
|---|---|---|---|---|
| `<…/Nantes> ?p ?o`, no `LIMIT` | 818.6 MB | 144.6 MB | 0.18 | 22.8 s |
| Types of the 2,491 people born in Lyon (`GROUP BY`) | 2,321.5 MB | 1,184.1 MB | 0.51 | 46.6 s |
| People born in Nantes with their label, `ORDER BY`, `LIMIT 50` | 1,348.0 MB | 690.8 MB | 0.51 | 70.6 s |
| People born in Nantes with their abstract | 1,532.9 MB | 727.7 MB | 0.47 | 26.4 s |
| Count of the 18,928 people born in Paris | 3,688.7 MB | 674.5 MB | 0.18 | 93.6 s |
| Films and labels, no `LIMIT` | | 2,200.5 MB, evictions | | Deadline (290 s) |

- On real data the memory is at most about half of what the engine counts.
- With the default budget of 256 MiB, a share of 8 keeps a 2.25 GB worker from filling. Ordinary queries still answer the same rows; the queries that would fill the worker, and the count of Paris, are refused (500) instead of hitting the deadline.
- The default share stays 0 (reads not counted): the right share depends on `GC_CACHE` and the data.
- A word search on an unknown subject can hold 1.2 GB with little counted: the guard does not cover it.

### On your deployment

Measure the share on each deployment, with the serving profile and `GREYCAT_METRICS=task`:

1. Restart GreyCat, so the cache is cold.
2. With the `automate` account, call `POST /diagnostic::reads` with the body `["<query>", true]` (`true` if the bridge sets `BRIDGE_UNION_DEFAULT_GRAPH=1`, `false` otherwise). It returns what the query's reads weigh (`cache_bytes`).
3. In `files/root/streams/task_metrics.csv`, read that call's `memory` (column 28), less the `memory` of a query that reads nothing.
4. Choose the share so that (`TRIPLESTORE_QUERY_MEMORY_MAX_MIB` × 100 / share + 128 MiB) × (largest memory / `cache_bytes`) stays under a request worker's cache, and today's queries still answer.

A query that fills the cache gives no count: run it through `sparql_api::query` with `TRIPLESTORE_READ_WEIGHT_PERCENT=100` and `TRIPLESTORE_QUERY_MEMORY_MAX_MIB=1024`, and read the counts in its refusal. Set measurement settings by a restart after the build, never before: the GCL tests of a build run with the application's environment. Measure again after each GreyCat upgrade: the count relies on how GreyCat stores nodes, in blocks of 128 nodes of one type in the order they are created, a whole block loaded to read one of them.
