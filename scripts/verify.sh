#!/usr/bin/env bash
# Verification of the repository: runs the test suites one by one, and stops at the first one that fails.
#
#   scripts/verify.sh quick|full [--step NAME | --from NAME | --group NAME] [--accept-partial]
#   scripts/verify.sh quick|full [--group NAME] --list
#   scripts/verify.sh quick|full --groups
#
#   quick : coverage of the test files, guard, links, format and clippy of the bridge, builds (bridge, GreyCat, GCL
#           project of the conformance suite), tests of the verification scripts, the launcher, the bridge, the GCL
#           tests of each program (the triple store, examples/hello, examples/metrics), the server tests of the triple
#           store, and the OpenTofu modules and examples (deploy/linux, deploy/cke, extensions/sparql/deploy,
#           examples/*): their Python tests and `tofu test`, and the tests of tools/metrics-extract.
#   full  : everything. The quick suites, plus the whole tools suite, the integration tests,
#           extensions/sparql/sources, the bridge in Python, the tests of the conformance suite, the smoke test against
#           a local stack, the local walkthrough of extensions/sparql/docs/deployment.md run as written, and the W3C
#           conformance suite in both architectures, alone then federated, without then with --accounts.
#   --step NAME  : runs this step only (the prerequisites are still checked).
#   --from NAME  : resumes at this step, then runs the steps after it.
#   --group NAME : runs only the steps of this group (CI_GROUPS, below), all of them: continuous integration runs one
#                  group per job, in parallel. This is not a partial verification: the group runs whole,
#                  and the tier passes only when each of its groups passes.
#   --list       : prints the steps of the tier (or of the group), in order, with their command.
#   --groups     : prints the groups that have steps at the tier, one per line, followed by their steps.
#   A verification reduced by --step or --from, or that follows a test plan (VERIFY_PLAN), returns code 3, even
#   when it passes: it has not passed the tier. On the workstation only, --accept-partial makes it return 0; the
#   continuous integration and the platform never pass it.
#
# The rule (see docs/verification.md): each step stops at the first error, and nothing
# counts as a success unless it truly is one. A step fails if its command returns a non-zero code, if its output
# reports a failure, or if it does not say how many tests ran, or says zero. In each suite, the first failing test
# stops the suite, and each test has a timeout: 30 s per test for pytest (pytest-timeout) and for the bridge
# (cargo-nextest, extensions/sparql/bridge/.config/nextest.toml), GREYCAT_TIMEOUT_SECONDS for a greycat step,
# LINT_TIMEOUT_SECONDS per check of the bridge sources (format, clippy), TOFU_TIMEOUT_SECONDS for a tofu step. The W3C
# conformance suite also fails on any deviation from the expected numbers. A skipped test is written in the step
# summary, with the reason, and counted. A missing tool stops the run before any step: no suite is skipped for lack of
# its tool, as the bridge tests would be without cargo.
#
# Prerequisites, checked before anything else: cargo, cargo-nextest, rustc (at least the `rust-version` of Cargo.toml,
# when set), cargo fmt and cargo clippy (the rustfmt and clippy components), uv, curl, gitleaks, timeout and ps (the
# greycat steps), tofu and python3 (the tofu steps), GreyCat installed in the folder of each program at the version of
# its project.gcl (scripts/link_launcher.sh, then scripts/install_greycat.sh there), 8 GiB free, and for the full tier
# the W3C suites in extensions/sparql/w3c-conformance/data/rdf-tests (script: fetch_suites.sh).
#
# On exit, even on an error or an interruption: the processes started by a step are stopped by their process group
# number, gcdata and files are removed from the folder of each program, and the conformance reports are restored when
# they differ only by their ports. When they differ otherwise, this is reported, and the verification fails.
#
# Settings, for the tests of this script itself (scripts/test_verify.py):
#   VERIFY_PLAN       a file read instead of the list of steps (lines `step …`, see `plan`): the
#                       verification is then partial, code 3 unless --accept-partial;
#   VERIFY_LOGS_DIR   the folder for the logs of the steps and for the summary, summary.txt (by default, a new folder
#                       under TMPDIR, kept and printed);
#   VERIFY_FREE_DISK_GIB  the free space required, in gibibytes (8 by default);
#   VERIFY_GREYCAT_TIMEOUT_SECONDS  the timeout of a greycat step, in seconds (1200 by default);
#   VERIFY_LINT_TIMEOUT_SECONDS     the timeout of a check of the bridge sources (format, clippy), in seconds (600
#                       by default);
#   VERIFY_TOFU_TIMEOUT_SECONDS     the timeout of a tofu step, in seconds (600 by default).
# And for everyone:
#   VERIFY_PROCESSES  the number of processes of the suites run in parallel: tools, tools-store, integration,
#                       launcher and the tests of the verification scripts (pytest -n, with pytest-xdist), and the GCL
#                       modules of the greycat steps (at most 8, see `greycat_processes`). 8 by default;
#                       1 to run everything in series.
#   VERIFY_BASETEMP_DIR  an existing folder on a disk with room, for the temporary files of the tests of the
#                       verification scripts (pytest --basetemp): the run makes its own folder inside it, and removes
#                       it on exit. The platform sets it beside the repository. By default, pytest keeps them under the
#                       TMPDIR of the run.
set -euo pipefail
# VERIFY_BASETEMP_DIR is read once, from the folder of the caller, as an absolute path: the run makes its own folder
# inside it once its cleanup is in place (see `base_tmp`), and the steps receive that folder instead.
base_parent=""
if [ -n "${VERIFY_BASETEMP_DIR:-}" ]; then
  base_parent="$(cd "$VERIFY_BASETEMP_DIR" 2> /dev/null && pwd -P)" || {
    echo "verify: VERIFY_BASETEMP_DIR is not an existing folder: create it, or unset it" >&2
    exit 1
  }
  # inside the repository, the temporary files of the tests would be test files of the repository for the coverage
  # check and for pytest, and would be left there by a run that is killed
  case "$base_parent/" in
    "$(cd "$(dirname "$0")/.." && pwd -P)/"*)
      echo "verify: VERIFY_BASETEMP_DIR is inside the repository ($base_parent): choose a folder outside it" >&2
      exit 1 ;;
  esac
fi
unset VERIFY_BASETEMP_DIR
# A PYTEST_ADDOPTS left in the terminal ("-k one", "--deselect …") would remove tests from each suite, and the
# script would conclude "passed"; a PYTEST_PLUGINS would load a plugin that can do the same. The suites run here
# with their own options and plugins only.
unset PYTEST_ADDOPTS PYTEST_PLUGINS
# Likewise, a MODULE_TIMEOUT_SECONDS left in the terminal would replace the timeout of each GCL module of the greycat
# step (greycat_test_parallel.sh): a large value would leave a module that hangs running until the step's own timeout.
unset MODULE_TIMEOUT_SECONDS
# And every NEXTEST_ variable: NEXTEST_RETRIES would run a failing bridge test again and count it passed ("flaky"),
# NEXTEST_FLAKY_RESULT decide how such a test counts, NEXTEST_PROFILE replace the profile of a step and its timeouts.
# Likewise the cargo settings of the environment that change what a test binary is or how it runs: a runner of the
# target (CARGO_TARGET_<triple>_RUNNER, which nextest reads), compiler flags (RUSTFLAGS, CARGO_ENCODED_RUSTFLAGS,
# CARGO_BUILD_RUSTFLAGS, CARGO_TARGET_<triple>_RUSTFLAGS, which can set a --cfg), a compiler or a wrapper of it
# (RUSTC, RUSTC_WRAPPER, RUSTC_WORKSPACE_WRAPPER and their CARGO_BUILD_ forms, which can add a --cfg too) and the
# settings of a profile (CARGO_PROFILE_<name>_…). A .cargo/config file in the repository is refused by the coverage
# check. What still reaches the cargo steps: the other cargo and rustup settings of the environment (CARGO_HOME,
# RUSTUP_TOOLCHAIN, …) and a .cargo/config.toml in a folder above the repository, which verify_on_platform.sh refuses
# on the platform only.
for name in "${!NEXTEST_@}" "${!CARGO_PROFILE_@}" RUSTFLAGS CARGO_ENCODED_RUSTFLAGS CARGO_BUILD_RUSTFLAGS \
            RUSTC CARGO_BUILD_RUSTC RUSTC_WRAPPER CARGO_BUILD_RUSTC_WRAPPER RUSTC_WORKSPACE_WRAPPER \
            CARGO_BUILD_RUSTC_WORKSPACE_WRAPPER; do
  unset "$name"
done
for name in "${!CARGO_TARGET_@}"; do
  case "$name" in *_RUNNER|*_RUSTFLAGS) unset "$name" ;; esac
done
# And the OpenTofu settings that add arguments to every command (TF_CLI_ARGS, TF_CLI_ARGS_test: a `-filter` would leave
# test files out of a tofu step) or read another configuration (TF_CLI_CONFIG_FILE, which can point providers
# elsewhere).
for name in "${!TF_CLI_ARGS@}" TF_CLI_CONFIG_FILE TOFU_CLI_CONFIG_FILE; do
  unset "$name"
done
# Each step, and any uv it starts, takes the same Python: 3.15, the one that uv installs itself, never the system's
# own. Without this setting, uv would take a managed Python already installed, or else the system one: a step would
# depend on what another step installed before it. On the platform, at the quick tier, the server scripts suite would
# run under the system Python 3.13, with COLUMNS=80 in its environment, and `ps` would cut command lines at 80 columns.
PYTHON_VERSION=3.15
export UV_PYTHON="$PYTHON_VERSION" UV_PYTHON_PREFERENCE=only-managed
unset COLUMNS LINES
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SELF="$ROOT/scripts/verify.sh"
SERVER="$ROOT/extensions/sparql/server"
CONFORMANCE="$ROOT/extensions/sparql/w3c-conformance"

fail() {
  echo "verify: $*" >&2
  exit 1
}

usage() {
  sed -n '2,26p' "$SELF" | sed 's/^# \{0,1\}//' >&2
  exit 2
}

# --- arguments ----------------------------------------------------------------------------------------------------
level="${1:-}"
case "$level" in
  quick|full) shift ;;
  _conformance_build) level=internal_conformance_build; shift ;;
  _coverage) level=internal_coverage; shift ;;
  *) usage ;;
esac
only="" from="" group="" list=0 list_groups=0 partial_ok=0
while [ $# -gt 0 ]; do
  case "$1" in
    --step) [ $# -ge 2 ] || usage; only="$2"; shift 2 ;;
    --from) [ $# -ge 2 ] || usage; from="$2"; shift 2 ;;
    --group) [ $# -ge 2 ] || usage; group="$2"; shift 2 ;;
    --list) list=1; shift ;;
    --groups) list_groups=1; shift ;;
    --accept-partial) partial_ok=1; shift ;;
    *) echo "verify: unknown option '$1'" >&2; usage ;;
  esac
done
if [ -n "$only" ] && [ -n "$from" ]; then fail "--step cannot be combined with --from"; fi
if [ -n "$group" ] && [ -n "$only$from" ]; then fail "--group cannot be combined with --step or --from: a group runs whole"; fi
# The continuous integration groups, in order: one job per group, each on its own machine, in parallel. Each
# step is in exactly one group (the fifth field of `step`, below), and these groups exist only here.
CI_GROUPS=(greycat tools tools-store bridge bridge-stack bridge-debug deploy other)
if [ -n "$group" ] && [[ " ${CI_GROUPS[*]} " != *" $group "* ]]; then
  echo "verify: unknown group '$group'. Groups: ${CI_GROUPS[*]}" >&2
  exit 2
fi
if [ "$partial_ok" = 1 ] && [ -z "$only$from${VERIFY_PLAN:-}" ]; then fail "--accept-partial can only be combined with --step, --from or VERIFY_PLAN"; fi

