# Testing

This page is for contributors: it explains how to run the tests of the repository, how the continuous integration runs them, and how to check a deployment.

## The rule

Every step stops at the first error, with a message that says what to do. Nothing counts as a success unless it is one.
Every test file of the repository is run by exactly one step.

A suite that runs no test fails. A test that is skipped is named in the summary. A test that leaves a process behind fails its step. A failing test is never run again.

### Fail fast in the tests

| Suite | Stop at the first failure | Timeout |
|---|---|---|
| pytest | `-x` | 30 s per test (`pytest-timeout`, `--timeout=30`). |
| The bridge (`bridge`, `bridge-debug`) | cargo-nextest, `fail-fast = true` | `slow-timeout` in `extensions/sparql/bridge/.config/nextest.toml`: 30 s per test, 90 s in the debug build. |
| GreyCat (`greycat test`) | One module per process (`scripts/greycat_test_parallel.sh`): when a module fails, the others are stopped. | 5 minutes per module, 20 minutes for the step. |
| `format`, `clippy`, CI jobs | Any warning fails. | 10 minutes per check; 15 minutes for the `secrets` job, 30 for `security checks`, 60 for a verification job. |

A pytest test that needs more than 30 s carries `@pytest.mark.timeout(N)`, with the reason beside it.
No test waits blindly: it waits for an observable state until a deadline, then fails. The guard (`tests/test_guard.py`, list `PAUSES`) counts every pause of every test file, with its reason.

## Running the tests

Run from the root of the repository:

```bash
scripts/verify.sh quick      # the quick tier
scripts/verify.sh full       # everything
scripts/verify.sh full --step guard
```

Other options: `--list` and `--groups` print the plan, `--group NAME` runs one group, `--from NAME` resumes at a step, and `--accept-partial` (workstation only) makes a passed partial run return 0.

A run limited by `--step` or `--from` that passes returns exit code 3 and says `PARTIAL`: it did not pass the tier.
On a failure, the script prints the command to run the step again, the failure lines and the end of the output.
The log of each step, and `summary.txt`, stay in the folder printed at the start (`VERIFY_LOGS_DIR` sets it).

Prerequisites are checked before any step, and the message says what to install: Rust with `cargo-nextest`, `rustfmt` and `clippy`, then `uv`, `curl`, `gitleaks`, `tofu`, and GreyCat in each program folder. The full tier also needs the W3C suites (`extensions/sparql/w3c-conformance/fetch_suites.sh`). The `tools` step needs the tags of the repository (`git fetch --tags`): the store test builds the program of the previous release from its tag (`extensions/sparql/tools/test_integration_store_of_version_1_2.py`).
`VERIFY_PROCESSES` sets the processes of the parallel suites (8 by default, 1 for series): lower it when timing tests fail on a busy machine.

### Groups of steps

Each step belongs to one group, defined in `verify.sh` (`CI_GROUPS`). `scripts/verify.sh full --groups` prints them.

| Group | What it holds | Quick tier |
|---|---|---|
| `greycat` | The GCL tests of each program; the local walkthrough at the full tier. | Yes |
| `tools` | The tests of `extensions/sparql/tools`, outside `tools-store` and the bridge integration tests. | No |
| `tools-store` | The longest tools tests, which load, cut and reload the store (`TOOLS_STORE` in `verify.sh`). | No |
| `bridge` | Format, clippy, builds, bridge tests; conformance tests and smoke test at the full tier. | Yes |
| `bridge-stack` | Bridge integration tests and the six W3C conformance runs. | No |
| `bridge-debug` | The bridge tests again, in the debug build. | No |
| `deploy` | The tests of the deployments and examples, Python and OpenTofu, and of `tools/metrics-extract`. | Yes |
| `other` | `coverage`, `guard`, `links`, `verify-scripts`, the launcher and server scripts; `sources` at the full tier. | Yes |

A group runs whole. The tier passes only when every group passes. A W3C conformance result that differs from the number expected in `verify.sh`, in either direction, is a failure.

### Each test file runs once

