# Triple store: data model

This page is for contributors to the GreyCat program (`server/`): it shows how triples, graphs and indexes are stored, and how data gets in.
For GreyCat itself, see [greycat.md](../../../docs/greycat.md). For the split between the programs, see [design.md](design.md).

## How a triple is stored

Each graph has its own dictionary of resources. A resource is a GreyCat node that holds its values and its links. A link is written on both ends, so it can be read from either.

```mermaid
flowchart LR
    DICO["Graph dictionary<br>key: hash of the IRI<br>value: the node and its sequence number"]
    DICO --> N["Nantes<br>values: labels, abstract"]
    DICO --> FR["France"]
    DICO --> CP["has country"]
    N -- "outgoing link: has country" --> FR
    FR -. "incoming link: has country, from Nantes" .-> N
    N --> C["Content node<br>a long string"]
```

| Triple or term | Stored as |
|---|---|
| Subject or object that is an IRI | A `Resource` node, found through the graph dictionary |
| Triple whose object is a literal | A `Value` on its subject. The first 8 values sit in the resource, the rest in pages (`ValuePage`) of at most 4,096 bytes. |
| Triple whose object is a resource | A `Link` (predicate node, other end), written as an outgoing link on the subject and an incoming link on the object |
| String of 256 bytes or more | Its own `Content` node; beyond 1,024 bytes, split into `Piece` nodes of at most 1,024 bytes |
| IRI longer than 512 bytes | Its own `Content` node, split the same way |
| Type of a resource | A link like any other |
| Named graph | A `Graph` node, named `default` or by an IRI in canonical form. A plain name `x` stands for `<urn:graph:x>`. |
| Blank node | A resource whose label is scoped to its document: the sort, and `load_api::import_document(graph, path, scope)`, add the source's mark to each label |

A link has no properties. Data that describes a relationship needs its own intermediate node.

## Indexes

| Lookup | How it is served |
|---|---|
| Known subject | The dictionary, then the resource |
| Known object that is a resource | The dictionary, then its incoming links, then those still waiting to be tidied |
| Predicate only | The predicate index: each predicate gives the subjects that use it |
| Predicate and value | The value index: a hash of the predicate and the whole value gives the subjects |
| Value only | The value index, for each predicate of the graph in turn |
| Words of a text | The word index (see [design.md](design.md)) |
| Nothing known | Every resource, in number order |

The indexes return subjects, not triples. The read then visits each subject and keeps what matches.

Removals do not clean the indexes. An entry that no longer matches is a "ghost". When the triple comes back, the ghost is reused, so a list never holds the same subject twice.

### Object sets

Each graph also keeps, for each predicate, the set of its distinct resource objects, up to 4,096 of them (`Graph::OBJECTS_MAX`). `SELECT DISTINCT ?o WHERE { ?s <p> ?o }` is answered from the set, without reading the triples of the predicate: the first query of many tools on an unknown endpoint, `SELECT DISTINCT ?t WHERE { ?s a ?t }`, reads a few thousand nodes instead of every type triple. Only the native engine reads the sets, on the bridge route `/greycat/sparql`: on `/sparql`, the embedded Oxigraph reads every triple of the predicate.

A set is exact or not used, never a ghost:

| State | Meaning | Read by queries |
|---|---|---|
| `exact` | Every distinct resource object of the predicate, and no literal object | Yes |
| `overflow` | More than 4,096 distinct objects | No: the triples are read |
| `mixed` | The predicate has a literal object | No |
| `stale` | A triple of the predicate was removed one by one | No. In a graph loaded in bulk, until the sets are loaded again (`RELOAD_OBJECTS=1`, after a proof); in a graph written one by one, until `CLEAR` |

| Event | What it writes |
|---|---|
| A triple added | One lookup in the set of its predicate. A write only when the object is new for an `exact` set: 4,097 writes per predicate at most over the life of the graph |
| A triple removed | The set of its predicate becomes `stale`, once |
| `CLEAR` | Empty sets, kept from then on |
| Bulk load | No set, until the pass of object sets (below) |

The query must have exactly that shape: `DISTINCT`, `?o` the only variable returned, `?s` used nowhere else, one triple pattern, alone or under `GRAPH` with a graph named, without a path, a filter, a group, an order or `VALUES`. Its LIMIT and OFFSET apply as usual. The rights of a token, `FROM` and the union of the graphs apply as to any read: each graph read answers from its set when it has an exact one, from its triples otherwise.

On a graph edited every day, sets go stale one after the other: they help on graphs loaded in bulk and rarely edited. `load_api::stats` says whether a graph keeps its sets (`objects_indexed`), and `load_api::objects_of(graph, predicate)` gives the state and the objects of one set.