# --- the GCL project of the conformance suite -------------------------------------------------------------------------
# extensions/sparql/w3c-conformance/project.gcl includes ../server/src. The exposed functions carry permissions that it
# must declare as well: without this step, a missing one would stop it from building without any warning. It is
# built here in a copy, with the GreyCat of extensions/sparql/server: nothing is written to the repository.
conformance_build() {
  if [ ! -x "$SERVER/bin/greycat" ]; then
    echo "verify.sh: GreyCat is not installed in extensions/sparql/server (bin/greycat is missing): run scripts/link_launcher.sh extensions/sparql/server, then ./scripts/install_greycat.sh from extensions/sparql/server, then run this again" >&2
    return 1
  fi
  # global, not local: the exit trap reads it once the function has returned
  copy="$(mktemp -d "${TMPDIR:-/tmp}/verify-conformance.XXXXXXXX")"
  trap '/bin/rm -rf "$copy"' EXIT
  mkdir -p "$copy/server" "$copy/w3c-conformance"
  ln -s "$SERVER/src" "$copy/server/src"
  ln -s "$SERVER/lib" "$copy/w3c-conformance/lib"
  cp "$CONFORMANCE/project.gcl" "$copy/w3c-conformance/"
  cd "$copy/w3c-conformance"
  "$SERVER/bin/greycat" build
}
if [ "$level" = internal_conformance_build ]; then conformance_build; exit $?; fi

# --- the steps ------------------------------------------------------------------------------------------------------
# step NAME KIND FOLDER COMMAND [GROUP [TESTS]]: one step. The group is one of CI_GROUPS, `other` without it. The kind
# says how to read its output:
#   pytest, cargo, greycat, tofu: the number of tests passed, failed and skipped (tofu: the runs of `tofu test`);
#   conformance:PASSED[:TOTAL]  : the final line of the W3C conformance suite, which must give exactly these numbers;
#   build                       : no tests, only the exit code;
#   lint                        : a check of the sources, no tests, only the exit code, under its own timeout
#                                 (LINT_TIMEOUT_SECONDS).
# The folder is relative to the root of the repository; the command is passed to bash, from this folder.
# TESTS lists what the step runs, relative to its folder, separated by spaces. For a pytest step: `FILE`, a test file;
# `DIR/`, a folder, which stands for every test file pytest collects under it (test_*.py, *_test.py, at any depth);
# `!FILE` to leave a file out. No pattern: the declaration means what pytest runs. The command of a pytest step is
# written without them: `step` adds them at its end, `!FILE` as `--ignore=FILE`, so that pytest receives the declaration
# and nothing else. For cargo, greycat and tofu, a file name or a pattern (`*` also crosses folders), or `rerun-of:STEP`
# for a step that runs the tests of another step again on purpose. The coverage step checks that each test file of the
# repository is run by exactly one step (see `coverage`); `written` keeps the command as written, for that check.
names=() kinds=() dirs=() commands=() written=() groups=() tests=()
step() {
  local command="$4" entry
  local -a entries
  if [ "$2" = pytest ]; then
    read -ra entries <<< "${6:-}"
    for entry in ${entries[@]+"${entries[@]}"}; do
      case "$entry" in
        '!'*) command="$command --ignore=${entry#!}" ;;
        *) command="$command $entry" ;;
      esac
    done
  fi
  names+=("$1") kinds+=("$2") dirs+=("$3") commands+=("$command") written+=("$4") groups+=("${5:-other}") tests+=("${6:-}")
}
pyoxigraph_version() {
  # a single source for the Oxigraph version of the tools: extensions/sparql/tools/pyproject.toml, that of the
  # automation application
  local version
  version="$(sed -n -E 's/.*"pyoxigraph==([0-9.]+)".*/\1/p' "$ROOT/extensions/sparql/tools/pyproject.toml")"
  [ -n "$version" ] || fail "the pyoxigraph version cannot be read from extensions/sparql/tools/pyproject.toml (\"pyoxigraph==…\")"
  echo "$version"
}
# The four integration files of the bridge, run on their own before the tools steps, which leave them out.
# The long suites run in parallel (pytest-xdist), VERIFY_PROCESSES processes. A failing test is never run
# again. No step runs in -q: pytest then writes how many tests it collected ("collected 812 items" in
# series, "6 workers [812 items]" in parallel), and the script checks that each one reported a result (`count_items`).
# In -q, pytest does not write this number: a test that ends the session (`pytest.exit`, code 0) would skip the suite,
# and the step would be reported as passed.
# The Python packages of the steps, at pinned versions.
# uv checks no hash for a package passed by --with (uv 0.13.9 included, even through --with-requirements
# with --hash): only the packages of a uv.lock are checked. The steps in extensions/sparql/tools therefore take those of
# the automation application through `uv run --locked` (pyproject.toml and uv.lock of the folder, with hashes);
# the test tools below have a pinned version, without a hash. The verification platform holds no secret.
PYTEST="pytest==9.2.0"
XDIST="pytest-xdist==3.8.0"
BOTO3="boto3==1.44.9"
RDFLIB="rdflib==7.6.0"
PYYAML="pyyaml==6.0.4"
TIMEOUT="pytest-timeout==2.4.0"
# The commands of the cargo, greycat and tofu steps, the only ones that the coverage check accepts for their kind: any
# other word (a test name, --test, -E, --partition, --run-ignored, --config-file, `-- --skip`, a GCL module, a tofu
# -filter) could leave out tests of the files they declare.
BRIDGE_TESTS="cargo nextest run --release"
BRIDGE_DEBUG_TESTS="cargo nextest run --profile debug"
# A tofu step checks the format of the folder and its subfolders, initialises it without a backend (the providers are
# downloaded, nothing else is read), validates it, then runs every .tftest.hcl of the folder and of its tests/: the
# providers are simulated there, and no run reaches Clever Cloud. The Clever Cloud provider looks for a keyring over
# D-Bus: without a session bus, D-Bus would start one (dbus-launch) that outlives the step. An address that leads
# nowhere makes the lookup fail at once, with no daemon left behind.
TOFU_TESTS="export DBUS_SESSION_BUS_ADDRESS=unix:path=/nonexistent/verify-no-session-bus && tofu fmt -check -recursive -no-color && tofu init -backend=false -input=false -no-color > /dev/null && tofu validate -no-color && tofu test -no-color"
# Fail fast in each pytest suite: stop at the first failing test (-x, in series as under pytest-xdist), and a
# timeout of 30 s per test, fixtures included (pytest-timeout): a test that waits for ever fails at 30 s, with the stack
# of the place where it was waiting. A test that needs more carries `@pytest.mark.timeout(N)`, with the reason written
# next to it. Tests over 10 s are named in the output (--durations), to show the margin left before the timeout.
PYTEST_OPTIONS="-rfEs -x --timeout=30 --durations=0 --durations-min=10"
# A few integration tests skip themselves when the machine is too fast or too slow for the case they build (a slice
# that must still run when a hold is taken over, a heartbeat that must fall during a slice). Their reason starts with
# "timing:". A fault that stops the case from happening would read as a busy machine: past TIMING_SKIPS_MAX such
# skips in one verification, all steps together, the step that reaches the bound fails. No test skips on the platform's
# runners (16 cores); 2 leaves room for a busy workstation.
TIMING_SKIPS_MAX=2
timing_skips=0
# The timeout of the greycat step, in seconds (VERIFY_GREYCAT_TIMEOUT_SECONDS for the tests of this script): GreyCat
# has no timeout per test. On GreyCat 8.4.666, the step takes about a minute with the modules in parallel on the
# platform (16 cores), and several minutes with VERIFY_PROCESSES=1, where the modules run one after another: 20 minutes
# covers both, and a module that hangs is already stopped at 5 minutes by its own timeout (greycat_test_parallel.sh).
GREYCAT_TIMEOUT_SECONDS="${VERIFY_GREYCAT_TIMEOUT_SECONDS-1200}"
case "$GREYCAT_TIMEOUT_SECONDS" in
  ''|0*|*[!0-9]*) fail "VERIFY_GREYCAT_TIMEOUT_SECONDS must be a whole number of seconds" ;;
esac
# The timeout of a check of the bridge sources (kind lint: cargo fmt --check, cargo clippy), in seconds
# (VERIFY_LINT_TIMEOUT_SECONDS for the tests of this script). clippy checks the whole tree, dependencies included, from
# an empty target folder on the platform. A check that hangs fails at the deadline instead of holding the job for its
# 60 minutes.
LINT_TIMEOUT_SECONDS="${VERIFY_LINT_TIMEOUT_SECONDS-600}"
case "$LINT_TIMEOUT_SECONDS" in
  ''|0*|*[!0-9]*) fail "VERIFY_LINT_TIMEOUT_SECONDS must be a whole number of seconds" ;;
esac
# The timeout of a tofu step, in seconds (VERIFY_TOFU_TIMEOUT_SECONDS for the tests of this script): `tofu test` has no
# timeout per run, and its init downloads providers. The largest suite, deploy/linux, plans about a hundred runs.
TOFU_TIMEOUT_SECONDS="${VERIFY_TOFU_TIMEOUT_SECONDS-600}"
case "$TOFU_TIMEOUT_SECONDS" in
  ''|0*|*[!0-9]*) fail "VERIFY_TOFU_TIMEOUT_SECONDS must be a whole number of seconds" ;;
esac
PROCESSES="${VERIFY_PROCESSES-8}"
case "$PROCESSES" in
  ''|0*|*[!0-9]*) fail "VERIFY_PROCESSES must be a whole number of processes, 1 to run everything in series" ;;
