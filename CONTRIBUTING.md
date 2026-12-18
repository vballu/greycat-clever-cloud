# Contributing

This page is for anyone who changes this repository: it covers branches, commits, tests and what a review checks.

## Set up

You need Rust with `cargo-nextest`, `rustfmt` and `clippy`, [uv](https://docs.astral.sh/uv/), curl, gitleaks and OpenTofu. Some suites also need GreyCat in a program folder: run `scripts/link_launcher.sh FOLDER`, then `./scripts/install_greycat.sh` in it. The versions the continuous integration installs are pinned in `scripts/platform/verify_on_platform.sh`; GreyCat's is in the `project.gcl` of each program.

Pin every tool and dependency (GreyCat and the Explorer, Rust and its crates, Python and its packages, uv, OpenTofu and its providers) to its latest stable release. A pin below it states its reason beside it.

Install the git hooks once: `scripts/hooks/install.sh`. They run gitleaks before each commit and push. Never bypass them with `--no-verify`.

## Branches and commits

- Start from `develop`, on a branch named `feature/…`, `fix/…`, `docs/…` or `chore/…`.
- Open a pull request into `develop`. Say what changed, why, and how you tested it.
- `main` holds released versions, each a signed, annotated tag ([versions.md](extensions/sparql/docs/versions.md)). Never move a published tag or rewrite published history.
- Sign every commit with an SSH key (`git commit -S`, with `gpg.format=ssh`). Write the message in English, in the imperative. One change per commit.
- Put neither `token` nor `secret` in the name of a new file, and give none the `.log` extension: global gitignores often drop such files silently, so the commit misses them and the CI fails.

Never commit a secret, a value of a real installation (an ID, a domain, an IP address, a machine name, a workstation path), output from a real machine, a real dataset, generated files, or a `.gitleaksignore`. Use `example.org`, `.network.example`, `192.0.2.0/24` and `203.0.113.0/24` in examples. `tests/test_guard.py` checks this.

## Tests

Every change comes with its tests. A fixed bug leaves a test that reproduces it.

```bash
scripts/verify.sh quick          # before every push
scripts/verify.sh full           # everything; the CI runs it on every pull request
scripts/verify.sh quick --list   # the steps of a tier
scripts/verify.sh full --step links --accept-partial   # one step alone
```

Tests fail fast: each suite stops at its first failure, each test has a timeout, and a test waits for a state until a deadline, never blindly. Never rerun a failing test until it passes. Rust code passes `cargo fmt --check` and `cargo clippy --all-targets -- -D warnings`. [verification.md](docs/verification.md) explains the tiers and how to read a failure.

## GreyCat programs

- A stored type changes only in the ways GreyCat accepts on existing storage ([overview.md](extensions/sparql/docs/overview.md#limits)): add nullable fields, never rename one, since a rename reads as a removal and loses the values. Fields set at creation are read with `!!`.
- GreyCat 8.4.666 crashes on a `.gcl` file of exactly 16,384 bytes: keep every `.gcl` file another size.

## What a review checks

- Every new behaviour is tested, and every fixed bug has a test.
- The full tier passed on the last commit, with no skipped job.
- The documents say exactly what the code does.
- A new or changed setting is in [settings.md](extensions/sparql/docs/settings.md), with its default from the code.
- A change users can see has its line in [versions.md](extensions/sparql/docs/versions.md). The changes of `tools/`, outside the product, have none, unless they ask users of the product to act.
- A change to a security rule that touches the platform (network filters, proxy addresses, accounts) has run on a real deployment, checked as in [Verifying a deployment](docs/verification.md#verifying-a-deployment).

## Writing documentation

- Plain British English, short sentences.
- Open with one sentence: who the document is for and what it lets them do. Then the command, the result, where to go next.
- Put reference detail in tables or `<details>` blocks, with a blank line after `</summary>` and before `</details>`.
- No history, no em or en dashes. `docs/test_links.py` checks dashes, links and cited tests.
- The verification runs the local walkthrough in [deployment.md](extensions/sparql/docs/deployment.md) as written. If you change it, run `scripts/verify.sh full --step walkthrough`.
