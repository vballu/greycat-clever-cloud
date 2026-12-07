# W3C conformance suite

This folder is for contributors who check the triple store against the official W3C tests: it runs the SPARQL 1.0 and 1.1 suites against each architecture, and the N-Triples suite against the importer. `reports/` holds the expected report of each architecture for the SPARQL suites; the full verification tier compares every run with it.

## Running it

```bash
cd extensions/sparql/w3c-conformance
./fetch_suites.sh                                 # downloads the suites, at the revision it pins, into data/rdf-tests
./run_local.sh                                    # embedded Oxigraph architecture
./run_local.sh greycat                            # GreyCat-native architecture
./run_local.sh greycat --federation               # federated query tests
./run_local.sh greycat --federation --accounts    # the same, each bridge requiring an account
```

`run_local.sh` starts a test GreyCat and its bridge on throwaway storage, runs `sparql_suite.py`, then deletes everything. With `--federation` it starts two more instances as remote endpoints. The baseline Oxigraph runs in the suite's own process:

```bash
uv run --python 3.15 --with pyoxigraph --with rdflib python sparql_suite.py data/rdf-tests results reference
```

The N-Triples check imports each file of the W3C N-Triples suite with the triple store's importer, then compares what is stored with Oxigraph's reading of the same file. It is run by hand: the verification only compiles its project, it has no expected report, and `fetch_w3c.py` reads the current suite on the `main` branch, not a pinned revision. It needs GreyCat in `../server` (`scripts/link_launcher.sh extensions/sparql/server`, then `./scripts/install_greycat.sh` there):

```bash
uv run --python 3.15 --with rdflib python fetch_w3c.py data       # the suite into data/files and data/tests.json
../server/bin/greycat install                                       # GreyCat and its libraries in this folder
bin/greycat run check_w3c                                           # what is stored, into results/
uv run --python 3.15 --with pyoxigraph python compare_w3c.py data results results/n-triples.csv
```

`compare_w3c.py` writes one line per test and prints the count of each category: a valid file stored identically, distorted or with loss, an invalid file rejected or accepted.

## Results

Suites at revision `7b5afb9` (`fetch_suites.sh`), 1,153 tests. The full verification tier checks the numbers of both architectures and fails on any change.

| Target | Passed | Failed | Skipped | Out of scope |
|---|---|---|---|---|
| Embedded Oxigraph architecture | 1,009 | 25 | 31 | 88 |
| GreyCat-native architecture | 1,030 | 4 | 31 | 88 |
| Either architecture, federated tests | 5 | 2 | | |

- The 4 native failures are `SHA384` and `SHA512`, which GreyCat does not provide.
- The 25 embedded failures come from Oxigraph's engine; the table below gives the cause of each family.
- The 2 federated failures are by design: a `SERVICE` block nested in another one, and `SERVICE ?variable`, are refused.
- Skipped: tests the W3C only proposed or withdrew, and the federated tests (run with `--federation`). Out of scope: entailment, and the tests described in prose or needing an HTTP endpoint of their own (`http-rdf-update`).

<details>
<summary>The 25 failures of the embedded architecture</summary>

| Family | Tests | Cause |
|---|---|---|
| Numbers | `expr-builtin`: 2 | Oxigraph stores a number in one canonical form: `str()` of `"01"^^xsd:integer` gives `"1"` |
| `GRAPH` blocks | `graph`: 4, `bindings`: 5, `negation`: 1, `subquery`: 2, `aggregates`: 1 | What a `GRAPH` block holds (a `FILTER`, `OPTIONAL`, `VALUES`, `MINUS`, a subquery, an aggregate, another `GRAPH`) sees the graph variable, or the named graphs of the dataset, differently from the standard |
| Zero-length paths | `property-path`: 4 | `:s :p? ?o` and `:s :p* ?o` must return `:s` even on an empty dataset |
| `GROUP_CONCAT` | `aggregates`: 2 | Oxigraph keeps the language tag that all the joined values share; the standard gives a plain string |
| `REDUCED` | `reduced`: 2 | Oxigraph's `REDUCED` removes duplicates. The tests allow it (lax cardinality), but the suite compares the rows exactly |
| Syntax | `syntax-sparql3`: 1 | Oxigraph accepts `?x<?a&&?b>?y`, which the longest-token rule makes an invalid IRI |
| `VALUES` after `GROUP BY` | `bindings`: 1 | Oxigraph refuses a `CONSTRUCT` query with `VALUES` after `GROUP BY` as a syntax error |

</details>

<details>
<summary>Settings, and running the federated suite on the platform</summary>

| Setting | Meaning |
|---|---|
| `CONFORMANCE_ENDPOINT_URL` | The target endpoint |
| `GREYCAT_URL`, `GREYCAT_USER`, `GREYCAT_PASSWORD` | The target's GreyCat, used to load test data |
| `CONFORMANCE_BRIDGE_USER`, `CONFORMANCE_BRIDGE_PASSWORD` | Account on the target bridge |
| `CONFORMANCE_REMOTE_URLS`, `CONFORMANCE_REMOTE_GREYCAT_URLS` | Remote endpoints and their GreyCat instances, comma-separated, same order |
| `CONFORMANCE_REMOTE_GREYCAT_USER`, `CONFORMANCE_REMOTE_GREYCAT_PASSWORD` | Their GreyCat account (default: the target's) |
| `CONFORMANCE_SOURCE_<n>_USER` and `_PASSWORD`, or `CONFORMANCE_SOURCE_<n>_TOKEN` | Identity sent to remote instance n (from 1) |
| `CONFORMANCE_FILTER` | Runs only tests whose name or theme contains this text |
| `CONFORMANCE_SHOW_FAILURES` | `1`: prints expected and actual answers of failed tests |
| `CONFORMANCE_WAIT_SECONDS` | `run_local.sh`: start-up wait, 60 s by default |
| `CONFORMANCE_BRIDGE_PORT` | `run_local.sh`: port of the target bridge, free by default |

An inconsistent identity setting stops the suite before any test. Passwords and tokens are never printed.

On the platform, deploy three instances dedicated to testing (never production: the suite wipes them). Set `BRIDGE_FEDERATION=1` on each bridge, list the two remote endpoints in the target's `BRIDGE_FEDERATION_INSTANCES` and the other one on each remote, and create a read account on each bridge. Then run from the automation application, over the private network:

```bash
CONFORMANCE_ENDPOINT_URL=<target endpoint> GREYCAT_URL=<target GreyCat> GREYCAT_USER=automate GREYCAT_PASSWORD=<…> \
  CONFORMANCE_BRIDGE_USER=<read account> CONFORMANCE_BRIDGE_PASSWORD=<…> \
  CONFORMANCE_REMOTE_URLS=<remote endpoint 1>,<remote endpoint 2> \
  CONFORMANCE_REMOTE_GREYCAT_URLS=<remote GreyCat 1>,<remote GreyCat 2> \
  CONFORMANCE_SOURCE_1_USER=<…> CONFORMANCE_SOURCE_1_PASSWORD=<…> \
  CONFORMANCE_SOURCE_2_USER=<…> CONFORMANCE_SOURCE_2_PASSWORD=<…> \
  uv run --with pyoxigraph --with rdflib python sparql_suite.py data/rdf-tests reports greycat --federation
```

</details>

## Tests and limits

The suite's own tests (`test_sparql_suite.py`, `test_compare_w3c.py`, `test_run_local.py`) run with `scripts/verify.sh full --step conformance-tests --accept-partial`.

The suite treats all blank nodes of a `SELECT` answer as one, compares numbers by value, and rewrites only remote addresses written in angle brackets.