esac
[ "$PROCESSES" -le 64 ] || fail "VERIFY_PROCESSES must be 64 at most"
# The processes of the greycat step: at most 8. On GreyCat 8.4.666, the longest GCL module takes 55 to 110 s on the
# platform (16 cores), and the whole suite several minutes in one `greycat test`, on one core. On the platform, 8
# processes take about as long as the longest module, and 16 gain nothing more. VERIFY_PROCESSES=1 runs the modules one
# after another.
greycat_processes() {
  if [ "$PROCESSES" -lt 8 ]; then echo "$PROCESSES"; else echo 8; fi
}
# The command of the greycat step of the program in folder `$1`: its build hook that writes generated tests, when it has
# one (hooks/generate_tests.sh, the triple store), then every GCL module, $(greycat_processes) at a time, by
# scripts/greycat_test_parallel.sh, reached from the folder.
greycat_tests() {
  local dir="${1#./}" up=""
  dir="${dir%/}"
  if [ -n "$dir" ] && [ "$dir" != . ]; then up="$(echo "$dir/" | sed -E 's#[^/]+/#../#g')"; fi
  if [ -f "$ROOT/$dir/hooks/generate_tests.sh" ]; then printf 'hooks/generate_tests.sh && '; fi
  echo "${up}scripts/greycat_test_parallel.sh $(greycat_processes)"
}
# the pytest options for a suite in parallel, `$1` the distribution of the tests between processes; nothing in series
spread() {
  if [ "$PROCESSES" = 1 ]; then echo "-p no:xdist"; else echo "-n $PROCESSES --dist $1"; fi
}
INTEGRATION="test_integration_writes.py test_integration_tokens.py test_integration_formats.py test_integration_native_timeout.py"
# The tools files of the tools-store step, a group of its own: the longest tests that load, cut and reload the store,
# about half the time of the tools tests. The tools step runs the files of the folder other than INTEGRATION (the
# integration step, group bridge-stack) and TOOLS_STORE, each of these left out by `!FILE`: each file runs in exactly
# one step (checked by the coverage step). A name here that matches no file stops the tools-store step (under
# pytest-xdist, pytest says only that no tests ran, without the name), and the coverage step, group other, names it.
# Each file stays whole in its step, so that its tests keep sharing the GreyCat of their module. On GreyCat 8.4.666 and
# a 16-core Linux x86_64 runner, the module-level tests of test_integration_index_reload.py, one unit of about 2 to 4
# minutes, set the length of the tools-store step.
TOOLS_STORE="test_integration_concurrent_actions.py test_integration_held_graph.py test_integration_index_reload.py test_integration_structures.py"
plan() {
  if [ -n "${VERIFY_PLAN:-}" ]; then
    # A VERIFY_PLAN left over from a test would replace the whole plan silently: it is shown at the top and in the
    # summary.
    echo "test plan: $VERIFY_PLAN (VERIFY_PLAN), instead of the steps of the $level tier" >&2
    # shellcheck disable=SC1090
    source "$VERIFY_PLAN"
    return
  fi
  local pyox parallel tools_rest="./" file verify_scripts conformance_tests in_parallel
  pyox="$(pyoxigraph_version)"
  # The tests of one tools module stay together, in their order (loadscope): many share the GreyCat of the module.
  # The few long tests sit in classes: loadscope makes each class a unit of its own, which may run on another process
  # than the rest of its module, where the GreyCat of the module is started again; two units may also share a process.
  # Each test GreyCat has its own port, storage and server folder (test_integration_loading.py).
  # pytest-xdist 3.8.0 cannot group by mark under pytest 9.2 (--dist loadgroup groups nothing: it renames
  # item._nodeid, which pytest 9 does not read).
  parallel="uv run --locked --with $PYTEST --with $XDIST --with $TIMEOUT pytest $PYTEST_OPTIONS $(spread loadscope)"
  for file in $INTEGRATION $TOOLS_STORE; do tools_rest="$tools_rest !$file"; done
  verify_scripts="scripts/test_verify.py scripts/test_hooks.py scripts/test_walkthrough.py scripts/test_greycat_test_parallel.py scripts/platform/test_platform.py scripts/platform/test_continuous_integration.py scripts/ci/test_security_workflow.py"
  conformance_tests="test_sparql_suite.py test_compare_w3c.py test_run_local.py"
  # from the fastest to the slowest; the optimised bridge binary is built before any suite that starts it
  # The conformance steps stay in series: run_local.sh draws its ports at random and the runs share report files.
  # The test files of a pytest step are added to its command by `step`, from its declaration (sixth field).
  step coverage lint . "scripts/verify.sh _coverage" other
  step guard pytest . "uv run --with $PYTEST --with $TIMEOUT pytest $PYTEST_OPTIONS" other "tests/test_guard.py"
  step links pytest . "uv run --with $PYTEST --with $TIMEOUT pytest $PYTEST_OPTIONS" other "docs/test_links.py"
  # Each test of the verification scripts builds its fake repository in its own tmp_path: they run in parallel. Their
  # temporary folders go under the folder of the run in VERIFY_BASETEMP_DIR (the disk of the job, on the platform), else
  # where pytest puts them by default, under the TMPDIR of the run.
  step verify-scripts pytest . "uv run --with $PYTEST --with $XDIST --with $PYYAML --with $TIMEOUT pytest $PYTEST_OPTIONS $(spread load) \${VERIFY_BASETEMP_DIR:+--basetemp=\"\$VERIFY_BASETEMP_DIR/verify-scripts\"}" other "$verify_scripts"
  # the bridge sources: formatted as cargo fmt writes them, and without any clippy warning (warnings are errors)
  step format lint extensions/sparql/bridge "cargo fmt --check" bridge
  step clippy lint extensions/sparql/bridge "cargo clippy --all-targets -- -D warnings" bridge
  step build build . "(cd extensions/sparql/bridge && cargo build --release) && (cd extensions/sparql/server && bin/greycat build)" bridge
  step conformance-build build . "scripts/verify.sh _conformance_build" bridge
  if [ "$level" = full ]; then
    step sources pytest extensions/sparql/sources "uv run --with $PYTEST --with $BOTO3 --with $RDFLIB --with pyoxigraph==$pyox --with $TIMEOUT pytest $PYTEST_OPTIONS" other "./"
    step conformance-tests pytest extensions/sparql/w3c-conformance "uv run --with $PYTEST --with pyoxigraph==$pyox --with $RDFLIB --with $TIMEOUT pytest $PYTEST_OPTIONS" bridge "$conformance_tests"
    # A group of its own for the integration tests of the bridge and the W3C conformance suite in both architectures,
    # alone then federated, without then with --accounts: the longest suites that start GreyCat and the bridge. The
    # smoke test, which starts them too, stays in the bridge group. The group runs on its own machine, without the
    # build step: its first step builds the optimised bridge, as the tools step does (run_local.sh builds it too).
    step integration pytest extensions/sparql/tools "(cd ../bridge && cargo build --release) && $parallel" bridge-stack "$INTEGRATION"
    step smoke-test pytest . "uv run --with $PYTEST --with $TIMEOUT pytest $PYTEST_OPTIONS" bridge "scripts/test_smoke_test.py"
    step conformance-greycat conformance:1030:1153 extensions/sparql/w3c-conformance "./run_local.sh greycat" bridge-stack
    step conformance-bridge conformance:1009:1153 extensions/sparql/w3c-conformance "./run_local.sh bridge" bridge-stack
    step conformance-greycat-federation conformance:5:7 extensions/sparql/w3c-conformance "./run_local.sh greycat --federation" bridge-stack
    step conformance-bridge-federation conformance:5:7 extensions/sparql/w3c-conformance "./run_local.sh bridge --federation" bridge-stack
    step conformance-greycat-accounts conformance:5:7 extensions/sparql/w3c-conformance "./run_local.sh greycat --federation --accounts" bridge-stack
    step conformance-bridge-accounts conformance:5:7 extensions/sparql/w3c-conformance "./run_local.sh bridge --federation --accounts" bridge-stack
  fi
  # cargo nextest runs the unit tests of src/ and each integration test file of tests/ (its subfolders are helpers)
  step bridge cargo extensions/sparql/bridge "$BRIDGE_TESTS" bridge "tests/*.rs"
  if [ "$level" = full ]; then
    # The same tests again, in the debug build: overflow checks and debug assertions, which the release build leaves
    # out.
    step bridge-debug cargo extensions/sparql/bridge "$BRIDGE_DEBUG_TESTS" bridge-debug "rerun-of:bridge"
  fi
  # Every GCL test module of each program, the ones generated by its build hook included (ignored by git), one
  # `greycat test MODULE` per module, $(greycat_processes) at a time, each in its own server folder
  # (greycat_test_parallel.sh, which checks that each module and each test runs once).
  step greycat greycat extensions/sparql/server "$(greycat_tests extensions/sparql/server)" greycat "src/*_test.gcl"
  step greycat-hello greycat examples/hello "$(greycat_tests examples/hello)" greycat "src/*_test.gcl"
  step greycat-metrics greycat examples/metrics "$(greycat_tests examples/metrics)" greycat "src/*_test.gcl"
  if [ "$level" = full ]; then
    # The local walkthrough of extensions/sparql/docs/deployment.md, run as written in a fresh copy of the repository:
    # it installs GreyCat and builds the bridge there itself. WALKTHROUGH_DOCUMENT runs another document
    # (test_verify.py).
    step walkthrough pytest . "uv run --with $PYTEST --with $TIMEOUT pytest $PYTEST_OPTIONS" greycat "scripts/test_local_walkthrough.py"
  fi
  in_parallel="uv run --with $PYTEST --with $XDIST --with $TIMEOUT pytest $PYTEST_OPTIONS $(spread load)"
  step launcher pytest deploy/launcher "$in_parallel" other "tests/"
  step server pytest extensions/sparql/server "uv run --with $PYTEST --with $TIMEOUT pytest $PYTEST_OPTIONS" other "tests/"
  # The OpenTofu modules and the examples: the tests of their scripts, then `tofu test` with simulated providers, in
  # each root module that has tests; then the tests of tools/metrics-extract. Nothing reaches Clever Cloud.
  step linux pytest deploy/linux "$in_parallel" deploy "tests/"
  step linux-tofu tofu deploy/linux "$TOFU_TESTS" deploy "tests/*.tftest.hcl"
  step linux-standalone-tofu tofu deploy/linux/standalone "$TOFU_TESTS" deploy "tests/*.tftest.hcl"
  step cke pytest deploy/cke "$in_parallel" deploy "tests/"
  step cke-tofu tofu deploy/cke "$TOFU_TESTS" deploy "tests/*.tftest.hcl"
  step cke-standalone-tofu tofu deploy/cke/standalone "$TOFU_TESTS" deploy "tests/*.tftest.hcl"
  step sparql-deploy pytest extensions/sparql/deploy "$in_parallel" deploy "tests/"
  step sparql-deploy-tofu tofu extensions/sparql/deploy "$TOFU_TESTS" deploy "tests/*.tftest.hcl"
  step hello-tofu tofu examples/hello "$TOFU_TESTS" deploy "tests/*.tftest.hcl"
  step metrics-data pytest examples/metrics/data "$in_parallel" deploy "./"
  step metrics-extract pytest tools/metrics-extract "$in_parallel" deploy "./"
  # The loader application of the metrics example takes boto3 from its uv.lock, as it does on the platform.
  step metrics-loader pytest examples/metrics/loader "uv run --locked --with $PYTEST --with $XDIST --with $TIMEOUT pytest $PYTEST_OPTIONS $(spread load)" deploy "tests/"
  step metrics-tofu tofu examples/metrics "$TOFU_TESTS" deploy "tests/*.tftest.hcl"
  # The tests of the SPARQL example take its pinned packages from its uv.lock; compare-oxigraph, a folder inside it,
  # keeps out of that project (--no-project), with boto3 and pyoxigraph, which its scripts read.
  step sparql-example pytest examples/sparql "uv run --locked --with $PYTEST --with $XDIST --with $TIMEOUT pytest $PYTEST_OPTIONS $(spread load)" deploy "tests/ dbpedia/ eurovoc/"
  step sparql-example-tofu tofu examples/sparql "$TOFU_TESTS" deploy "tests/*.tftest.hcl"
  step compare-oxigraph pytest examples/sparql/compare-oxigraph "uv run --no-project --with $PYTEST --with $XDIST --with $TIMEOUT --with $BOTO3 --with pyoxigraph==$pyox pytest $PYTEST_OPTIONS $(spread load)" deploy "tests/"
  step compare-oxigraph-tofu tofu examples/sparql/compare-oxigraph "$TOFU_TESTS" deploy "tests/*.tftest.hcl"
  step compare-oxigraph-examples-tofu tofu examples/sparql/compare-oxigraph/examples "$TOFU_TESTS" deploy "tests/*.tftest.hcl"
  # The settings that each example and standalone root sends to GreyCat by default, read by the launcher's own checks:
  # OpenTofu computes them (tofu console, providers of the roots and modules above), run.sh reads them. In parallel:
  # each test copies the launcher into its tmp_path.
  step default-settings pytest . "$in_parallel" deploy "tests/test_default_settings.py"
  # The steps of the modules that keep a secret for their destroy step, run by OpenTofu with fake secrets: no plan and no
  # apply shows the secret.
  step values-in-plans pytest . "$in_parallel" deploy "tests/test_values_in_plans.py"
  if [ "$level" = full ]; then
    # The tools tests, in two groups, each on its own machine, without the build step. Tools tests that start the
    # optimised bridge binary are skipped when it is missing (bridge_binary.py): both steps build it first, so that a
    # test that starts it, in either step, runs. After the build step, cargo has nothing left to do.
    step tools pytest extensions/sparql/tools "(cd ../bridge && cargo build --release) && $parallel" tools "$tools_rest"
    step tools-store pytest extensions/sparql/tools "(cd ../bridge && cargo build --release) && $parallel" tools-store "$TOOLS_STORE"
  fi
}