The `coverage` step checks that each test file is declared by exactly one step of the full tier: `test_*.py` and `*_test.py` for pytest, `*_test.gcl` for GreyCat, each file directly in a crate's `tests/` folder for the bridge.
A step declares its files in the sixth field of `step` in `verify.sh`: a file, a folder written `DIR/`, or `!FILE` to leave one out.
When you add a test file, add it to a step's declaration, then run `scripts/verify.sh _coverage`.

The step also fails if a step's command adds a test selection (`-k`, `--deselect`, a test name), or if a setting, a symbolic link or a nextest or cargo option changes which tests run. Its message names the file to fix.

### The local walkthrough

The `walkthrough` step (full tier, `greycat` group) runs section 2 of [deployment.md](../extensions/sparql/docs/deployment.md) as a reader would, in a fresh copy of the repository with an empty `HOME`.
Each `bash` block after the hidden comment `<!-- walkthrough -->` is run, and its trailing `# ...` lines are the expected output.
If you edit that section, run `scripts/verify.sh full --step walkthrough`.

## Verifying on the platform

`scripts/platform/verify_on_platform.sh` runs the verification on a bare Linux x86_64 machine started for one job. It installs every tool at a pinned, checksummed version, then runs `verify.sh` in an emptied environment. `PLATFORM_VERIFY_LEVEL` sets the tier (`full` by default) and `PLATFORM_VERIFY_GROUP` a group. Its last line gives the result, such as `VERIFY PASSED (level full, group bridge, code 0, ...)`. A full run needs 16 cores and 32 GB.

## Continuous integration on Forgejo

Three workflows live in `.forgejo/workflows/`:

| Workflow | Runs on | Jobs |
|---|---|---|
| `ci.yml` | Every push, and every pull request into `develop` or `main`. | `secrets`, then one `verify-<group>` job per group of the tier, in parallel. |
| `leak-scan-schedule.yml` | Every day at 03:00 UTC, from the default branch. | `secrets` alone. |
| `security.yml` | Every pull request into `develop` or `main`, and every push to them. | `security checks`: no configuration, state, plan, key or environment file in any commit of any branch; shellcheck on every tracked shell script and on the git hooks `scripts/hooks/pre-commit` and `pre-push` (warnings and errors); bandit on every tracked Python file outside the tests and trivy on the OpenTofu code (medium severity and above). trivy is pinned and checked against a checksum written in the workflow, uv against the release and checksum written in `scripts/platform/verify_on_platform.sh`; shellcheck-py and bandit are pinned by version. |

| Run | Tier |
|---|---|
| Push to a branch without an open pull request | `quick` |
| Push to `develop` or `main`, or a pull request into them | `full` |
| Push to a branch with an open pull request | `secrets` only: the pull request run verifies the same commit. |
| Tag push, scheduled run | `secrets` only. |

The verification jobs start only once `secrets` has passed. At the full tier, a run asks for `secrets`, then the eight groups: nine runners at once are the eight groups and `security checks`, which runs on the same events without waiting for `secrets`. The quick tier asks for `secrets`, then four groups.

### Runner tags

Each job asks for its runner through a repository variable, which each installation sets in Settings, Actions, Variables. The repository sets no default.

| Variable | Jobs | Runner |
|---|---|---|
| `SECRETS_RUNNER_TAG` | `secrets` | Linux x86_64, host mode, no root, internet access, `git`, `curl` and `python3`. One core and 1 GB. |
| `CHECKS_RUNNER_TAG` | `verify-...`, `security checks` | Linux x86_64, host mode, no root, internet access. 16 cores and 32 GB. |

For one run at the full tier, an installation needs one runner with `SECRETS_RUNNER_TAG` and nine with `CHECKS_RUNNER_TAG`: the eight `verify-...` jobs and `security checks` run at once. With fewer, the jobs wait in the queue.

Without either variable, Forgejo creates the runs of `ci.yml` and `security.yml` as failed, with `failure to evaluate strategy.matrix on job secrets` or `on job checks`. It also disables `leak-scan-schedule.yml`: set both variables, then enable the workflow again in the Actions tab.

### Settings of the forge