| Graph | Sets |
|---|---|
| Created or cleared by this version, written one by one | From its creation, kept by every write |
| Loaded in bulk | From the pass of object sets, then kept by every write |
| Written one by one and stored by version 1.2.0 or earlier | None, whatever is written to it: it answers from its triples. Bound to no sorted set, it cannot take the pass: it gets sets only once cleared (`CLEAR`) and written again, or copied into a new graph |
| Loaded in bulk by version 1.2.0 or earlier | None until the pass, which needs its sorted set |
| Edited since its sorted set (`edited` in `load_api::stats`) | The pass is refused until the graph is proved against a sorted set of what it holds now (`bulk_api::bulk_adopt`). The proof compares terms number by number: it passes when the edits brought no new term and left no term without a triple; otherwise the new sort is loaded into a new graph ([operations.md](operations.md#object-sets-on-a-graph-already-loaded)) |

Version 1.2.0 (whose store is that of 1.1.0) opens a store that holds sets, reads it and writes to it, and drops the sets of every graph, those it does not write to included. Opened again by this version, every graph keeps none and answers from its triples; each gets its sets back as a graph stored by version 1.2.0 does, in the table above: by the pass for a graph loaded in bulk.

<details>
<summary>The IRI dictionary and its hashes</summary>

| Item | Role |
|---|---|
| `term_hash` | The dictionary key: the first 15 hexadecimal digits of the SHA-256 of the IRI (below 2^60), computed with `Crypto::sha256hex` and `parseHex` |
| `term_check` | A second hash kept in the entry. An IRI is found when both hashes match. |
| `twins` | Two IRIs with the same first hash: the second is stored apart, keyed by its second hash |

Two IRIs equal on both hashes (120 bits) would be taken for one. An IRI that matches the first hash of one IRI and the second hash of a twin is refused, with the whole write.

The same computation is written in GCL (`Graph::hash`) and in Python (`bulk_sort.py`). A test on each side checks the same reference values.

</details>

## Reads

`sparql_api::scan(graph, s, p, o, cursor, limit)` returns a page and a cursor. The next page resumes where the cursor stopped. The bridge uses it.

`sparql_api::match(graph, s, p, o, offset, limit)` rereads from the start for every page: keep it for small answers and tools. Its `next` field is the offset of the next page, null once every match is returned.

Both answer in full whatever is still queued: a query that starts from an object reads its tidied incoming links, then those still waiting in the queue of its district.

## Writes: receive, then tidy

GreyCat never changes a block in place: changing one node rewrites its whole block. Values and outgoing links arrive grouped by subject, so they are cheap. Incoming links land on objects spread over the whole database, so writing them straight away would rewrite almost every block.

So incoming links are queued, then tidied in bulk:

| Phase | Who | What is written |
|---|---|---|
| Receive | The write call | Values and outgoing links on the subject; one line per link in the queue of the object's district |
| Tidy | A background task, every 5 seconds | The incoming links of one district, in one transaction; then its queue is emptied |

A district is a range of resource sequence numbers (2,000,000 by default). Resources created one after another share blocks, so a district is also a set of neighbouring blocks: tidying one writes each of its blocks once.

A graph is in one of two states, stored in the graph:

| State | Entered by | Incoming links |
|---|---|---|
| Incremental (normal) | Default, or `load_api::end_load` | Tidied within about 5 seconds |
| Initial load | `load_api::begin_load` | Queued, nothing tidied until `end_load` |

A load is complete when `pending` is 0 and `tidied` equals `links` in `load_api::stats`.

A tidying round can conflict with a write to the same graph. GreyCat then refuses one of the two in full: the bridge or the loader replays a refused write, and a refused round runs again next time.

<details>
<summary>Write functions</summary>

| Function | Role |
|---|---|
| `load_api::create_graph(name, link_threshold, content_min, key_mode, district_size)` | Creates a graph with its settings. An existing graph keeps its own. |
| `load_api::begin_load(graph)`, `end_load(graph)` | Switch between initial load and incremental mode |
| `load_api::ingest(graph, lines)` | Receives N-Triples lines, in one transaction |
| `load_api::import_file(graph, path)` | Receives a file uploaded under `files/`, in one transaction |
| `load_api::apply(kinds, graphs, texts)` | Creates, clears or drops graphs, removes or adds triples, in order, in one transaction |
| `load_api::apply_within(kinds, graphs, texts, ms, most)` | The same, abandoned `ms` milliseconds after arrival (0: no deadline), and refused whole beyond `most` bytes counted (`write quota exceeded`). The bridge calls this one. |
| `load_api::remove_triples(graph, lines)` | Removes values from their subject, links from both ends or from the queue |
| `load_api::clear_graph`, `drop_graph`, `rename_graph` | Without copying |
| `load_api::tidy(graph)` | Tidies one district now, whatever the state |
| `load_api::stats(graph)` | Counters: resources, triples, values, links, `pending`, `tidied`, `loading`, `objects_indexed` |
| `load_api::has_incoming(graph, s, p, o, max_scan)` | Whether a link can be read from its object; used by `verify.py` |
| `load_api::objects_of(graph, predicate)` | The state and the objects of the object set of a predicate; used by `verify.py` |
| `load_api::start_tidying()` | Registers the tidying and word indexing tasks; called at server start |

</details>

<details>
<summary>Graph settings</summary>

| Setting | Default | Effect |
|---|---|---|
| District size | 2,000,000 resources | Memory of one tidying transaction |
| Link threshold | 0: always a separate list | Above 0, links stay in the node up to this number (64 at most) |
| Long string length | 256 bytes | From this length a string gets its own node. Higher values are not honoured. |
| Key mode | `exact` | `host_lowercase` or `folded` to merge IRI variants |

The worker and cache settings for loading and serving are in [settings.md](settings.md).

</details>

## Bulk load

The bulk load is how a large dataset enters a new graph. The tools sort the data outside GreyCat (`bulk_sort.py`), then GreyCat writes its storage from start to finish in passes, looking nothing up and rewriting nothing.

| Pass | Function | File | Writes |
|---|---|---|---|
| 1 | `bulk_api::bulk_terms` | `terms.gz` | One resource per IRI or blank node, in number order |
| 2 | `bulk_api::bulk_dictionary` | `dictionary.gz` | The IRI dictionary, in hash order |
| 3 | `bulk_api::bulk_values` | `values.gz` | Values, in subject order |
| 4 | `bulk_api::bulk_links` | `links.gz` | Outgoing links, in subject order |
| 5 | `bulk_api::bulk_incoming` | `incoming.gz` | Incoming links, in object order |
| 6 | `bulk_api::bulk_predicates` | `predicates.gz` | The predicate index |
| 7 | `bulk_api::bulk_value_keys` | `keys.gz` | The value index |
| Words, optional | `bulk_api::bulk_words` | `words.gz` | The word index |
| Finish | `bulk_api::bulk_finish` | | Declares the indexes complete: the graph becomes queryable |
| Object sets, optional | `bulk_api::bulk_objects`, then `bulk_objects_finish` | `objects.gz` | The object sets, on a finished load |

`bulk_load.py` cuts each file into slices of `CHUNK_LINES` lines: one slice is one background task and one transaction. Until `bulk_finish`, the graph is held: closed to every other write and skipped by queries (a query that names it gets an error). The loader holds it for its launch (`bulk_api::bulk_hold`) and sends every slice and step signed with the mark of that launch, through `bulk_api::bulk_held_slice` and `bulk_api::bulk_held_step`: the functions of the table are not exposed, and GreyCat refuses the call of a launch that no longer holds the graph. How to run it is in [tools/README.md](../tools/README.md).

The pass of object sets runs on a graph whose load is finished, held closed to one-by-one writes while queries go on: they read the triples until `bulk_objects_finish`. GreyCat refuses it on a graph that received or lost triples one by one since its sorted files (`edited` in `load_api::stats`): its sets would not say what it holds. Such a graph is first proved to hold its sorted set again (`bulk_api::bulk_adopt`).

## Permissions

Every exposed function declares its permission. None is open to GreyCat's `api` permission. Which role holds which permission, and why, is in [security.md](security.md).

<details>
<summary>Permissions and the functions they open</summary>

| Permission | Functions |
|---|---|
| `read` | `sparql_api` reads, `load_api::stats`, `count`, `has_incoming`, `objects_of`, `revocation_api::taken_back`, `diagnostic::storage_bytes` |
| `write` | `sparql_api::update_counted`, `sparql_api::update_within_counted`, `load_api::apply_within`: the writes counted against a client's write quota. The bridge's write account calls only these. |
| `load` | The rest of `load_api` (including `task_states`), the exposed functions of `bulk_api` (`bulk_hold`, `bulk_beat`, `bulk_release`, `bulk_open`, `bulk_progress`, `bulk_held_slice`, `bulk_held_step`, `bulk_held_expect`, `bulk_held_adopt`, `bulk_fold`, `bulk_forms`), and the uncounted writes `sparql_api::update`, `sparql_api::update_within`, `load_api::apply` |
| `maintenance` | `diagnostic::compact`, `diagnostic::wait`, `diagnostic::reads` |
| `revoke` | `revocation_api::take_back`, `give_back` |
| `admin` (GreyCat's) | `load_api::start_tidying` |

</details>

## Known limits

- The bulk load writes a whole graph from one sorted set: it starts on an empty graph, or on a graph proved to hold that sorted set or its beginning (`bulk_api::bulk_adopt`). It adds no second dataset to a graph: later triples are added one by one.
- Removing a link to a heavily linked object scans its list of incoming links. So does looking up the links of one predicate towards such an object.
- New objects still go into the dictionary at scattered places during incremental writes.
- Whether GreyCat reclaims the space of a dropped graph, even after compaction, is not known.
- Two GreyCat processes must never open the same storage: stop GreyCat before redeploying it, and keep zero-downtime deployment off.