# --- coverage of the test files ---------------------------------------------------------------------------------------
# Each test file of the repository is run by exactly one step of the full tier. A test file that no step runs would
# never run, without any warning; a test file run by two steps would run twice. The test files are those that pytest
# collects (test_*.py, *_test.py), the GCL tests (*_test.gcl), the integration tests of a Rust crate (the files
# directly in a tests/ folder) and the OpenTofu tests (*.tftest.hcl), tracked or new, outside .gitignore. Every problem
# is named, then the check fails.
# Run by the coverage step (`scripts/verify.sh _coverage`), on the steps declared by `plan` at the full tier.
# `names_file FILE FOLDER ENTRY`: the declaration ENTRY of a step run from FOLDER names FILE. `DIR/` names every file
# under DIR, at any depth, that pytest collects (test_*.py, *_test.py); a file name and an exclusion `!FILE` are
# compared as they are, the way pytest reads them; a pattern (cargo, greycat) is matched, `*` crossing folders.
names_file() {
  local full="${3#!}" under
  [ "$2" = . ] || full="$2/$full"
  # shellcheck disable=SC2053
  case "$3" in
    '!'*) [ "$1" = "$full" ] ;;
    */)
      under="${full%./}"
      [[ "$1" == "$under"* ]] && case "${1##*/}" in test_*.py|*_test.py) true ;; *) false ;; esac ;;
    *) [[ $1 == $full ]] ;;
  esac
}
coverage() {
  local listed files file i entry problems=() covering count matched full under link links=() setting
  local nextest_settings nextest_problem cargo_problem walked dir name stem
  local command prefix suffix allowed extra basetemp positive toml hooks with package j hits wanted here there
  local -a entries
  # -z: git writes each name as it is, separated by NUL; without it, a name with a non-ASCII character, a quote or a
  # backslash would come between quotes, escaped, and the patterns below would no longer see it as a test file
  listed="$(git -C "$ROOT" ls-files -z --cached --others --exclude-standard | tr '\0' '\n')" \
    || fail "coverage: git cannot list the files of $ROOT: the check needs a git repository"
  files="$(printf '%s\n' "$listed" | grep -E '(^|/)test_[^/]*\.py$|(^|/)[^/]*_test\.py$|_test\.gcl$|(^|/)tests/[^/]*\.rs$|\.tftest\.hcl$' | sort -u || true)"
  # pytest never looks into these folders (its norecursedirs): a test file there would never run, whatever the patterns
  while IFS= read -r file; do
    case "/$file" in
      */build/*.py|*/dist/*.py|*/venv/*.py|*/node_modules/*.py|*/CVS/*.py|*/_darcs/*.py|*/\{arch\}/*.py|*/.*/*.py|*.egg/*.py)
        problems+=("$file is in a folder that pytest never collects (build, dist, venv, node_modules, CVS, _darcs, {arch}, *.egg, or a folder whose name starts with a dot): move it") ;;
    esac
  done <<< "$files"
  # A folder `DIR/` stands for the files that pytest collects by default. A setting of the repository that changes
  # which files pytest collects or which it is given would make the count wrong: none is accepted. The check reads the
  # text of the files that pytest 9.2 reads: a configuration file of pytest itself (pytest.toml and .pytest.toml, read
  # first since pytest 9.0, pytest.ini, .pytest.ini) whatever it holds; in pyproject.toml, any `pytest` table or key,
  # dotted, quoted or inline, read without the comments and the string values (a dependency "pytest==…" or ["pytest"]
  # is no key); in tox.ini and setup.cfg, a [pytest] or [tool:pytest] section; in a conftest.py, collect_ignore and
  # any hook of pytest but those the repository uses, none of which changes the files collected. A hook brought in by
  # an import escapes the check.
  toml='^[[:space:]]*\[[^]]*pytest|pytest[[:space:]"'"'"']*([.]|=[^=])'
  hooks='pytest_(runtest_setup|make_parametrize_id|sessionfinish|testnodedown|terminal_summary)'
  while IFS= read -r file; do
    case "${file##*/}" in
      pytest.toml|.pytest.toml|pytest.ini|.pytest.ini|pyproject.toml|tox.ini|setup.cfg|conftest.py) ;;
      *) continue ;;
    esac
    [ -f "$ROOT/$file" ] || continue
    case "${file##*/}" in
      pyproject.toml)
        setting="$(sed -E -e 's/#.*//' -e "s/=[[:space:]]*(\"[^\"]*\"|'[^']*')/= ''/g" "$ROOT/$file" | grep -m 1 -E "$toml" || true)" ;;
      tox.ini|setup.cfg) setting="$(grep -m 1 -E '^[[:space:]]*\[(tool:)?pytest\]' "$ROOT/$file" || true)" ;;
      conftest.py) setting="$({ grep -oE 'collect_ignore[A-Za-z_]*|pytest_[A-Za-z_]+' "$ROOT/$file" || true; } | { grep -vxE "$hooks" || true; } | head -n 1)" ;;
      *) setting="a configuration file of pytest" ;;
    esac
    [ -z "$setting" ] || problems+=("$file changes the files that pytest collects ($setting): the check counts the files that pytest collects by default, remove it")
  done <<< "$listed"
  # The options that every pytest step receives, checked once: they select nothing.
  [[ "$PYTEST_OPTIONS" =~ ^-rfEs\ -x\ --timeout=[0-9]+\ --durations=[0-9]+\ --durations-min=[0-9]+$ ]] \
    || problems+=("PYTEST_OPTIONS is \"$PYTEST_OPTIONS\": it holds -rfEs -x --timeout=N --durations=N --durations-min=N, and nothing that selects tests")
  for extra in "$(spread load)" "$(spread loadscope)"; do
    [[ "$extra" =~ ^(-n\ [0-9]+\ --dist\ (load|loadscope)|-p\ no:xdist)$ ]] \
      || problems+=("spread gives \"$extra\": it gives -n N --dist load|loadscope, or -p no:xdist, and nothing that selects tests")
  done
  # the packages a pytest step may add, each at its pinned version: NAME==VERSION, pyoxigraph at the version of the
  # tools (extensions/sparql/tools/pyproject.toml), the one the plan gives
  with=""
  for package in "$PYTEST" "$XDIST" "$TIMEOUT" "$PYYAML" "$BOTO3" "$RDFLIB" "pyoxigraph==$(pyoxigraph_version)"; do
    [[ "$package" =~ ^[a-z0-9-]+==[0-9]+([.][0-9]+)*$ ]] || problems+=("the pin \"$package\" is not NAME==VERSION: each package of the steps has its exact version")
    with="$with${package//./[.]}|"
  done
  prefix='^(\(cd \.\./bridge && cargo build --release\) && )?uv run( --locked| --no-project)?( --with ('"${with%|}"'))* pytest '
  # A symbolic link under a folder that a pytest step runs, whatever it points to: pytest would collect the tests
  # behind a link to a test file or to a folder a second time, and the check would count the file once. A test file
  # that is a link, whatever the step that runs it (a file declared by name, a GCL module, a Rust test), runs the
  # file behind it, which the check does not see.
  while IFS= read -r file; do
    [ -z "$file" ] || [ ! -L "$ROOT/$file" ] || links+=("$file")
  done <<< "$listed"
  while IFS= read -r file; do
    [ -z "$file" ] || [ ! -L "$ROOT/$file" ] || problems+=("the test file $file is a symbolic link: the check counts the link, not the file behind it, remove the link")
  done <<< "$files"
  # A default-filter of nextest in a crate leaves tests out of every `cargo nextest run` without a word, retries run a
  # failing test again and count it passed ("flaky"), on-timeout can count a test stopped at its timeout as passed,
  # run-extra-args gives the test binaries arguments that can make them run no test (`--list`, `--skip`), and a
  # run-wrapper or list-wrapper script runs or lists them through a command of its own (an empty list runs nothing):
  # each test runs once, to its end. The check reads text, without what follows a `#`, anywhere on a line: a key, a
  # dotted key or a table (`retries =`, `retries.count`, `[profile.default.retries]`), an inline table.
  nextest_settings='(^|[^[:alnum:]_-])["'"'"']?(default-filter|retries|on-timeout|run-extra-args|run-wrapper|list-wrapper)["'"'"']?[[:space:]]*[]=.]'
  nextest_problem="a default-filter would leave tests out of the steps that run it, retries would count a test that failed then passed, on-timeout could count a test stopped at its timeout as passed, run-extra-args, a run-wrapper or a list-wrapper could make a test binary run no test: remove it"
  while IFS= read -r file; do
    case "/$file" in
      */.config/nextest.toml) ;;
      *) continue ;;
    esac
    [ -f "$ROOT/$file" ] || continue
    setting="$(sed 's/#.*//' "$ROOT/$file" | grep -E "$nextest_settings" || true)"
    [ -z "$setting" ] || problems+=("$file holds \`${setting%%$'\n'*}\`: $nextest_problem")
  done <<< "$listed"
  # A cargo configuration in the repository (.cargo/config.toml, .cargo/config) can set flags, a runner or a profile
  # for every cargo step, which the environment no longer can (see the start of this script).
  cargo_problem="is a cargo configuration in the repository: it can change how the cargo steps build and run the tests, remove it"
  while IFS= read -r file; do
    case "/$file" in
      */.cargo/config|*/.cargo/config.toml) problems+=("$file $cargo_problem") ;;
    esac
  done <<< "$listed"
  # git lists neither a file it ignores (.gitignore, .git/info/exclude, the global excludes file) nor what lies behind
  # a link to a folder, and cargo and nextest read both. A cargo step reads a .cargo/config(.toml) in its folder and in
  # every folder above it, and nextest the .config/nextest.toml of the root of the workspace, the crate or a folder
  # above it: those folders, up to the root of the repository, are read on the disk as well, and a .cargo or .config
  # folder there that is a symbolic link is refused.
  walked=" "
  for i in "${!names[@]}"; do
    [ "${kinds[$i]}" = cargo ] || continue
    dir="${dirs[$i]#./}"
    dir="${dir%/}"
    [ "$dir" != . ] || dir=""
    while :; do
      case "$walked" in *" /$dir "*) break ;; esac
      walked+="/$dir "
      stem="${dir:+$dir/}"
      for name in .cargo .config; do
        [ ! -L "$ROOT/$stem$name" ] \
          || problems+=("$stem$name is a symbolic link: cargo or nextest would read the folder behind it, which the check does not see, remove the link")
      done
      for name in .cargo/config .cargo/config.toml; do
        if [ -e "$ROOT/$stem$name" ] && ! grep -qxF "$stem$name" <<< "$listed"; then
          problems+=("$stem$name $cargo_problem")
        fi
      done
      file="${stem}.config/nextest.toml"
      if [ -f "$ROOT/$file" ] && ! grep -qxF "$file" <<< "$listed"; then
        setting="$(sed 's/#.*//' "$ROOT/$file" | grep -E "$nextest_settings" || true)"
        [ -z "$setting" ] || problems+=("$file holds \`${setting%%$'\n'*}\`: $nextest_problem")
      fi
      [ -n "$dir" ] || break
      case "$dir" in */*) dir="${dir%/*}" ;; *) dir="" ;; esac
    done
  done
  # cargo nextest runs every file of a tests/ folder only when Cargo.toml leaves them to it: `autotests`, a [[test]]
  # table, `test = …` or `required-features` would leave a file out or add another one. A file-level #![cfg(…)] in a
  # test file can compile it to nothing. The check reads text, without what follows a `#`, anywhere on a line (a dotted
  # key such as `package.autotests`, an inline table, `[[ test ]]`, `[["test"]]`): a feature or a dependency named test
  # is refused as well, on the safe side.
  while IFS= read -r file; do
    case "/$file" in
      */Cargo.toml) ;;
      *) continue ;;
    esac
    [ -f "$ROOT/$file" ] || continue
    setting="$(sed 's/#.*//' "$ROOT/$file" | grep -E '\[\[[[:space:]]*["'"'"']?test["'"'"']?[[:space:]]*\]\]|(^|[^[:alnum:]_-])["'"'"']?(autotests|test|required-features)["'"'"']?[[:space:]]*=' || true)"
    [ -z "$setting" ] || problems+=("$file holds \`${setting%%$'\n'*}\`: a key named autotests, test or required-features, or a [[test]] table, may choose which tests cargo builds, and the cargo steps count every file of tests/ (a feature or a dependency of that name is refused too): remove it or rename it")
  done <<< "$listed"
  # anywhere on a line, spaces allowed (`#! [cfg(x)]`, `# ![cfg(x)]`, a second attribute after another), comments and
  # strings included, on the safe side
  while IFS= read -r file; do
    case "$file" in
      *.rs) ;;
      *) continue ;;
    esac
    [ -f "$ROOT/$file" ] || continue
    setting="$(grep -E '#[[:space:]]*![[:space:]]*\[[[:space:]]*cfg[[:space:](]' "$ROOT/$file" || true)"
    [ -z "$setting" ] || problems+=("$file is compiled only under a condition (${setting%%$'\n'*}): its tests may not run, remove it")
  done <<< "$files"
  # the declarations of each step: a step that reads test results declares the files it runs
  for i in "${!names[@]}"; do
    read -ra entries <<< "${tests[$i]}"
    positive=0
    for entry in ${entries[@]+"${entries[@]}"}; do
      case "$entry" in
        rerun-of:*)
          if [ "${kinds[$i]}" = pytest ]; then
            problems+=("step ${names[$i]} declares $entry: a pytest step declares the files and folders it runs, never the tests of another step")
            continue
          fi
          positive=$(( positive + 1 ))
          [[ " ${names[*]} " == *" ${entry#rerun-of:} "* ]] || problems+=("step ${names[$i]} reruns the tests of ${entry#rerun-of:}, which is not a step of the full tier")
          continue ;;
        '!'*)
          [[ " ${tests[$i]} " != *" ${entry#!} "* ]] || problems+=("step ${names[$i]} declares ${entry#!} and $entry: a file is run or left out, not both") ;;
        *) positive=$(( positive + 1 )) ;;
      esac
      if [ "${kinds[$i]}" = pytest ] && [[ "${entry#!}" == *[*?[]* ]]; then
        problems+=("step ${names[$i]} declares $entry: a pytest step declares files and folders (DIR/), without a pattern")
        continue
      fi
      if [ "${kinds[$i]}" = pytest ] && [[ "$entry" == [!!]*/ ]]; then
        full="$entry"
        [ "${dirs[$i]}" = . ] || full="${dirs[$i]}/$full"
        under="${full%./}"
        for link in ${links[@]+"${links[@]}"}; do
          [[ "$link" != "$under"* ]] || problems+=("step ${names[$i]} runs $entry, which holds the symbolic link $link: pytest would run the tests behind it a second time, remove the link")
        done
      fi
      matched=0
      while IFS= read -r file; do
        if [ -n "$file" ] && names_file "$file" "${dirs[$i]}" "$entry"; then matched=1; break; fi
      done <<< "$files"
      [ "$matched" = 1 ] || problems+=("step ${names[$i]} declares $entry, which matches no test file of the repository")
    done
    case "${kinds[$i]}" in
      pytest|cargo|greycat|tofu)
        [ "$positive" -gt 0 ] || problems+=("step ${names[$i]} runs tests but declares no test file (sixth field of \`step\`)") ;;
    esac
    # The command of a cargo, greycat or tofu step is exactly the one the plan writes for its kind: nextest runs every
    # test of the crate, greycat_test_parallel.sh every module of the folder, `tofu test` every test file of the root
    # module, so the files declared are the files run.
    case "${kinds[$i]}" in
      cargo)
        [ "${written[$i]}" = "$BRIDGE_TESTS" ] || [ "${written[$i]}" = "$BRIDGE_DEBUG_TESTS" ] \
          || problems+=("step ${names[$i]} writes \"${written[$i]}\": a cargo step runs exactly \`$BRIDGE_TESTS\` or \`$BRIDGE_DEBUG_TESTS\`, any other word could leave out tests of the files it declares") ;;
      greycat)
        [ "${written[$i]}" = "$(greycat_tests "${dirs[$i]}")" ] \
          || problems+=("step ${names[$i]} writes \"${written[$i]}\": a greycat step runs exactly \`$(greycat_tests "${dirs[$i]}")\`, any other word could leave out tests of the files it declares") ;;
      tofu)
        [ "${written[$i]}" = "$TOFU_TESTS" ] \
          || problems+=("step ${names[$i]} writes \"${written[$i]}\": a tofu step runs exactly \`$TOFU_TESTS\`, any other word could leave out tests of the files it declares") ;;
    esac
    # One cargo step per crate and one greycat step per folder, a folder and its subfolders counting as one: each step
    # runs all the tests of its folder, so a second one would run them again, or split a declaration that does not
    # split the tests. The only exception is a cargo step that reruns the other on purpose, in the other build
    # (`rerun-of:`, the debug build).
    case "${kinds[$i]}" in
      cargo|greycat|tofu)
        here="$(cd "$ROOT/${dirs[$i]}" 2> /dev/null && pwd -P)" || here="$(cd "$ROOT" && pwd -P)/${dirs[$i]#./}"
        here="${here%/}"
        for j in "${!names[@]}"; do
          [ "$j" -gt "$i" ] && [ "${kinds[$j]}" = "${kinds[$i]}" ] || continue
          there="$(cd "$ROOT/${dirs[$j]}" 2> /dev/null && pwd -P)" || there="$(cd "$ROOT" && pwd -P)/${dirs[$j]#./}"
          there="${there%/}"
          # a root module of OpenTofu runs only its own tests: another one in a subfolder is another step
          if [ "${kinds[$i]}" = tofu ]; then
            [ "$here" = "$there" ] || continue
          else
            case "$here/" in
              "$there/"*) ;;
              *) case "$there/" in "$here/"*) ;; *) continue ;; esac ;;
            esac
          fi
          if [ "${written[$i]}" = "${written[$j]}" ] \
             || { [ "${tests[$j]}" != "rerun-of:${names[$i]}" ] && [ "${tests[$i]}" != "rerun-of:${names[$j]}" ]; }; then
            if [ "${kinds[$i]}" = cargo ]; then
              problems+=("steps ${names[$i]} and ${names[$j]} both run the cargo tests of ${dirs[$i]}: one cargo step per crate, besides a rerun of it in the other build (rerun-of:)")
            elif [ "${kinds[$i]}" = tofu ]; then
              problems+=("steps ${names[$i]} and ${names[$j]} both run the OpenTofu tests of ${dirs[$i]}: one tofu step per root module")
            else
              problems+=("steps ${names[$i]} and ${names[$j]} both run the GCL tests of ${dirs[$i]}: one greycat step per folder")
            fi
          fi
        done ;;
    esac
    # `step` gives a pytest step the files of its declaration, at the end of its command: the command must hand them
    # to pytest, and select nothing more. The whole command is the one the plan writes, and nothing else:
    #   [(cd ../bridge && cargo build --release) && ] uv run [--locked | --no-project] [--with PACKAGE]... pytest
    # then $PYTEST_OPTIONS, then $(spread …), then the --basetemp of the step in VERIFY_BASETEMP_DIR; PACKAGE is one of
    # the pinned packages above, $PYTEST always among them. Any other word could select tests or leave some out (-k,
    # -m, --deselect, --ignore, -o python_files=…, --lf, --sw, @args, a file or a folder, PYTEST_ADDOPTS=…, `cd` into a
    # subfolder, a plugin),
    # count a file twice (--keep-duplicates), run a test file outside pytest, or hand the files to another command
    # (`;`, `|`, `&`, `#`, a new line). A plugin among the locked dependencies of a project (uv run --locked) is not
    # seen.
    [ "${kinds[$i]}" = pytest ] || continue
    command="${written[$i]}"
    allowed=0
    if [[ "$command" =~ $prefix ]]; then
      suffix="${command:${#BASH_REMATCH[0]}}"
      basetemp=" \${VERIFY_BASETEMP_DIR:+--basetemp=\"\$VERIFY_BASETEMP_DIR/${names[$i]}\"}"
      # the pytest that runs is the pinned one: a bare `uv run pytest` takes whatever pytest is at hand
      if [[ "${command:0:${#BASH_REMATCH[0]}}" == *" --with $PYTEST "* ]]; then
        for extra in "" " $(spread load)" " $(spread loadscope)" " $(spread load)$basetemp"; do
          [ "$suffix" != "$PYTEST_OPTIONS$extra" ] || allowed=1
        done
      fi
    fi
    [ "$allowed" = 1 ] || problems+=("step ${names[$i]} writes a command that is not uv run [--locked] --with $PYTEST [--with PACKAGE]... pytest \$PYTEST_OPTIONS [\$(spread …)] [its --basetemp], PACKAGE a pinned package: \`step\` adds the declared files at its end, and the command selects nothing more")
  done
  # each test file, and the steps that run it
  while IFS= read -r file; do
    [ -n "$file" ] || continue
    covering="" count=0
    for i in "${!names[@]}"; do
      read -ra entries <<< "${tests[$i]}"
      matched=0 hits=0
      for entry in ${entries[@]+"${entries[@]}"}; do
        case "$entry" in rerun-of:*) continue ;; esac
        names_file "$file" "${dirs[$i]}" "$entry" || continue
        if [ "$entry" != "${entry#!}" ]; then matched=0; break; fi
        matched=1 hits=$(( hits + 1 ))
      done
      [ "$matched" = 0 ] || [ "$hits" = 1 ] || problems+=("step ${names[$i]} declares $file $hits times: declare each file once")
      # each kind of test file is run by its own kind of step: its command runs it, and only it
      case "$file" in
        *.py) wanted=pytest ;;
        *_test.gcl) wanted=greycat ;;
        *.tftest.hcl) wanted=tofu ;;
        *) wanted=cargo ;;
      esac
      [ "$matched" = 0 ] || [ "${kinds[$i]}" = "$wanted" ] \
        || problems+=("step ${names[$i]} (${kinds[$i]}) declares $file, which only a $wanted step runs")
      if [ "$matched" = 1 ]; then covering="$covering ${names[$i]}"; count=$(( count + 1 )); fi
    done
    if [ "$count" = 0 ]; then
      problems+=("$file is run by no step of the full tier: declare it in the test files of a step")
    elif [ "$count" -gt 1 ]; then
      problems+=("$file is run by $count steps ($covering ): it would run $count times")
    fi
  done <<< "$files"
  if [ "${#problems[@]}" -gt 0 ]; then
    printf 'verify: coverage: %s\n' "${problems[@]}" >&2
    fail "coverage of the test files: ${#problems[@]} problem(s), named above"
  fi
  echo "coverage: $(printf '%s\n' "$files" | grep -c .) test files, each run by exactly one step of the full tier"
}
if [ "$level" = internal_coverage ]; then level=full; plan; coverage; exit 0; fi

