# Glossary

This page is for readers new to RDF or GreyCat: it explains the words used in the triple store documentation, one line each.

## Data and queries

- RDF: the W3C standard that stores knowledge as triples.
- Triple: one fact, subject, predicate and object ("Nantes, has country, France").
- IRI: a web address used as a name, such as `http://example.org/nantes`.
- Literal: a value that is not an IRI: a text (possibly with a language, `"Nantes"@fr`), a number, a date.
- Blank node: a thing without an IRI, named by a label (`_:a`) valid only in its document.
- Named graph: a set of triples kept under an IRI.
- Default graph: the graph a query reads when it names none, either its own graph or the union of all graphs.
- SPARQL: the W3C query language for RDF; the triple store follows version 1.1.
- Graph Store protocol: reading or replacing a whole graph with plain HTTP methods, on `/store`.
- Federated query: a query that also reads another triple store, through `SERVICE`.
- Word search: finding values that contain given words (`<urn:greycat:words>`); not standard SPARQL.

## The product

- Bridge: the Rust program clients talk to; it checks access, then answers or passes the request to GreyCat.
- Oxigraph: an open-source RDF database whose SPARQL engine the bridge uses.
- Embedded Oxigraph architecture: Oxigraph's engine in the bridge reads triples from GreyCat (route `/sparql`).
- GreyCat-native architecture: a SPARQL engine written in GCL runs inside GreyCat (route `/greycat/sparql`).
- Standalone Oxigraph: a separate Oxigraph with the same data, used as a benchmark baseline.
- Launcher: the scripts that prepare storage and start GreyCat.
- Loading tools: the Python programs that convert, sort, load and check datasets.
- Automation application: the machine that runs the loading tools, next to GreyCat.

## GreyCat

- GreyCat: a database that runs a program next to its data.
- GCL: GreyCat's programming language.
- Node: an object GreyCat stores on disk; each resource is one.
- Block: the unit GreyCat reads and writes on disk; it holds several nodes.
- Worker: a GreyCat unit that handles one request or task at a time, with a share of the cache.

## Access and security

- Role, permission: a permission opens GreyCat functions; a role groups permissions.
- Biscuit token: a signed text used instead of a password; it can limit graphs, predicates and volume, and it expires.
- Attenuation: narrowing a token; restrictions can be added, never removed.
- Revocation: cancelling a token before it expires.
- Zero trust: the bridge never forwards a client's identity to another instance.
- Private network: the network joining GreyCat, the bridge and the automation application.
- Quota, rate limit: per-client ceilings on bytes written or requests; beyond them, the bridge answers 429.

## Storage and operations

- Storage: the folder where GreyCat keeps its data.
- Storage lock: keeps two GreyCat processes from opening the same storage.
- Write lock: in the embedded architecture, one write goes through at a time.
- Object storage: an S3 file store (Cellar on Clever Cloud) for sources and reports.
- Bulk load: loading a large dataset into a new graph, sorted first, then written in passes.
- Sorted set: the files the sort produces, with a manifest.
- Slice: a fixed number of lines written in one transaction.
- Hold: a graph being bulk-loaded is closed to other writes until the load ends.
- Lease: how long a hold lasts without a heartbeat from its loader.
- Tidying: writing queued incoming links into place in the background.
- Compaction: reclaiming dead disk space.
- Maintenance mode: a one-off GreyCat start for defragmentation or restore (`GC_MAINTENANCE`).
