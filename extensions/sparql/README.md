# SPARQL extension

This folder is for anyone who wants a SPARQL 1.1 endpoint on GreyCat: it holds an RDF triple store program for GreyCat, the bridge that clients talk to, and the tools to load large datasets.

The triples live in GreyCat. A Rust bridge is the only public entry: it checks accounts, Biscuit tokens and limits, and answers SPARQL either with Oxigraph's engine (`/sparql`) or by handing the query to an engine written in GCL inside GreyCat (`/greycat/sparql`). [docs/overview.md](docs/overview.md) explains the pieces and their limits.

| Folder | Contents |
|---|---|
| `server/` | The GreyCat program; `hooks/` holds its build hook, warm-up list and launcher declaration |
| `bridge/` | The Rust bridge |
| `tools/` | Python tools: convert, sort, load and verify datasets, benchmarks, endpoint probe |
| `sources/` | Convert RDF/XML or Turtle to N-Triples, upload to a Cellar bucket |
| `w3c-conformance/` | The W3C SPARQL test suites, run against both engines |
| `deploy/` | OpenTofu module that adds the bridge and the automation application to `deploy/linux` |
| `docs/` | The documentation |

## Try it, then deploy it

- On a workstation: [docs/deployment.md](docs/deployment.md) starts GreyCat and the bridge, loads nine triples and queries them.
- On Clever Cloud: [examples/sparql](../../examples/sparql/README.md) deploys GreyCat with `deploy/linux` and the bridge with `deploy/`, in one `tofu apply`. SPARQL runs on the Linux deployment only.

## Documentation

| For | Read |
|---|---|
| Clients | [SPARQL guide](docs/sparql-guide.md) |
| Operators | [deployment](docs/deployment.md), [settings](docs/settings.md), [operations](docs/operations.md), [security](docs/security.md) |
| Contributors | [design](docs/design.md), [data model](docs/data-model.md), [measurements](docs/measurements.md), [glossary](docs/glossary.md), [versions](docs/versions.md) |

The tests run with the rest of the repository ([verification](../../docs/verification.md)).