plan
total=${#names[@]}
[ "$total" -gt 0 ] || fail "no step in the $level tier"
for i in "${!names[@]}"; do
  [[ " ${CI_GROUPS[*]} " == *" ${groups[$i]} "* ]] || fail "step ${names[$i]} is in group '${groups[$i]}', which is not in CI_GROUPS (${CI_GROUPS[*]})"
done
# the groups of the tier that have steps, in the order of CI_GROUPS
level_groups=()
for g in "${CI_GROUPS[@]}"; do
  if [[ " ${groups[*]} " == *" $g "* ]]; then level_groups+=("$g"); fi
done
if [ "$list_groups" = 1 ]; then
  for g in "${level_groups[@]}"; do
    line="$g"
    for i in "${!names[@]}"; do [ "${groups[$i]}" != "$g" ] || line="$line ${names[$i]}"; done
    echo "$line"
  done
  exit 0
fi
if [ -n "$group" ] && [[ " ${level_groups[*]} " != *" $group "* ]]; then
  echo "verify: group $group has no step at the $level tier. Groups of the tier: ${level_groups[*]}" >&2
  exit 2
fi

if [ "$list" = 1 ]; then
  for i in "${!names[@]}"; do
    [ -z "$group" ] || [ "${groups[$i]}" = "$group" ] || continue
    printf '%-26s (cd %s && %s)\n' "${names[$i]}" "${dirs[$i]}" "${commands[$i]}"
  done
  exit 0
fi

# the step of --step or --from must exist: a misspelt name does not silently run zero steps
index_of() {
  local i
  for i in "${!names[@]}"; do
    if [ "${names[$i]}" = "$1" ]; then echo "$i"; return 0; fi
  done
  echo "verify: no step '$1' at the $level tier. Steps: ${names[*]}" >&2
  exit 2
}
first=0 last=$(( total - 1 ))
if [ -n "$only" ]; then first="$(index_of "$only")"; last="$first"; fi
if [ -n "$from" ]; then first="$(index_of "$from")"; fi
# the steps run here, in the order of the tier: those of the group, or from first to last
selected=()
for i in $(seq "$first" "$last"); do
  [ -z "$group" ] || [ "${groups[$i]}" = "$group" ] || continue
  selected+=("$i")
done

# --- prerequisites --------------------------------------------------------------------------------------------------
needs_conformance=0 needs_tofu=0
# The pytest steps whose tests run tofu themselves: deploy/cke/tests/test_upgrade.py, tests/test_default_settings.py,
# tests/test_values_in_plans.py.
tofu_pytest_steps=" cke default-settings values-in-plans "
# The folders of the programs whose GreyCat the steps use: the triple store (the builds, the integration tests, the
# smoke test, the conformance suite), and that of each greycat step.
programs=("extensions/sparql/server")
for i in "${selected[@]}"; do
  case "${kinds[$i]}" in
    conformance:*) needs_conformance=1 ;;
    tofu) needs_tofu=1 ;;
    pytest) [[ "$tofu_pytest_steps" != *" ${names[$i]} "* ]] || needs_tofu=1 ;;
    # a greycat step on a folder without project.gcl has no GreyCat of its own to check (the test plans of
    # test_verify.py)
    greycat) [ ! -f "$ROOT/${dirs[$i]}/project.gcl" ] || [[ " ${programs[*]} " == *" ${dirs[$i]} "* ]] || programs+=("${dirs[$i]}") ;;
  esac
