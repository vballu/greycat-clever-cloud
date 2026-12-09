# Triple store: design

This page is for contributors: it says what the triple store guarantees, which program does what, and why it is built this way.
How the data is stored is in [data-model.md](data-model.md). The figures behind the comparisons are in [measurements.md](measurements.md).

## What it is

The triple store keeps RDF triples in GreyCat and answers SPARQL 1.1 through a Rust program, the bridge. It offers two ways to answer a query, on the same data:

| | Embedded Oxigraph architecture | GreyCat-native architecture |
|---|---|---|
| Route on the bridge | `/sparql`, `/store` | `/greycat/sparql`, `/greycat/store` |
| SPARQL engine | Oxigraph's libraries (`spargebra`, `sparopt`, `spareval`), inside the bridge | Written in GCL, inside GreyCat (`server/src/sparql/`) |
| Calls to GreyCat | One simple lookup per call, so many per join | One call per query |
| Writes ordered by | A lock in the bridge: one write at a time | GreyCat transactions: a conflicting write is refused, the bridge replays it |

Both deploy from the same commit and share one GreyCat instance. `BRIDGE_ENGINE=greycat` makes `/sparql` use the GreyCat-native architecture too.

A standalone Oxigraph holding the same data serves as the baseline for benchmarks. It is not part of the product: `examples/sparql/compare-oxigraph` installs it.

```mermaid
flowchart LR
    U[SPARQL client]
    subgraph P[Bridge, in Rust]
        H[HTTP protocol<br>formats, accounts, limits]
        O[Oxigraph engine]
    end
    subgraph G[GreyCat]
        A[Exposed functions<br>read, write, load]
        E[SPARQL engine in GCL]
        M[RDF model<br>indexes, word search]
        S[(Storage)]
    end
    T[Loading tools, in Python]
    U -->|HTTPS| H
    H --> O
    O -->|one simple lookup per call| A
    H -->|the whole query| A
    A --> E
    A --> M
    E --> M
    M --> S
    T -->|sorted files, slice by slice| A
```

GreyCat has no public address. The bridge and the loading tools reach it over a private network.

## What it guarantees

The targets are the W3C 1.1 Recommendations. RDF 1.2 and SPARQL 1.2 are still drafts and are not targeted. Where the W3C publishes a test suite, that suite is the evidence; otherwise the repository has its own tests.

| Area | Standard | What is covered | Evidence |
|---|---|---|---|
| Data model | RDF 1.1 Concepts | IRIs, blank nodes, literals, a default graph and named graphs. A triple exists once per graph. Terms are parsed with Oxigraph's rules, so the embedded architecture reads back whatever GreyCat stores. | GCL tests, comparison with pyoxigraph |
| Formats | RDF 1.1 formats, JSON-LD, SPARQL result formats | N-Triples is parsed in GCL, the other formats in the bridge with Oxigraph's libraries. An invalid line is rejected and counted. | W3C N-Triples suite, bridge tests |
| Query, update, protocol | SPARQL 1.1 Query, Update, Protocol, Graph Store Protocol, Service Description | The whole language. An update applies in full or not at all. | W3C suites |
| Federation | SPARQL 1.1 Federated Query | `SERVICE`, only to the instances the operator lists | W3C federation tests |
| Word search | None (extension) | A word index over text literals, usable from SPARQL | GCL and bridge tests |
| Operations | None | Bulk load, resume after interruption, verification, accounts, query limits, backup and restore, monitoring, compaction | Tests and real loads |

Out of scope: inference at query time (SPARQL 1.1 Entailment Regimes), RDF 1.2 and SPARQL 1.2, geographic search.

Known gaps of the GreyCat-native architecture: `SHA384` and `SHA512` are missing (GreyCat has neither the functions nor bitwise operators to write them). `LOAD` and `SERVICE` are parsed in GCL and carried out by the bridge, since GreyCat has no HTTP client. Current conformance results are in [w3c-conformance/README.md](../w3c-conformance/README.md).

<details>
<summary>Word search: how it works</summary>

The code is in `server/src/model/words.gcl`.

