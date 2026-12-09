# Loading tools and benchmark

This folder is for operators who load large datasets into the triple store and for anyone who benchmarks it: the Python tools here convert, sort, load and check data, and measure SPARQL endpoints.
To send a few documents through the bridge instead, see the [SPARQL guide](../docs/sparql-guide.md).

## Running a tool

The tools run on the automation application, a machine on the private network next to GreyCat. They call GreyCat's API with the `automate` account, and read sources from and write reports to an S3 object storage (Cellar on Clever Cloud).

```bash
cd extensions/sparql/tools
uv run --locked python bulk_sort.py
```

| Setting | Role |
|---|---|
| `TARGET_NAME` | Name of the installation, used in report paths |
| `TARGET_URL` | GreyCat's address on the private network |
| `GC_AUTOMATE_PASSWORD` | Password of GreyCat's `automate` account |
| `CELLAR_BUCKET`, `CELLAR_ADDON_HOST`, `CELLAR_ADDON_KEY_ID`, `CELLAR_ADDON_KEY_SECRET` | Object storage bucket, address and keys |
| `SOURCE_KEY` or `SOURCE_PREFIX` | One N-Triples file, or every `.nt` and `.nt.gz` file under a folder |
| `TARGET_GRAPH` | IRI of the graph that receives the data |

A missing or unreadable setting stops the tool and names it. The other settings are in [settings.md](../docs/settings.md).

## Loading a dataset

| Step | Tool | Result |
|---|---|---|
| Prepare | `convert_turtle.py` (Turtle in the object storage) or `../sources/convert_rdfxml.py` (a local file) | N-Triples files, under `DEST_PREFIX` for the first |
| Sort | `bulk_sort.py` | A sorted set under `SORTED_SET_PREFIX`: numbered terms, deduplicated triples, index files, a manifest |
| Load | `bulk_load.py` | A new graph, written in slices of `CHUNK_LINES` lines, one transaction each, and held until the end |
| Check | `verify.py` | `verification_<TARGET_GRAPH>.json` under `results/<TARGET_NAME>/` |

Sort, load and check are the bulk load. The passes are described in [data-model.md](../docs/data-model.md). A stopped load resumes where it stopped when launched again: GreyCat refuses any slice that is not the next one, and only one loader can hold a graph.

To add triples to an existing graph, use `load_triples.py`: it sends batches of `BATCH_LINES` lines. A document of a few megabytes goes more simply through the bridge (`/store`, up to 48 MiB by default).

<details>
<summary>Word index, object sets and partial rebuilds</summary>

| Option | Effect |
|---|---|
| `SORT_WORDS_ONLY=1`, then `LOAD_WORDS=1` | Builds then loads the word index of a loaded graph |
| `NO_WORD_INDEX=1` | Tells `verify.py` the graph has no word index on purpose |
| `SORT_OBJECTS_ONLY=1`, then `LOAD_OBJECTS=1` | Builds then loads the object sets of a loaded graph (a full sort builds `objects.gz`, and the loader loads it by default) |
| `RELOAD_OBJECTS=1` | Empties the object sets and loads them again, for sets left stale by removals; refused while the graph is `edited`, which a removal one by one sets: the graph is proved first ([operations.md](../docs/operations.md#object-sets-on-a-graph-already-loaded)) |
| `SORT_INDEXES_ONLY=1` | Rebuilds only the two index files |
| `SORT_DICTIONARY_ONLY=1` | Rebuilds only the dictionary file |

</details>

<details>
<summary>Exit codes of verify.py</summary>

| Code | Meaning |
|---|---|
| 0 | Nothing missing, every probe concluded |
| 4 | Something missing: a triple, a link, an index entry, an incomplete index, a count |
| 5 | Nothing missing, but a loader still holds the graph |
| 6 | Some probes failed: run it again |

What to do in each case is in [operations.md](../docs/operations.md).

</details>

## Benchmark

`benchmark.py` sends the same queries to several SPARQL endpoints, times them and checks that the answers agree. It only measures over the private network. The protocol and the results are in [measurements.md](../docs/measurements.md). Results go to `results/<TARGET_NAME>/<RESULTS_SUBFOLDER>/`, with a `summary.md`.

<details>
<summary>Benchmark settings</summary>

| Setting | Default | Role |
|---|---|---|
| `BENCHMARK_TARGETS` | | `name=address` pairs separated by semicolons |
| `BENCHMARK_<NAME>_USER`, `_PASSWORD` | | Read account of a target |
| `BENCHMARK_QUERIES_FILE` | | Query file; example: [example_queries.json](../docs/examples/example_queries.json) |
| `BENCHMARK_PRIVATE_SUFFIXES` | | Name endings of the private network, such as `.network.example` |
| `BENCHMARK_FAMILIES` | All but `long` | Query families to run |
| `BENCHMARK_RUNS` | 24 | Counted runs per query |
| `BENCHMARK_TIMEOUT_SECONDS` | 120 | Longest a query may take |
| `BENCHMARK_CLIENTS` | `4,8` | Client counts for throughput; empty for none |
| `BENCHMARK_SKIP_READS` | Off | `1`: no reads |
| `BENCHMARK_WRITES` | Off | `1`: write tests |
| `BENCHMARK_<NAME>_WRITER_USER`, `_WRITER_PASSWORD` | | Write account; without it, the target's writes are skipped |
| `BENCHMARK_<NAME>_UPDATE_URL`, `_STORE_URL` | Derived from the read address | Update and upload addresses |
| `BENCHMARK_WRITE_CLIENTS` | `1,4,8` | Clients writing at once |
| `BENCHMARK_WRITE_SECONDS` | 20 | Length of each write test |
| `BENCHMARK_WRITE_BATCH_TRIPLES` | 10,000 | Triples in the batch upload; 0 for none |
| `BENCHMARK_LONG_QUERY` | Off | `1`: the `long` family |
| `BENCHMARK_LONG_QUERY_TIMEOUT_SECONDS` | 330 | Client timeout for a long query |
| `BENCHMARK_LONG_QUERY_THRESHOLD_SECONDS` | 180 | Duration from which a query counts as long |
| `RESULTS_SUBFOLDER` | | Results folder and test graph name |

The query file is a JSON array of objects with `id`, `family`, `text` (`{x}` for a parameter), and optionally `values`, `note` and `may_be_empty`.

</details>

## Tests

The `test_*.py` files are the tests; `test_integration_*.py` start a real GreyCat and bridge. They run in the full verification tier:

```bash
scripts/verify.sh full --step tools --accept-partial         # all but the files of the two steps below
scripts/verify.sh full --step tools-store --accept-partial   # four store files (TOOLS_STORE in scripts/verify.sh)
scripts/verify.sh full --step integration --accept-partial   # four bridge integration files (INTEGRATION)
```

Other files: `common.py` holds the shared settings and clients, `endpoint_probe.py` checks that each architecture answers, `measure_reads.sh` measures what queries read from storage. The rest support the tests and the GCL engine.

`refused_shapes/` holds queries that free SPARQL tools (Sparklis, Graph Explorer, Reactodia) send and that are heavy on a large graph, each headed by what the native engine does with it. Replay one with the `sparql` function of the [SPARQL guide](../docs/sparql-guide.md#connecting): `sparql --data-urlencode query@refused_shapes/01_sparklis_entity_labels.rq "$endpoint/greycat/sparql"`.