done

free_gib() {
  df -Pk "$ROOT" | awk 'NR == 2 { printf "%d", $4 / 1048576 }'
}
disk() {
  local want="${VERIFY_FREE_DISK_GIB:-8}" have
  have="$(free_gib)"
  if [ "$have" -lt "$want" ]; then
    fail "$have GiB free on the disk of the repository, $want needed: free some space (an old cargo target/, for example), then run again"
  fi
}
# a.b.c at least x.y.z, number by number
at_least() {
  awk -v have="$1" -v want="$2" 'BEGIN {
    n = split(have, h, "."); m = split(want, w, ".");
    for (i = 1; i <= 3; i++) { a = (i <= n) ? h[i] + 0 : 0; b = (i <= m) ? w[i] + 0 : 0;
      if (a > b) exit 0; if (a < b) exit 1 }
    exit 0 }'
}
prerequisites() {
  local tool wanted rustc_version std installed program left
  # timeout and ps: the greycat step gives each GCL module its own timeout, and stops the modules still running after a
  # failure (greycat_test_parallel.sh)
  for tool in cargo rustc uv curl gitleaks timeout ps; do
    command -v "$tool" > /dev/null || fail "$tool not found (PATH: $PATH). Install it, or run from a terminal where it is available, then run again."
  done
  # the bridge tests run through cargo-nextest: a timeout per test and a stop at the first failure
  # (docs/verification.md)
  command -v cargo-nextest > /dev/null || fail "cargo-nextest not found (PATH: $PATH). Install it (brew install cargo-nextest, or cargo install cargo-nextest --locked), then run again."
  # the format and clippy steps of the bridge: without the component, cargo would fail only at the format or clippy step
  cargo fmt --version > /dev/null 2>&1 || fail "cargo fmt does not run (rustfmt missing). Install it (rustup component add rustfmt), then run again."
  cargo clippy --version > /dev/null 2>&1 || fail "cargo clippy does not run (clippy missing). Install it (rustup component add clippy), then run again."
  # the processes left by a step are found through /proc (Linux) or lsof (macOS): see `left_behind`
  [ -r /proc/self/environ ] || command -v lsof > /dev/null || fail "neither /proc nor lsof: the processes left by a step would go unseen. Install lsof, then run again."
  # Without a readable Cargo.toml, the assignment below would fail under pipefail: exit code 1, with no message.
  [ -r "$ROOT/extensions/sparql/bridge/Cargo.toml" ] || fail "extensions/sparql/bridge/Cargo.toml cannot be read: the repository is incomplete. Restore it (git checkout -- extensions/sparql/bridge/Cargo.toml), then run again"
  wanted="$(sed -n -E 's/^rust-version *= *"([0-9.]+)".*/\1/p' "$ROOT/extensions/sparql/bridge/Cargo.toml" | head -n 1 || true)"
  if [ -n "$wanted" ]; then
    rustc_version="$(rustc --version | awk '{ print $2 }')"
    at_least "$rustc_version" "$wanted" || fail "rustc $rustc_version, the bridge needs at least $wanted (rust-version in Cargo.toml): rustup update"
  fi
  # tofu runs the tofu steps, and python3 the external data sources of the modules (deploy/linux/scripts/stack.py)
  if [ "$needs_tofu" = 1 ]; then
    for tool in tofu python3; do
      command -v "$tool" > /dev/null || fail "$tool not found (PATH: $PATH): the tofu steps need it. Install it, then run again."
    done
  fi
  for program in "${programs[@]}"; do
    [ -x "$ROOT/$program/bin/greycat" ] || fail "GreyCat is not installed in $program/bin. From the root: scripts/link_launcher.sh $program, then in $program: ./scripts/install_greycat.sh (on a Mac: GREYCAT_ARCH=arm64-apple ./scripts/install_greycat.sh)"
    # the installed version is the one that project.gcl asks for, without repeating it here
    std="$(sed -n -E 's/^@library\("std", "([^"]+)"\);.*/\1/p' "$ROOT/$program/project.gcl" | head -n 1)"
    installed="$(sed -n 's/^std=//p' "$ROOT/$program/lib/installed" 2>/dev/null || true)"
    if [ -z "$std" ] || [ "$std" != "$installed" ]; then
      fail "$program: project.gcl asks for GreyCat '$std', lib/installed says '$installed'. Reinstall, in $program: ./scripts/install_greycat.sh (on a Mac: GREYCAT_ARCH=arm64-apple ./scripts/install_greycat.sh)"
    fi
  done
  disk
  if [ "$needs_conformance" = 1 ] && [ ! -d "$CONFORMANCE/data/rdf-tests/sparql" ]; then
    fail "the W3C suites are missing from extensions/sparql/w3c-conformance/data/rdf-tests: run extensions/sparql/w3c-conformance/fetch_suites.sh, or link to a copy"
  fi
  # A gcdata or a files folder already there belongs to a GreyCat that may be running in this folder: the verification
  # would remove them.
  for program in "${programs[@]}"; do
    for left in gcdata files; do
      if [ -e "$ROOT/$program/$left" ] || [ -L "$ROOT/$program/$left" ]; then
        fail "$program/$left already exists: a GreyCat may be running here. Stop it, move or remove gcdata and files, then run again"
      fi
    done
  done
}
prerequisites

# The logs are kept after exit, to be read: their folder is printed at the start and in each failure. A
# template under TMPDIR: on macOS, `mktemp -d` without a template ignores TMPDIR.
LOGS="${VERIFY_LOGS_DIR:-$(mktemp -d "${TMPDIR:-/tmp}/verify-logs.XXXXXXXX")}"
mkdir -p "$LOGS"
# the temporary folder of this run, and its folder inside VERIFY_BASETEMP_DIR (see below), removed on exit
own_tmp="" base_tmp=""

# --- cleanup ----------------------------------------------------------------------------------------------------------
running=""
# the watchdog of the timeout of the current step, kinds greycat and lint (see the loop over the steps)
watchdog=""
# the reports are restored only after a conformance step run here: never those found modified on arrival
conformance_ran=0
reports_dirty() {
  [ -n "$(git -C "$ROOT" status --porcelain -- extensions/sparql/w3c-conformance/reports 2>/dev/null)" ]
}
# The conformance reports written by a step: restored when they differ only by the ports of the local instances (drawn
# at random on each run), otherwise left as they are to be read, and the step fails.
restore_reports() {
  local changed file
  reports_dirty || return 0
  changed=""
  while IFS= read -r file; do
    [ -n "$file" ] || continue
    if [ ! -f "$ROOT/$file" ] || ! git -C "$ROOT" cat-file -e "HEAD:$file" 2>/dev/null; then changed="$changed $file"; continue; fi
    if ! diff -q <(git -C "$ROOT" show "HEAD:$file" | sed -E 's/(127\.0\.0\.1|localhost):[0-9]+/\1:PORT/g') \
                 <(sed -E 's/(127\.0\.0\.1|localhost):[0-9]+/\1:PORT/g' "$ROOT/$file") > /dev/null; then
      changed="$changed $file"
    fi
  done < <(git -C "$ROOT" status --porcelain -- extensions/sparql/w3c-conformance/reports | cut -c4-)
  if [ -n "$changed" ]; then
    echo "verify: the conformance reports changed by more than their ports:$changed" >&2
    echo "verify: read them (git diff -- extensions/sparql/w3c-conformance/reports), then commit them or restore them (git checkout)" >&2
    return 1
  fi
  git -C "$ROOT" checkout -q -- extensions/sparql/w3c-conformance/reports
}
# The process group of a step: its command and everything it started, stopped by their group number. A
# process that outlives the end of its step (a forgotten test server) is stopped too, and the step fails.
stop_group() {
  local group=$1 tries=0
  [ -n "$group" ] || return 0
  kill -0 -- "-$group" 2> /dev/null || return 0
  if [ -n "${2:-}" ]; then echo "verify: $2" >&2; fi
  kill -TERM -- "-$group" 2> /dev/null || true
  while kill -0 -- "-$group" 2> /dev/null && [ "$tries" -lt 30 ]; do sleep 1; tries=$(( tries + 1 )); done
  kill -KILL -- "-$group" 2> /dev/null || true
}
# A process started by a test in a new session (`start_new_session=True`, the way the tests start a
# real GreyCat) changes group: by its group alone, it would be neither seen nor stopped, and the step would pass.
# Each step therefore carries a mark, an environment variable drawn at random (VERIFY_STEP_MARK): a new session
# keeps the environment. `marked MARK` prints the numbers of the user's processes that carry it:
# /proc/PID/environ on Linux; `ps -E` on macOS, which does not show the environment of system programs
# (/bin/sleep), but does show that of GreyCat, python, uv and cargo. The group is still searched as well.
mark=""
# the log of the current step, the temporary folder of this run and its folder inside VERIFY_BASETEMP_DIR (`own_tmp`
# when it is not set), as real paths (see `left_behind`)
step_log=""
own_real=""
base_real=""
# On Linux, each search is a single command for all processes (grep over every environ, find over every
# cwd and every descriptor). One command per process and per descriptor would make 6,000 commands for 100 processes
# of 60 descriptors, several times per step. The file of another user's process cannot be read: grep and
# find report it on their error output, which is closed.
# `proc_numbers`: the process IDs of the /proc/PID/... paths read on the input
proc_numbers() {
  sed -n -E 's#^/proc/([0-9]+)/.*#\1#p'
}
marked() {
  local wanted="VERIFY_STEP_MARK=$1"
  [ -n "$1" ] || return 0
  if [ -r /proc/self/environ ]; then
    { grep -l -z -x -F -- "$wanted" /proc/[0-9]*/environ 2> /dev/null || true; } | proc_numbers
    return 0
  fi
  # The mark sought goes to awk through its environment, not its arguments: `ps` shows the arguments of each
  # process, and awk would have found itself. In its environment, the mark follows "WANTED_MARK=", not a space.
  ps -E -ww -x -U "$(id -u)" -o pid= -o command= 2> /dev/null | WANTED_MARK="$wanted" awk '
    $1 ~ /^[0-9]+$/ { line = $0 " "; if (index(line, " " ENVIRON["WANTED_MARK"] " ")) print $1 }'
}
# The mark goes through the environment, and a test that starts its server with an
# explicit environment (`env={"PATH": …}`) and a new session, the form of the run.sh tests, does not carry it.
# `left_behind` therefore also prints the numbers of the user's processes left by the step through two traces that
# the environment does not erase: their current folder is under one of the temporary folders of this run, or they hold
# the log of the step open (their inherited output). The temporary folders are `own_tmp`, the TMPDIR of the steps,
# where pytest creates the folders of the tests, and `base_tmp`, the folder of this run inside VERIFY_BASETEMP_DIR,
# where the verify-scripts step puts them (`--basetemp`): a fake verification run by one of those tests gives its own
# steps a new environment, without the mark. Never VERIFY_BASETEMP_DIR itself, which may hold anything (/tmp). These
# paths belong to this run alone: no other program of the workstation lives there. /proc on Linux; lsof
# on macOS.
left_behind() {
  local own_glob base_glob log_glob
  [ -n "$own_real" ] && [ -n "$base_real" ] && [ -n "$step_log" ] || return 0
  if [ -r /proc/self/environ ]; then
    # -lname reads a pattern: the pattern characters of the paths are escaped
    own_glob="$(printf '%s' "$own_real" | sed 's/[][*?\\]/\\&/g')"
    base_glob="$(printf '%s' "$base_real" | sed 's/[][*?\\]/\\&/g')"
    log_glob="$(printf '%s' "$step_log" | sed 's/[][*?\\]/\\&/g')"
    {
      find /proc/[0-9]*/cwd -maxdepth 0 \( -lname "$own_glob" -o -lname "$own_glob/*" -o -lname "$base_glob" -o -lname "$base_glob/*" \) 2> /dev/null || true
      find /proc/[0-9]*/fd -mindepth 1 -maxdepth 1 -lname "$log_glob" 2> /dev/null || true
    } | proc_numbers
    return 0
  fi
  lsof -nP -w -u "$(id -u)" -a -d cwd -Fpn 2> /dev/null | awk -v own="$own_real/" -v base="$base_real/" '
    /^p/ { pid = substr($0, 2) } /^n/ { cwd = substr($0, 2) "/"; if (index(cwd, own) == 1 || index(cwd, base) == 1) print pid }'
  lsof -nP -w -t -- "$step_log" 2> /dev/null || true
}
# `strays`: the numbers of the processes left by the current step, outside its group (mark, folder, log)
strays() {
  [ -n "$mark" ] || return 0
  { marked "$mark"; left_behind; } | grep -vx -e "$$" -e '' | sort -un || true
}
# `stop_strays`: stops the processes left by the step by their number, TERM then KILL after 30 s
stop_strays() {
  local pids tries=0
  pids="$(strays)"
  [ -n "$pids" ] || return 0
  # shellcheck disable=SC2086
  kill -TERM $pids 2> /dev/null || true
  while [ -n "$(strays)" ] && [ "$tries" -lt 30 ]; do sleep 1; tries=$(( tries + 1 )); done
  pids="$(strays)"
  # shellcheck disable=SC2086
  if [ -n "$pids" ]; then kill -KILL $pids 2> /dev/null || true; fi
}
cleanup() {
  local code=$?
  trap - EXIT INT TERM HUP
  if [ -n "$watchdog" ]; then kill -TERM "$watchdog" 2> /dev/null || true; fi
  stop_group "$running"
  running=""
  stop_strays
  mark=""
  for program in "${programs[@]}"; do /bin/rm -rf "$ROOT/$program/gcdata" "$ROOT/$program/files"; done
  if [ -n "$own_tmp" ]; then /bin/rm -rf "$own_tmp"; fi
  if [ -n "$base_tmp" ]; then /bin/rm -rf "$base_tmp"; fi
  if [ "$conformance_ran" = 1 ] && ! restore_reports && [ "$code" = 0 ]; then code=1; fi
  exit "$code"
}
trap cleanup EXIT
trap 'echo "verify: interrupted" >&2; exit 130' INT
trap 'echo "verify: stopped" >&2; exit 143' TERM
trap 'exit 129' HUP
# Each run has its own temporary folder: the steps receive it as TMPDIR, and it is removed on exit.
# Two verifications started at the same time from two working copies would otherwise share the temporary folder of the
# system (the numbered folders of pytest, any fixed-name file of a test): what one writes there, the other
# could read. The logs and the summary of each run are in its own folder, printed at the start.
own_tmp="$(mktemp -d "${TMPDIR:-/tmp}/verify.XXXXXXXX")"
export TMPDIR="$own_tmp"
own_real="$(cd "$own_tmp" && pwd -P)"
# The temporary folders of the verify-scripts tests: a folder of this run alone, made inside VERIFY_BASETEMP_DIR (the
# disk of the job, on the platform), given to the steps as VERIFY_BASETEMP_DIR, and removed on exit.
base_real="$own_real"
if [ -n "$base_parent" ]; then
  base_tmp="$(mktemp -d "$base_parent/verify.XXXXXXXX")"
  base_real="$base_tmp"
  export VERIFY_BASETEMP_DIR="$base_tmp"
fi

# --- reading the outputs ----------------------------------------------------------------------------------------------
# Each reader prints "tests failures skipped", or nothing when the output does not say how many tests ran.
# The last summary line of pytest: "3 failed, 145 passed, 2 skipped in 12.3s", or "no tests ran in 0.1s"
pytest_last_line() {
  grep -E '([0-9]+ (passed|failed|errors?|skipped|deselected)|no tests ran).* in [0-9.]+s' "$1" | tail -n 1 || true
}
# The summary line of cargo-nextest: "Summary [ 75.1s] 411 tests run: 409 passed (2 slow), 1 failed, 1 timed out,
# 3 skipped", or "52/411 tests run: …" after the stop at the first failure.
nextest_summary() {
  grep -E '^ *Summary \[' "$1" | tail -n 1 || true
}
count_pytest() {
  # A deselected test ("2 deselected") counts as a failure: no step of the tier deselects any.
  local line passed failed errors skipped deselected
  line="$(pytest_last_line "$1")"
  [ -n "$line" ] || return 0
  passed="$(echo "$line" | grep -oE '[0-9]+ passed' | grep -oE '[0-9]+' || echo 0)"
  failed="$(echo "$line" | grep -oE '[0-9]+ failed' | grep -oE '[0-9]+' || echo 0)"
  errors="$(echo "$line" | grep -oE '[0-9]+ errors?' | grep -oE '[0-9]+' || echo 0)"
  skipped="$(echo "$line" | grep -oE '[0-9]+ skipped' | grep -oE '[0-9]+' || echo 0)"
  deselected="$(echo "$line" | grep -oE '[0-9]+ deselected' | grep -oE '[0-9]+' || echo 0)"
  echo "$passed $(( failed + errors + deselected )) $skipped"
}
# The number of tests that pytest collected, or nothing when it does not write it (output in -q). In series: "collected
# 812 items", or "collected 812 items / 3 deselected / 809 selected". In parallel, pytest-xdist writes it differently:
# "6 workers [809 items]", selection applied. A pytest-xdist process that dies must not lose tests silently.
count_items() {
  local line
  line="$(grep -E '^[0-9]+ workers \[[0-9]+ items?\]|^collected [0-9]+ items?' "$1" | tail -n 1 || true)"
  [ -n "$line" ] || return 0
  if [[ "$line" =~ ([0-9]+)\ selected ]]; then echo "${BASH_REMATCH[1]}"; return 0; fi
  if [[ "$line" =~ \[([0-9]+)\ items?\] ]]; then echo "${BASH_REMATCH[1]}"; return 0; fi
  if [[ "$line" =~ ^collected\ ([0-9]+) ]]; then echo "${BASH_REMATCH[1]}"; fi
}
# pytest-xdist ran: its start-up line, with or without -q
ran_in_parallel() {
  grep -qE '^bringing up nodes|^created: [0-9]+/[0-9]+ workers|^[0-9]+ workers \[' "$1"
}
count_cargo() {
  # Any test to run that did not pass (failed, over its timeout, not started) counts as a failure; ignored tests
  # (#[ignore]) are skipped.
  nextest_summary "$1" | awk '
    { for (i = 1; i <= NF; i++) {
        if ($(i+1) == "tests" && $(i+2) == "run:") { n = split($i, r, "/"); total = r[n] }
        if ($(i+1) ~ /^passed/) p = $i; if ($(i+1) ~ /^skipped/) s = $i } found = 1 }
    END { if (found && total != "") print p + 0, total - p, s + 0 }'
}
count_greycat() {
  # "tests success: 574, failed: 0, skipped: 0"
  sed -n -E 's/.*tests success: ([0-9]+), failed: ([0-9]+), skipped: ([0-9]+).*/\1 \2 \3/p' "$1" | tail -n 1
}
count_tofu() {
  # the last line of `tofu test`: "Success! 23 passed, 0 failed." or "Failure! 20 passed, 3 failed, 1 skipped."
  local line
  line="$(grep -E '^(Success|Failure)! [0-9]+ passed, [0-9]+ failed' "$1" | tail -n 1 || true)"
  [ -n "$line" ] || return 0
  echo "$(echo "$line" | grep -oE '[0-9]+ passed' | grep -oE '[0-9]+') $(echo "$line" | grep -oE '[0-9]+ failed' | grep -oE '[0-9]+') $(echo "$line" | grep -oE '[0-9]+ skipped' | grep -oE '[0-9]+' || echo 0)"
}
count_conformance() {
  # "greycat-engine: 4 failed, 88 out of scope, 1030 passed, 31 skipped": passed, failed, skipped, total.
  local line passed failed skipped out_of_scope
  line="$(grep -E '^[a-z-]+: .*[0-9]+ passed' "$1" | tail -n 1 || true)"
  [ -n "$line" ] || return 0
  passed="$(echo "$line" | grep -oE '[0-9]+ passed' | grep -oE '[0-9]+' || echo 0)"
  failed="$(echo "$line" | grep -oE '[0-9]+ failed' | grep -oE '[0-9]+' || echo 0)"
  skipped="$(echo "$line" | grep -oE '[0-9]+ skipped' | grep -oE '[0-9]+' || echo 0)"
  out_of_scope="$(echo "$line" | grep -oE '[0-9]+ out of scope' | grep -oE '[0-9]+' || echo 0)"
  echo "$passed $failed $skipped $(( passed + failed + skipped + out_of_scope ))"
}

duration() {
  local s=$1
  if [ "$s" -ge 60 ]; then printf '%d min %02d s' $(( s / 60 )) $(( s % 60 )); else printf '%d s' "$s"; fi
}

# the failure of a step: what is wrong, the command to run it again alone, and the useful end of its output
step_failed() {
  local i=$1 log=$2 why=$3
  {
    echo
    echo "FAILURE of step ${names[$i]}: $why"
    echo "  run the step again alone: scripts/verify.sh $level --step ${names[$i]}"
    echo "  or by hand:               (cd ${dirs[$i]} && ${commands[$i]})"
    echo "  resume from it:           scripts/verify.sh $level --from ${names[$i]}"
    if [ -n "$group" ]; then echo "  run its group again:      scripts/verify.sh $level --group $group"; fi
    echo "  full log: $log"
    echo "  end of the output:"
    # the failure lines first (pytest, cargo, GreyCat), then the last lines
    # A cause may name no "Error": pytest.fail and pytest-timeout write "E   Failed: ...", and pytest-xdist writes
    # "node down:" when a worker dies. Without them, a secondary exception would take the place of the cause.
    # The messages of the repository say "error" in lower case.
    grep -E '^(FAILED|ERROR) |^ *(FAIL|TIMEOUT) \[|^test .* FAILED$|panicked at|^---- .* stdout ----$|failed: [1-9]|^E +Failed: |Timeout \(>|node down: |Error|error' "$log" | tail -n 20 | sed 's/^/    /' || true
    echo "    ..."
    tail -n 30 "$log" | sed 's/^/    /'
  } >&2
  exit 1
}

summary=()
if [ -n "$group" ]; then
  echo "$level verification, group $group: ${#selected[@]} steps of the $total in the tier, logs in $LOGS"
else
  echo "$level verification: steps $(( first + 1 )) to $(( last + 1 )) of $total, logs in $LOGS"
fi
started_all=$(date +%s)
for i in "${selected[@]}"; do
  name="${names[$i]}" kind="${kinds[$i]}" dir="${dirs[$i]}" cmd="${commands[$i]}"
  log="$LOGS/$name.log"
  echo "[$(( i + 1 ))/$total] $name: (cd $dir && $cmd)"
  case "$kind" in build|cargo|lint) disk ;; esac
  if [[ "$kind" == conformance:* ]] && reports_dirty; then
    fail "the conformance reports are modified before step $name: commit them or restore them (git checkout -- extensions/sparql/w3c-conformance/reports), then run again"
  fi
  if [[ "$kind" == conformance:* ]]; then conformance_ran=1; fi
  start=$(date +%s)
  # the step has its own process group (set -m): stopping it reaches the step and everything it started
  # the mark of the step, drawn at random: everything the step starts carries it, even in a new session
  mark="$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')"
  : > "$log"
  step_log="$(cd "$(dirname "$log")" && pwd -P)/$(basename "$log")"
  set -m
  (cd "$ROOT/$dir" && VERIFY_STEP_MARK="$mark" exec bash -o pipefail -c "$cmd") > "$log" 2>&1 < /dev/null &
  running=$!
  set +m
  # GreyCat has no timeout per test: the greycat step has its own (GREYCAT_TIMEOUT_SECONDS), and each module its
  # own inside it (greycat_test_parallel.sh). A check of the
  # bridge sources (kind lint) runs no test, so it has no timeout per test: it has its own (LINT_TIMEOUT_SECONDS).
  # The watchdog checks
  # the step every second: at the deadline, it stops its group, and the step fails with the reason; when the step ends,
  # it leaves on its own. No long sleep: nothing of it outlives its stop by more than a second.
  watchdog="" late="$LOGS/$name.late" limit="" stopped=""
  /bin/rm -f "$late"
  case "$kind" in
    greycat) limit="$GREYCAT_TIMEOUT_SECONDS" stopped="the GreyCat run was stopped" ;;
    lint) limit="$LINT_TIMEOUT_SECONDS" stopped="the check was stopped" ;;
    tofu) limit="$TOFU_TIMEOUT_SECONDS" stopped="tofu was stopped" ;;
  esac
  if [ -n "$limit" ]; then
    (
      end=$(( $(date +%s) + limit ))
      while kill -0 "$running" 2> /dev/null; do
        if [ "$(date +%s)" -ge "$end" ]; then
          : > "$late"
          kill -TERM -- "-$running" 2> /dev/null
          exit 0
        fi
        sleep 1
      done
    ) > /dev/null 2>&1 < /dev/null &
    watchdog=$!
  fi
  code=0
  wait "$running" || code=$?
  if [ -n "$watchdog" ]; then
    kill -TERM "$watchdog" 2> /dev/null || true
    wait "$watchdog" 2> /dev/null || true
    watchdog=""
  fi
  if [ -e "$late" ]; then
    /bin/rm -f "$late"
    stop_group "$running"
    running=""
    stop_strays
    mark=""
    step_failed "$i" "$log" "timeout of $(duration "$limit") exceeded: $stopped"
  fi
  # A process that outlives its step is the fault of a test (a test server, an orphaned child): it is stopped,
  # and the step fails, naming it. One second of grace lets what is already stopping finish. It is
  # searched for in the group of the step, and outside the group (a new session) by the mark, its current folder or the
  # log it holds open (`strays`).
  survivors=""
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    if ! kill -0 -- "-$running" 2> /dev/null && [ -z "$(strays)" ]; then break; fi
    sleep 0.1
  done
  if kill -0 -- "-$running" 2> /dev/null; then
    survivors="$(ps -ax -o pid=,pgid=,command= | awk -v group="$running" '$2 == group { $2 = ""; print }' | cut -c1-200)"
  fi
  others="$(strays)"
  if [ -n "$others" ]; then
    # shellcheck disable=SC2086
    survivors="$survivors${survivors:+$'\n'}$(ps -o pid=,command= -p "$(echo $others | tr ' ' ',')" | cut -c1-200)"
  fi
  stop_group "$running"
  running=""
  stop_strays
  mark=""
  step_log=""
  seconds=$(( $(date +%s) - start ))
  if [ "$kind" = greycat ]; then /bin/rm -rf "$ROOT/$dir/gcdata" "$ROOT/$dir/files"; fi
  if [ "$kind" = build ]; then /bin/rm -rf "$SERVER/gcdata" "$SERVER/files"; fi
  if [ "$code" != 0 ]; then step_failed "$i" "$log" "exit code $code, after $(duration "$seconds")"; fi
  if [ -n "$survivors" ]; then
    echo "processes started by the step and still running at its end (stopped):" >> "$log"
    echo "$survivors" | sed 's/^/  /' >> "$log"
    step_failed "$i" "$log" "processes started by the step outlived it (stopped, listed at the end of the log): a test leaves a process behind"
  fi
  counts=""
  case "$kind" in
    pytest) counts="$(count_pytest "$log")" ;;
    cargo) counts="$(count_cargo "$log")" ;;
    greycat) counts="$(count_greycat "$log")" ;;
    tofu) counts="$(count_tofu "$log")" ;;
    conformance:*) counts="$(count_conformance "$log")" ;;
    build|lint) ;;
    *) fail "unknown step kind '$kind' for $name" ;;
  esac
  detail=""
  if [ "$kind" = lint ]; then
    detail="checked"
  elif [ "$kind" != build ]; then
    [ -n "$counts" ] || step_failed "$i" "$log" "the output does not say how many tests ran"
    read -r passed failed skipped conformance_total <<< "$counts"
    # in the conformance suite, failures are expected (the W3C tests the engine does not pass): only the exact
    # numbers count
    if [[ "$kind" != conformance:* ]] && [ "$failed" != 0 ]; then step_failed "$i" "$log" "$failed failed"; fi
    [ "$passed" -gt 0 ] || step_failed "$i" "$log" "zero tests passed: a suite that runs nothing is a failure"
    # GreyCat tests have no deliberate skip: a skipped one is a test that did not run, as build.sh also rules
    if [ "$kind" = greycat ] && [ "$skipped" != 0 ]; then step_failed "$i" "$log" "$skipped GreyCat tests skipped: every GreyCat test must run"; fi
    if [ "$kind" = pytest ]; then
      items="$(count_items "$log")"
      if [ -z "$items" ] && ran_in_parallel "$log"; then
        step_failed "$i" "$log" "parallel suite without the number of collected tests (run it without -q)"
      fi
      # every pytest suite says how many tests it collected: without this number, nothing proves that none is lost
      [ -n "$items" ] || step_failed "$i" "$log" "the output does not say how many tests pytest collected (\"collected N items\"): run the suite without -q"
      if [ $(( passed + skipped )) != "$items" ]; then
        step_failed "$i" "$log" "$items tests collected, $(( passed + skipped )) reported (passed or skipped)"
      fi
      # pytest writes one line per place, with the number of tests skipped there: "SKIPPED [2] test_x.py:551: timing: …"
      # for a test run on two targets. The numbers are added up, and only a reason that starts with "timing:" counts.
      timing_skips=$(( timing_skips + $(awk '/^SKIPPED \[[0-9]+\] [^ ]+: timing:/ { sub(/^SKIPPED \[/, ""); sub(/\].*/, ""); n += $0 } END { print n + 0 }' "$log") ))
      if [ "$timing_skips" -gt "$TIMING_SKIPS_MAX" ]; then
        step_failed "$i" "$log" "$timing_skips tests skipped for timing reasons in this verification, $TIMING_SKIPS_MAX at most: a regression may stop the case they build from happening (lines SKIPPED … timing: in the log)"
      fi
    fi
    detail="$passed tests"
    if [[ "$kind" == conformance:* ]]; then
      IFS=: read -r _ want want_total <<< "$kind"
      [ "$passed" = "$want" ] || step_failed "$i" "$log" "$passed passed in the conformance suite, $want expected"
      if [ -n "$want_total" ] && [ "$conformance_total" != "$want_total" ]; then
        step_failed "$i" "$log" "$conformance_total tests in the conformance suite, $want_total expected"
      fi
      detail="$passed passed out of $conformance_total"
      if ! restore_reports; then step_failed "$i" "$log" "conformance reports changed by more than their ports"; fi
    elif [ "$skipped" -gt 0 ]; then
      detail="$detail, $skipped skipped"
    fi
  else
    detail="built"
  fi
  echo "  ok: $detail, $(duration "$seconds")"
  # The last line of the test runner, with its own duration: the duration of the step less this one is the time spent
  # before the tests, the build of the step included.
  case "$kind" in
    pytest) echo "    pytest: $(pytest_last_line "$log" | sed -E 's/^=+ //; s/ =+$//')" ;;
    cargo) echo "    nextest: $(nextest_summary "$log" | sed -E 's/^ +//')" ;;
    tofu) echo "    tofu: $(grep -E '^(Success|Failure)! ' "$log" | tail -n 1)" ;;
  esac
  # a skipped test is reported, with the reason: a timing test skipped on a busy machine does not go unnoticed
  if [ "$kind" = pytest ]; then grep -E '^SKIPPED ' "$log" | sed 's/^/    /' || true; fi
  # Tests over 10 s are named, with their duration: the margin they have left before the timeout of 30 s shows in the
  # log of each run (pytest --durations, and the PASS lines of cargo-nextest).
  case "$kind" in
    pytest) grep -E '^[0-9]+\.[0-9]+s (setup|call|teardown) ' "$log" | sed 's/^/    slow: /' || true ;;
    cargo) awk '/^ *(PASS|SLOW) \[ *>? *[0-9.]+s\]/ { t = $0; sub(/^[^[]*\[[ >]*/, "", t); sub(/s\].*/, "", t); if (t + 0 >= 10) { sub(/^ +/, ""); print "    slow: " $0 } }' "$log" || true ;;
  esac
  summary+=("$(printf '%-26s %-30s %s' "$name" "$detail" "$(duration "$seconds")")")
