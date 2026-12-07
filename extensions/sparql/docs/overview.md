# A triple store on GreyCat

This page is for anyone meeting the SPARQL extension for the first time: it says what it is, what it is made of, what it cannot do, and what to read next.

## What it is

An RDF triple store, queried in SPARQL 1.1, that keeps its triples in GreyCat, a graph and time series database. Clients talk to a public HTTP bridge; GreyCat stays on a private network.
SPARQL is evaluated in one of two places, and both read the same triples:

| Route | Where SPARQL is evaluated | Suits |
|---|---|---|
| `/sparql` | Oxigraph's engine, inside the bridge, which reads GreyCat lookup by lookup | `LOAD`, features only Oxigraph covers |
| `/greycat/sparql` | A SPARQL engine written in GCL, inside GreyCat, next to the data | Most reads: it is faster on joins and word search |

Tested with GreyCat 8.4.666, Explorer 8.4.133 and Python 3.15. It runs on the Linux deployment of this repository (`deploy/linux`).

## The pieces

```mermaid
flowchart LR
    C[SPARQL client] -->|HTTPS| P[Bridge<br>SPARQL endpoint]
    P -->|private network| G[GreyCat<br>triples, GCL engine]
    G --> S[(Persistent storage)]
    O[Automation application<br>loading, benchmarks] -->|private network| G
    O -->|reads the sources| CE[(Object storage)]
```

| Piece | Folder | What it does |
|---|---|---|
| GreyCat program | `extensions/sparql/server/` | The data model, the indexes, the loading functions and the native SPARQL engine, written in GCL. Started by the shared launcher in `deploy/launcher`. |
| Bridge | `extensions/sparql/bridge/` | A Rust program, the only public entry. Checks accounts and Biscuit tokens, applies limits, evaluates `/sparql`, handles federated queries. |
| Tools | `extensions/sparql/tools/` | Python tools to convert, sort, load and verify large datasets, benchmark, and probe the endpoint. |
| Automation application | `extensions/sparql/deploy/` | An optional application on the private network that runs the tools against GreyCat, reading sources from object storage. |
| Sources | `extensions/sparql/sources/` | Scripts that convert RDF/XML or Turtle to N-Triples and upload files to a Cellar bucket. |
| Conformance | `extensions/sparql/w3c-conformance/` | The W3C SPARQL test suites, run against both routes. |

GreyCat keeps its program and its data together: there is no separate schema, and queries are GCL functions exposed over HTTP. [greycat.md](../../../docs/greycat.md) explains GreyCat itself.

## Limits

- One GreyCat instance and one bridge: a failure or a redeployment interrupts the service.
- GreyCat has no zero-downtime deployment: stop the old instance before the new one starts.
- Tokens are refused on `/greycat/sparql` unless the operator turns them on.
- Through Clever Cloud's shared load balancer, a request is cut after about 180 s; long queries go through the private network.
- GreyCat schedules no backup and has no incremental one: scheduled full archives, kept by restic, come from `deploy/linux` with its `backup` setting.
- The native engine lacks `SHA384` and `SHA512`.
- Rights in tokens go down to the graph and the predicate, not the subject or the value.
- The first read of data after a restart takes seconds.

The full list, with what to do about each: [operations.md](operations.md#known-limits).

## What to read next

| You want to | Read |
|---|---|
| Send queries and updates | [sparql-guide.md](sparql-guide.md) |
| Try it on a workstation, or install it | [deployment.md](deployment.md), then [examples/sparql](../../../examples/sparql/README.md) for Clever Cloud |
| Tune it | [settings.md](settings.md) |
| Run it: load, back up, restore, monitor, troubleshoot | [operations.md](operations.md) |
| Check its protections, roles and tokens | [security.md](security.md) |
| Read the change log | [versions.md](versions.md) |
| Understand how it is built | [design.md](design.md), [data-model.md](data-model.md), [glossary.md](glossary.md) |
| See the figures | [measurements.md](measurements.md) |

<details>
<summary>Changing the GreyCat program</summary>

1. Edit a file in `server/src/`.
2. In `extensions/sparql/server/`, install the tested GreyCat with `./scripts/install_greycat.sh` (on a Mac, with `GREYCAT_ARCH=arm64-apple`), then run `hooks/generate_tests.sh` and `bin/greycat test`. Do not use another `greycat` installed on the machine.
3. Commit on a branch, then redeploy: stop GreyCat, deploy. GreyCat compiles the program at every start, and refuses to start on a type error.

When a stored type changes, GreyCat migrates what it can at start:

| Change to a stored type | Migrated |
|---|---|
| Add a nullable attribute, or one with a default | Yes |
| Add a non-null attribute without a default | No: the server refuses to start |
| Remove an attribute, widen a type (`int` to `int?`), add an enumeration value | Yes |
| Rename an attribute or a type | No: read as a removal and an addition |

Functions have no stored shape: adding or changing one never causes trouble.

</details>