| Point | Behaviour |
|---|---|
| Splitting | `String.nfkd_casefold` removes case and accents. Anything that is neither a letter nor a digit separates two words. |
| Stop words | One short list for French, one for English. The literal's own language picks the list. A search with no language drops the stop words of both. |
| Index | Per graph: each word gives the list of subjects. Only text is indexed, not numbers or dates. |
| Several words | The search starts from the rarest word, then rereads each subject's literals: all the words must appear in the same literal. |
| From SPARQL | `?s <urn:greycat:words> "secteur agricole"@fr` queries the index. `<urn:greycat:contains>(?value, "words")` checks a literal already read, to restrict the search to a predicate. |
| Changes | An added literal is indexed in the background. A deleted literal stays listed, and rereading the literals discards it. |
| Bulk load | A separate pass: `SORT_WORDS_ONLY=1` then `LOAD_WORDS=1`, on a graph already loaded. |
| Both architectures | The GCL engine reads the index directly. The bridge reads the predicate through `sparql_api::scan` and asks GreyCat to evaluate the function (`sparql_api::words_hold`). |

Splitting is computed in GCL only. The bulk sort does not compute what a character becomes: it reads it from `tools/word_table.tsv`, made by `tools/word_table.py` from what GreyCat's `Words::fold` returns for every character, and a GreyCat test reads the table again. The sort repeats only the cut at spaces and the stop word lists; the same test cases (`tools/words_reference.json`) run on both sides.

Limit: a search for one very common word rereads a long list of subjects, literal by literal. It has not been measured.

</details>

## Who does what

| Part | Where | Role |
|---|---|---|
| Storage, transactions, workers and cache | GreyCat | Nodes and indexes written in blocks; one call is one transaction; one worker per request or background task |
| HTTP entry point, accounts, roles | GreyCat | Each exposed function is called with `POST` and JSON arguments; per-function permissions |
| RDF model | `server/src/model/graph.gcl` | Resources, values, links, named graphs, the IRI dictionary, the indexes, tidying of incoming links |
| N-Triples parsing | `server/src/model/ntriples.gcl` | Canonical form of terms, rejection of invalid lines |
| Word search | `server/src/model/words.gcl` | Splitting, stop words, word index |
| Loading functions | `server/src/api/load_api.gcl`, `bulk_api.gcl` | Additions, removals, batches of changes in one transaction; the passes of the bulk load |
| Read functions | `server/src/api/sparql_api.gcl` | Cursor-based lookup for the bridge; entry point of the GCL engine |
| SPARQL engine | `server/src/sparql/` | `parser.gcl`, `engine.gcl` (evaluation), `regex.gcl` (`REGEX`, `REPLACE`), `update.gcl` (one request, one transaction), `number.gcl`, `writer.gcl` |
| Maintenance functions | `server/src/diagnostic.gcl`, `server/src/api/revocation_api.gcl` | Storage size, compaction, read measurement; revoked tokens |
| Bridge | `bridge/` | SPARQL protocol, formats, whole graphs, service description, accounts, tokens, limits, federation, Oxigraph's engine for `/sparql` |
| Loading tools | `tools/` | Conversion, external sort, slice-by-slice loading, verification, benchmark |
| Conformance suite | `w3c-conformance/` | Runs the W3C suites against each architecture |

### One query through each architecture

```mermaid
sequenceDiagram
    participant U as Client
    participant P as Bridge
    participant G as GreyCat
    Note over U,G: Embedded Oxigraph architecture, /sparql
    U->>P: SPARQL query
    P->>P: parsing and plan (Oxigraph)
    loop for each pattern and intermediate result
        P->>G: sparql_api::scan
        G-->>P: a page of triples and a cursor
    end
    P-->>U: response in the requested format
    Note over U,G: GreyCat-native architecture, /greycat/sparql
    U->>P: SPARQL query
    P->>G: sparql_api::query (the whole query)
    G->>G: parsing, joins, filters, sorting in GCL
    G-->>P: result in JSON
    P-->>U: response in the requested format
```

An update through the embedded architecture is evaluated in the bridge on an in-memory layer, then written by one call to `load_api::apply_within`: one transaction. Before that, the bridge asks GreyCat which of the added triples it already holds, one call per batch (`sparql_api::triples_held`).

For a bulk load, the Python tools read, sort, number and deduplicate the data and compute the IRI hashes (the same SHA-256 as GreyCat). GreyCat then writes each sorted slice in one transaction. See [data-model.md](data-model.md) and [tools/README.md](../tools/README.md).

## Design decisions