done
# The summary is also written to the log folder of this run: two verifications whose outputs go
# to the same file (two "> same_file" started at the same time overwrite each other) each have their own.
# Under --step or --from, the summary gives the tier and the steps run out of the total: a reduced verification says it
# is partial, never "full verification passed" after a single step. The same under VERIFY_PLAN: a test
# plan is not the tier, so the verification is partial.
# A group is not a reduced verification: all its steps run, and the line gives the group and "N steps of N
# in the group". The tier passes only when each of its groups passes: a continuous integration run executes them
# all, and all its jobs must pass.
passed_steps=${#selected[@]}
steps_word=steps
[ "$passed_steps" != 1 ] || steps_word=step
reduced=""
[ -n "$group" ] || [ "$passed_steps" = "$total" ] || reduced=" (${only:+--step $only}${from:+--from $from})"
partial=0
if { [ -z "$group" ] && [ "$passed_steps" != "$total" ]; } || [ -n "${VERIFY_PLAN:-}" ]; then partial=1; fi
of_group=""
if [ -n "$group" ]; then of_group=", group $group, $passed_steps $steps_word of $passed_steps in the group"; fi
if [ "$partial" = 0 ] && [ -n "$group" ]; then
  headline="$level verification$of_group: passed. The tier, $total steps in ${#level_groups[@]} groups (${level_groups[*]}), passes only when each group passes"
elif [ "$partial" = 0 ]; then
  headline="$level verification passed, $passed_steps $steps_word of $total"
elif [ -n "$group" ]; then
  headline="PARTIAL verification of the $level tier$of_group from the test plan: passed, but the tier did not run in full"
elif [ -n "${VERIFY_PLAN:-}" ]; then
  headline="PARTIAL verification of the $level tier, $passed_steps $steps_word of $total$reduced from the test plan: passed, but the tier did not run in full"
else
  headline="PARTIAL verification of the $level tier, $passed_steps $steps_word of $total$reduced: passed, but the tier did not run in full"
fi
{
  echo
  echo "$headline, in $(duration $(( $(date +%s) - started_all ))):"
  if [ -n "${VERIFY_PLAN:-}" ]; then echo "  (test plan $VERIFY_PLAN, not the steps of the tier)"; fi
  printf '  %s\n' "${summary[@]}"
} | tee "$LOGS/summary.txt"
# A partial verification returns 3, unless --accept-partial, asked for on the workstation for a benchmark, a resumption
# or the tests of this script: with 0, a job that ran it would be green.
if [ "$partial" = 1 ] && [ "$partial_ok" = 0 ]; then
  echo "verify: partial verification, code 3. On the workstation, --accept-partial makes it return 0" >&2
  exit 3
fi
