# Agents

This page is for coding agents working on this repository: it gives what the repository is and the rules that hold here. The repository deploys GreyCat on Clever Cloud: two OpenTofu modules (`deploy/linux`, `deploy/cke`), the launcher they share (`deploy/launcher`), the SPARQL extension (`extensions/sparql`) and three examples. `tools/metrics-extract` is an operator tool outside the product: it extracts Warp 10 metrics for the metrics example, its changes have no line in versions.md unless they ask users of the product to act, and the step `metrics-extract` tests it. [README.md](README.md) gives the layout, [CONTRIBUTING.md](CONTRIBUTING.md) the branches, commits, tests and documentation rules, and [docs/verification.md](docs/verification.md) the test tiers and the continuous integration.

## Commands

```bash
scripts/verify.sh quick                                # before every push
scripts/verify.sh full --step <step> --accept-partial  # one step alone
scripts/verify.sh _coverage                            # every test file is run by exactly one step
```

The full tier runs on the continuous integration. On a workstation, run the steps your change touches.

## Rules of this repository

- The repository holds the product (code, examples, tests, documentation, continuous integration, the tools of the extension) and, in `tools/`, operator tools outside the product. Throwaway work goes in `.scratch/`, which git ignores.
- A new test file joins exactly one step of `scripts/verify.sh`. A `pytest.mark.timeout` states its reason on its line or the line above.
- GreyCat programs follow the GreyCat rules of [CONTRIBUTING.md](CONTRIBUTING.md#greycat-programs).
- A change users can see has its line in [versions.md](extensions/sparql/docs/versions.md).
- Pull requests go into `develop` and are merged by rebase; `main` moves to `develop` by fast-forward and holds signed release tags.

## Working with GreyCat

- Stop a GreyCat application before deploying it ([Limits](extensions/sparql/docs/overview.md#limits)).
- Never call `runtime::Runtime::store_stats` in a loop, in code or from the Explorer ([The Explorer](docs/greycat.md#the-explorer)).
- A write trial writes into a graph of its own under `urn:trial:`, never into a loaded dataset such as EuroVoc or DBpedia. It ends by removing what it opened (graphs, accounts, tokens, settings that allow writes) and checks that they are gone.
- Load full datasets and take measurements on a Clever Cloud deployment, never on a workstation.
- The known limits are in [overview.md](extensions/sparql/docs/overview.md#limits) for the triple store and in [operations.md](examples/sparql/compare-oxigraph/docs/operations.md) for standalone Oxigraph. Check them before reporting a limit as new.
