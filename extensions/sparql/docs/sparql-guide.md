# SPARQL guide

This guide is for anyone who sends SPARQL queries or updates to the triple store: it shows how to connect, query and write, and what the limits and errors mean.
Installing it is covered in [deployment.md](deployment.md); terms such as "named graph" are in the [glossary](glossary.md).

## Two routes, one dataset

Every request goes to the bridge, and its path chooses the engine. Both read the same triples.

| | `/sparql` | `/greycat/sparql` |
|---|---|---|
| Engine | Oxigraph, inside the bridge | The GCL engine, inside GreyCat, next to the data |
| Whole graphs | `/store` | `/greycat/store` |
| `LOAD <address>` | Yes, public addresses only | No (501) |
| Tokens | Yes | Only if the operator allows them, otherwise 403 |
| Longest query, by default | 300 s | 120 s |

Use `/greycat/sparql` for most reads: it is faster on joins and word search ([measurements.md](measurements.md)). Use `/sparql` for `LOAD`, for tokens where the native route refuses them, or for a feature only Oxigraph covers. The native engine lacks `SHA384` and `SHA512`; other departures from the standard are in [w3c-conformance/README.md](../w3c-conformance/README.md).

## Connecting

The operator gives you the bridge's address and either a password account (`Authorization: Basic`) or a Biscuit token (`Authorization: Bearer`). A token can be narrowed further by its holder, without any key ([security.md](security.md)).

Keep the password off the command line, where other users and the shell history can see it. This function reads it once and hands it to `curl` on standard input, escaped so any password arrives intact:

```bash
endpoint=https://sparql.example.org     # the bridge's address, without a path
sparql_account=client
printf 'Password: '; read -rs sparql_password; echo

sparql() {
  local password=${sparql_password//\\/\\\\}
  password=${password//\"/\\\"}
  printf 'user = "%s:%s"\n' "$sparql_account" "$password" |
    curl -q -s -S --fail-with-body --max-time 60 -K - "$@"
}
```

With a token, send `header = "Authorization: Bearer <token>"` the same way. Raise `--max-time` for long queries. If your environment sets a proxy, add `--noproxy '*'` for calls to your own machine.

## Querying

