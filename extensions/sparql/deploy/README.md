# The deployment of the SPARQL extension

This page is for whoever adds SPARQL to a GreyCat deployed by `deploy/linux`: it says what this OpenTofu module creates and hands back. [examples/sparql](../../../examples/sparql/README.md) calls both modules together; start there.

It creates:

- the bridge, a Rust application with a public HTTPS domain, built from `extensions/sparql/bridge`, that reaches GreyCat in the Network Group as `reader` (and `writer` when `writer_username` is set);
- when `automate` is set, an automation application without a public domain that runs tools of `extensions/sparql/tools` against GreyCat as `automate`.

It gives back `program`, the triple store's declaration for `deploy/linux` (folder, accounts, roles, start check, launcher declarations from `server/hooks/project.sh`, engine settings). SPARQL needs a Network Group.

The GreyCat accounts in `program` are `reader`, plus `writer` when `writer_username` is set, `automate` when `automate` is set, and `editor` when `editor = true`. `deploy/linux` generates their passwords and gives them back in its `account_passwords` output.

`editor` is an Explorer account of role `full_admin`: every permission of the triple store and GreyCat's `admin` and `world`. It can create, change and remove accounts and reset their passwords (the `writer` password included, which writes without the bridge quota), back up and export the whole store, and give itself a ten-year session ([security.md](../docs/security.md#greycat-roles-and-their-permissions)). Turning an optional account off stops it being set up at start; one set up earlier stays in GreyCat until removed with `runtime::Identity::remove` ([operations.md](../docs/operations.md#accounts-and-sessions)), together with any account `editor` created.

Engine settings go in `program_settings`, bridge settings in `bridge_settings`, and the three ceilings both read in `twin_ceilings` ([settings.md](../docs/settings.md)).

```hcl
automate = { tasks = ["convert_turtle", "load_triples"], cellar_id = "cellar_...", cellar_bucket = "sources" }
```

The tasks run in order at start, reading sources with the keys of the Cellar add-on. A failing task stops the sequence (`clever logs` shows `task <name> failed`); an unknown task stops everything before it runs. Once done, the application stays up so that the platform does not restart the load. The `benchmark` task needs `automate.benchmark_queries_file`, a JSON file of 64 KiB at most.

Tests: `tests/sparql.tftest.hcl` (`tofu test`) and `tests/test_automate.py` (pytest), run by `scripts/verify.sh`.
