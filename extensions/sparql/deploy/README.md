# The deployment of the SPARQL extension

This page is for whoever adds SPARQL to a GreyCat deployed by `deploy/linux`: it says what this OpenTofu module creates and hands back. [examples/sparql](../../../examples/sparql/README.md) calls both modules together; start there.

It creates:

- the bridge, a Rust application with a public HTTPS domain, built from `extensions/sparql/bridge`, that reaches GreyCat in the Network Group as `reader` (and `writer` when `writer_username` is set);
- when `automate` is set, an automation application without a public domain that runs tools of `extensions/sparql/tools` against GreyCat as `automate`.

It gives back `program`, the triple store's declaration for `deploy/linux` (folder, accounts, roles, start check, launcher declarations from `server/hooks/project.sh`, engine settings). SPARQL needs a Network Group.

Engine settings go in `program_settings`, bridge settings in `bridge_settings`, and the three ceilings both read in `twin_ceilings` ([settings.md](../docs/settings.md)).

```hcl
automate = { tasks = ["convert_turtle", "load_triples"], cellar_id = "cellar_...", cellar_bucket = "sources" }
```

The tasks run in order at start, reading sources with the keys of the Cellar add-on. A failing task stops the sequence (`clever logs` shows `task <name> failed`); an unknown task stops everything before it runs. Once done, the application stays up so that the platform does not restart the load. The `benchmark` task needs `automate.benchmark_queries_file`, a JSON file of 64 KiB at most.

Tests: `tests/sparql.tftest.hcl` (`tofu test`) and `tests/test_automate.py` (pytest), run by `scripts/verify.sh`.