With the data of the local walkthrough in [deployment.md](deployment.md#2-locally-step-by-step):

```bash
sparql -H 'Accept: text/csv' \
  --data-urlencode 'query=PREFIX ex: <http://example.org/> PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
SELECT ?name WHERE { ?city ex:river ex:loire ; rdfs:label ?name } ORDER BY ?name' \
  "$endpoint/sparql"
```

```text
name
Nantes
Orléans
```

A query can also go by `GET` (`?query=…`) or as a body with `Content-Type: application/sparql-query`. `GET /sparql` alone returns the service description.

| Query | `Accept` formats |
|---|---|
| `SELECT`, `ASK` | `application/sparql-results+json`, `application/sparql-results+xml`, `text/csv`, `text/tab-separated-values` |
| `CONSTRUCT`, `DESCRIBE`, a graph on `/store` | `application/n-triples`, `text/turtle`, `application/rdf+xml` |
| The whole dataset, `GET /store` | `application/n-quads`, `application/trig` |

Without `Accept`, results come in JSON and graphs in N-Triples. Add `--compressed` to receive gzip.

### Graphs

Name a graph with `GRAPH <iri> { … }` or `FROM <iri>`, read all named graphs with `GRAPH ?g`, or pass `default-graph-uri` and `named-graph-uri`.
A query that names no graph reads the default graph: the union of all graphs if the operator set `BRIDGE_UNION_DEFAULT_GRAPH=1` (the service description then lists `sd:UnionDefaultGraph`), otherwise a graph of its own. A query that finds nothing although data was loaded usually reads an empty default graph: name the graph.

### LIMIT on the native engine

On `/greycat/sparql`, a `SELECT` under a `LIMIT` reads only as far as the rows it returns need, when nothing in it needs every solution: a `LIMIT` keeps a query on a large graph short. An `ASK` is read as under `LIMIT 1`.

| Query under a `LIMIT` | How it is read |
|---|---|
| `SELECT DISTINCT ?o WHERE { ?s <p> ?o }`, alone or under `GRAPH <iri>`, without `ORDER BY`, on a graph that keeps the object sets | From the set of the distinct objects of `<p>`, up to 4,096, without reading the triples of the predicate, with or without `LIMIT` ([data-model.md](data-model.md#object-sets)); the rows come in the order of the set. A graph without an exact set reads its triples as in the next rows; with `ORDER BY`, the set is not read |
| One triple pattern, also under `GRAPH ?g`, without `DISTINCT`, without `FILTER`, and without a variable written twice | The pattern stops after `OFFSET` + `LIMIT` triples, in each graph under `GRAPH ?g` |
| Triple patterns; a group of them followed by `BIND` only, with or without `FILTER`; `GRAPH <iri>` over such a group; a `UNION` of such groups. With or without `DISTINCT` and `OFFSET` | In rounds. The first pattern that reads triples, after any path, stops after `OFFSET` + `LIMIT` triples, then twice as many each round, until the query has its rows or the pattern has no more triples. A `UNION` reads its branches in turn and stops after the branch whose reading was cut. When a path is read before the pattern cut, in its group or in an earlier `UNION` branch, a round that falls short is followed by one reading without a cut, the last. When a word search is read before it, in the same places, the query is read whole, once |
| Anything else, such as `GROUP BY`, aggregates, `ORDER BY`, `HAVING`, `VALUES` anywhere in the query, `GRAPH ?g` other than over one triple pattern as in the second row, `OPTIONAL`, `MINUS`, `SERVICE`, a subquery, a `BIND` before the first pattern, two groups side by side. Every `CONSTRUCT` and `DESCRIBE` | Every solution, then the `LIMIT` |

A subquery with its own `LIMIT` follows the same rules. When a query has fewer rows than its `LIMIT` (few distinct values under `DISTINCT` outside the shape of the first row, a `FILTER` that keeps few rows, an `ASK` that answers false), the rounds go to the end of the triples: two to three times the work of one reading, the same memory at its highest. The risk is the time limit.

### Word search

Not standard SPARQL: GreyCat's word index finds values containing given words.

```sparql
SELECT ?s WHERE { ?s <urn:greycat:words> "secteur agricole"@fr }
```

`<urn:greycat:contains>(?value, "words")` checks one value in a `FILTER`. A bulk-loaded graph has a word index only if it was loaded with one. A token that hides predicates cannot use word search.

### What the native engine reads first

The engine of `/greycat/sparql` reads the parts of a query in the order written, except as the table below says, and asks each pattern with the values already found, so a query that names its resources early reads only them.

| Part of the query | How it is read |
|---|---|
| Triple patterns of a group | Together, the pattern with the most terms known first, as the first row found so far binds them |
| `VALUES` in a group, among triple patterns, groups, UNION or GRAPH | First, wherever it is written, when it has 1,000 rows at most, a column without `UNDEF` that is a subject or an object of the first part read after it, no triple pattern of these parts has a constant subject or object, none runs a word search whose words come from a variable, and no other `VALUES` stands before that part. One `VALUES` at most goes first. Otherwise where it is written |
| `VALUES` after the query | First, under the same conditions, when the query is not grouped and its pattern could be asked with the values already found, as below. Otherwise last |
| A group in braces, a UNION branch, the group of an OPTIONAL or of a GRAPH | With the values already found when it holds only triple patterns, or runs a word search whose words come from outside. When it also holds VALUES, UNION, GRAPH, groups of these, a `BIND` that reads only what the parts before it always bind, or filters on what the group always binds: with the values already found when a single row is found so far, or when one subject or object of the first part the group reads is bound in every row; a group whose order of evaluation starts with a `VALUES`, written first or moved first as above, only for a single row. Otherwise once alone, then joined. The filters of the group of an OPTIONAL read the rows found so far either way. When they hold `EXISTS` or `NOT EXISTS`, the group is asked with the values already found only when it is one triple pattern, runs no word search, and a single row is found so far or its subject or its object is bound in every row; otherwise it is read once alone, then joined. Asked row by row, a group costs one lookup per row instead of one reading: more work when the group matches few rows and many rows come in |
| `MINUS`, a subquery, a group that holds `OPTIONAL`, an `EXISTS` (outside the filters of an OPTIONAL group of one triple pattern), or a `BIND` of `RAND`, `UUID`, `STRUUID` or `BNODE` | Once alone, then joined, as SPARQL defines them |

Rows come in no set order without `ORDER BY`.

### Federated queries

A `SERVICE <address> { … }` block reads another triple store, if the operator turned federation on and listed that address. The bridge never forwards your identity: give each remote instance its own in a header line, ideally a token narrowed to that instance and a short lifetime ([security.md](security.md#federated-queries)).

```text
SPARQL-Service-Authorization: https://other.example.org/sparql Bearer <token for that instance>
```

## Writing

Writing needs a write account or a token that allows it. A request is applied in full or not at all.

`POST` an update to `/sparql` or `/greycat/sparql` as `application/sparql-update` (or the form field `update`). Every SPARQL 1.1 update works on both routes, except `LOAD`, which works on `/sparql` only.

```bash
sparql -H 'Content-Type: application/sparql-update' \
  --data-binary 'INSERT DATA { GRAPH <http://example.org/graph/notes> { <http://example.org/nantes> <http://example.org/note> "port city" } }' \
  "$endpoint/sparql"
```

Whole graphs, on `/store` or `/greycat/store`, with the document's format in `Content-Type`:

| Request | Effect | Answer |
|---|---|---|
| `GET /store?graph=<IRI>` | Reads the graph (`?default` for the default graph) | 200, or 404 |
| `PUT /store?graph=<IRI>` | Replaces the graph | 201 if new, 204 otherwise |
| `POST /store?graph=<IRI>` | Adds to the graph | 201 or 204 |
| `DELETE /store?graph=<IRI>` | Deletes the graph | 204, or 404 |
| `POST /store` with N-Quads or TriG | Writes into the graphs the document names | 204 |

```bash
sparql -o /dev/null -w '%{http_code}\n' -X PUT -H 'Content-Type: text/turtle' \
  --data-binary @extensions/sparql/docs/examples/example.ttl \
  "$endpoint/store?graph=http://example.org/graph/cities"
```

On `/sparql`, writes pass one at a time; on `/greycat/sparql`, a write that conflicts with another in the same graph is retried, then answered 409. A graph being bulk-loaded answers 503 to every write. Large datasets go through the loading tools ([tools/README.md](../tools/README.md)).

## Limits

Defaults; the operator may have changed them ([settings.md](settings.md)). A client is its account, or else its address.

| Limit | Default | Beyond it |
|---|---|---|
| Duration: `/sparql`, `/greycat/sparql` | 300 s, 120 s | 504 |
| Memory of a query | 256 MiB | 500 |
| Query or update text | 64 KiB | 413 |
| Document sent to `/store` | 48 MiB | 413 |
| Response | 64 MiB | 500 |
| Data written by one client per minute | 64 MiB | 429 (413 if one write is larger) |
| One write on `/sparql` | 10 s of work, about 160,000 triples | 413 |
| Requests of one client at once | 4 | 429 |
| Wrong passwords or tokens per address per minute | 30 | 429 |
| IRI length in a write | 4,096 bytes | 400 |

Clever Cloud's shared load balancer cuts a request after about 180 s, with a bare 504: long queries are for clients on the private network.

## Errors

Every response carries `X-Request-Id`: give it to the operator when you report a problem. The error body says what was refused and why. When a response has `Retry-After`, wait that long before trying again.

| Status | Meaning |
|---|---|
| 400 | Malformed or impossible request: read the message |
| 401 | No account, or a wrong password or token |
| 403 | Your account or token does not allow this |
| 404 | No such graph or path |
| 405, 415 | Wrong method (updates need `POST`) or unknown `Content-Type` |
| 406 | No format in `Accept` fits this query |
| 409 | Conflict with another write; nothing written: send it again |
| 413 | Too large: split it, or use the loading tools |
| 429 | Too many requests, or too much written: wait |
| 500 | A budget ran out (memory, response size): narrow the query |
| 501 | `LOAD` on `/greycat/sparql`: use `/sparql` |
| 502 | GreyCat or a federated source did not answer properly |
| 503 | Busy, starting, or the graph is being loaded; nothing written |
| 504 | Maximum duration reached: narrow the query, or try the other route |

A write that ends in 500, 502 or 504 may still have been applied: the message says so. Read the graph back before sending it again.