| Setting | Value |
|---|---|
| Default branch | `develop`: Forgejo runs a schedule from the default branch only. |
| Protected `main` and `develop` | No direct push. Merge by named maintainers only. Required checks: every job of `ci.yml` and `security checks`, for the pull request event, written as the patterns `ci / * (pull_request)` and `security checks / * (pull_request)` so that a new job is required at once. A pattern passes when at least one check matches it and every matching check passes: it does not catch a job that a pull request removes or renames, so read the changes to `.forgejo/` before merging. The patterns need a Forgejo that matches one pattern against several checks (17.0.4 does). Block merge if the pull request is outdated. Merge style: rebase into `develop`, fast-forward from `develop` to `main`, never a merge commit. |
| Actions secrets | None. The job token is enough. Put nothing sensitive in repository or organisation variables: forks receive them. |
| Pull requests from forks | The forge holds the run until a maintainer approves it. Read the diff first, `.forgejo/` and the scripts the jobs run included: a fork's own `ci.yml` can set `if: false` on a job, and a check that is `skipped` does not block a merge. Never merge while a `(pull_request)` check is `skipped`. |
| Runners that serve forks | Required: one machine per job, destroyed after it. A job user distinct from the user of the runner is not enough on its own: the jobs run on the host, so an approved fork can read the registration file of the runner (`.runner`) and take over later jobs. |

### Reading a failure

| What you see | What it means |
|---|---|
| `secrets` fails | A possible secret in a new commit or message (`leaks found`), a refused `.gitleaks.toml` or `.gitleaksignore`, or a gitleaks mark without the whole phrase. Remove it from the history, then push again. If the message names `open_pull_request`, the forge API did not answer: run the job again. |
| `VERIFY FAILED (level L, group G, code N, commit ...)` | The log gives the failed step and the command to run it again. Run it on your workstation. |
| `verify-...` fails before the verification | A refused checksum, a missing command, or a checkout that is not `GITHUB_SHA`. The message says which. |
| `security checks` fails | The failed step says which check: `Forbidden files in the history:` with their names (remove them from the history of every branch, then push again), a shellcheck warning, or a bandit or trivy finding. Fix it, then push again. |
| The run fails at once, `failure to evaluate strategy.matrix` | A runner tag variable is missing. |
| A job stays waiting | No running runner has that tag, or all are busy. |

## No secret in a commit or a push

Install the hooks once per copy of the repository:

```bash
scripts/hooks/install.sh
```

| Hook | Checks |
|---|---|
| `pre-commit` | The staged changes. |
| `pre-push` | Every commit the remote does not have, merges included, and the messages of the commits and pushed tags. It also runs `tests/test_guard.py` when the guard's pattern file is present. |

gitleaks runs with no allowlist: a `.gitleaksignore` or `.gitleaks.toml` is refused, and found values are never shown (`--redact`).
Fake test values are plain and of low entropy, so gitleaks does not flag them (for example `test-password-aaaaaaaaaaaaaaaaaaaaaa`).
Only a value that must look like a secret is marked, at the end of its line, with `fake local test value (gitleaks:allow)`, and only in a test file.
Never paste a reading of your machine (`ps`, `env`, logs) into the repository: it carries other programs' secrets.

## Verifying a deployment

`scripts/smoke_test.sh` sends a few requests to a deployed bridge and stops at the first deviation. Here, from the root of the repository, for an installation of [examples/sparql](../examples/sparql/README.md) with writes on (`writer_username = "writer"`):

```bash
SMOKE_TEST_READER_USER=reader SMOKE_TEST_READER_PASSWORD="$(tofu -chdir=examples/sparql output -raw reader_password)" \
SMOKE_TEST_WRITER_USER=writer SMOKE_TEST_WRITER_PASSWORD="$(tofu -chdir=examples/sparql output -raw writer_password)" \
  scripts/smoke_test.sh https://sparql.example.org
```

It checks `/health`, a read through `/sparql` and `/greycat/sparql`, a refusal without an account (401) and of a write with the read account (403). With a writer account it writes, reads back and drops a test graph under `urn:smoke-test:`. With `SMOKE_TEST_SOURCE_URL` (and `SMOKE_TEST_SOURCE_USER`, `SMOKE_TEST_SOURCE_PASSWORD`) it sends a federated query.
Accounts come from the environment and are never printed. Each request times out after `SMOKE_TEST_TIMEOUT_SECONDS` (10 by default).