| Decision | Reason |
|---|---|
| Two architectures behind one bridge, on shared storage | The Oxigraph engine gives conformance for free; the GCL engine runs joins next to the data. Both stay comparable on the same data. |
| The SPARQL protocol lives in the bridge, even for the native architecture | GreyCat only serves functions called with `POST` and JSON, no free routes. |
| `LOAD` and `SERVICE` run in the bridge | GreyCat has no HTTP client. |
| A regular expression engine written in GCL | GreyCat has none. |
| The IRI dictionary is keyed by a numeric hash of the IRI | A text-keyed GreyCat dictionary is ordered by a hash nobody outside can follow; a numeric key keeps sorted input in order. |
| The value index key is the predicate and the whole value | A common value such as `"France"@fr` is held by a huge number of subjects, far fewer per predicate. |
| Reads page with a cursor, not an offset | An offset rereads from the start for every page. |
| The GCL engine reads a query under a `LIMIT` in rounds, on a closed list of shapes, and counts the rows it returns after `DISTINCT` and `OFFSET` | Read whole before its `LIMIT`, the neighbours of a hub asked by the free tools read every link of the hub and fill the cache of a GreyCat worker. Each round starts again from nothing, so the rows are those of the whole query; a shape outside the list is read whole ([sparql-guide.md](sparql-guide.md#limit-on-the-native-engine)). |
| Nested loop join enabled in Oxigraph's engine | Without it, the engine reads each pattern in full from GreyCat. |
| Bulk load sorted outside GreyCat | Data that arrives in index order is written once, block after block. |
| Incoming links are queued, then tidied by district | Writing them directly scatters writes over the whole database. |
| One write at a time on `/sparql` (write lock) | Oxigraph's evaluation reads then writes; without the lock, concurrent updates of the same value overwrite each other. |
| An update is one GreyCat transaction | A request applies in full or not at all. |
| Word splitting in GCL; the bulk sort reads a table GreyCat produces | The bulk sort must split exactly as GreyCat does, whatever the Unicode tables of its Python. |
| Every exposed function declares its permission; none is open to `api` | Each account gets only what its job needs (checked by `server/tests/test_permissions.py`). |
| Federation only to listed instances, never forwarding the client's identity | No remote instance is trusted (zero trust). |
| Each bridge computation runs in a separate process | A computation that reads no data still stops at its deadline, and a fatal error does not take the bridge down. |
| The GCL engine caps its own recursion depth | GreyCat crashes on too deep a stack. |
| The GCL engine asks a group of triple patterns alone, or one whose word search takes its words from outside, with the values already found; any other group only when it gives the same rows, runs no word search whose words come from a variable, and a single row is found so far or every row binds the same subject or object of the first part the group reads | The free tools put the resources they show in VALUES, then ask OPTIONALs and UNIONs about them: read alone first, those groups would read every label or link of the graph. A group that no row narrows is read once alone, rather than once per row ([sparql-guide.md](sparql-guide.md#what-the-native-engine-reads-first)). |

## Which architecture for which need

| Need | Choice | Why |
|---|---|---|
| A fast read-only endpoint, no fine-grained permissions | Standalone Oxigraph | About ten times the read throughput of the native architecture. It has no query time or memory limit: put a proxy in front. |
| Data already in GreyCat, exposed in SPARQL | GreyCat-native | No copy of the data; under half a second at the median for every query family measured. |
| Per-token permissions (graphs, predicates, limits) | GreyCat-native with `BRIDGE_TOKENS_GREYCAT_NATIVE=1` | Standalone Oxigraph cannot do it; the embedded architecture can, ten times slower. |
| Word search | GreyCat-native | It only exists in GreyCat, and the native architecture answers twice as fast. |
| Strictest conformance | GreyCat-native | Fewest failures in the W3C suite. |
| Federation to any endpoint | Standalone Oxigraph | The product federates only to listed instances. |
| Concurrent updates of the same values | GreyCat-native | Correct, and faster than the embedded architecture. Standalone Oxigraph loses updates. |
| Many independent writes | Standalone Oxigraph, in write mode | About ten times more writes per second. |
| Small storage | Either product architecture | 35 GB against 102 GB for the same data, on GreyCat 8.4.665 and 16 cores, 32 GB ([measurements.md](measurements.md)). |

The embedded architecture wins on no measured criterion. Use it when Oxigraph's own engine matters more than speed. Never write the same data through both architectures at once.
