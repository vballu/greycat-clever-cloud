#!/usr/bin/env bash
# The automation application, which deploys this repository and runs the loading tools of extensions/sparql/tools
# against GreyCat with the automate account.
#
#   extensions/sparql/deploy/clevercloud/automate.sh build   CC_BUILD_COMMAND: installs the locked Python packages of
#                                                            the tools (uv.lock), with the Python of mise.toml
#   extensions/sparql/deploy/clevercloud/automate.sh run     CC_RUN_COMMAND: runs the tasks
#
# run: the tools named in AUTOMATE_TASKS (extensions/sparql/tools/<task>.py, such as load_triples or verify), in order,
# against GreyCat (TARGET_URL, account automate). The sequence stops at the first task that fails. An unknown task
# stops everything before anything runs (code 1), and so does the benchmark task without a benchmark query file.
#
# The benchmark query file of the caller comes in AUTOMATE_BENCHMARK_QUERIES, in base64: it is written to the disk of
# the application, and BENCHMARK_QUERIES_FILE names it for the benchmark tool.
#
# A small HTTP server answers the health check of the platform on its port (8080). Once the tasks are over, failed or
# not, it stays up: the application does not stop. This is the one exception to stopping at the first error, and it is
# deliberate: the platform restarts an application that stops, which would start a loading job again. A failed task is
# in the logs of the application (clever logs), with the line "task <name> failed".
#
# A stop signal (TERM from the platform, INT, HUP) is passed on to the running task, which is waited for until it
# ends: the loader then closes its graph. The next tasks do not start.
set -euo pipefail
cd "$(dirname "$0")/../../../.."
TOOLS=extensions/sparql/tools
# The port on which the platform reaches an application. The tests alone set AUTOMATE_TEST_HEALTH_PORT, and
# AUTOMATE_TEST_HEALTH_BIND (127.0.0.1), so that the health server never listens on their network.
PLATFORM_PORT=8080

die() {
  echo "ERROR: $*" >&2
  exit 1
}

# One instance only: a second one would run a loading job twice.
case "${INSTANCE_NUMBER:-0}" in
  0) ;;
  *) die "INSTANCE_NUMBER is ${INSTANCE_NUMBER}: the automation application runs on one instance only" ;;
esac
command -v uv > /dev/null || die "uv is missing (mise.toml)"
# The Python release of mise.toml, at the root of the repository: Clever Cloud installs it before the build, and uv
# runs the tools with it.
python="$(sed -n 's/^python = "\([0-9.]*\)"$/\1/p' mise.toml 2> /dev/null)" || python=""
[[ "$python" =~ ^3\.[0-9]+(\.[0-9]+)?$ ]] || die "mise.toml names no Python release, as python = \"3.<minor>\""

case "${1:-}" in
  build)
    cd "$TOOLS"
    # uv downloads Python and the packages with a limit on each read only: timeout bounds the whole install.
    exec timeout 1800 uv sync --locked --python "$python"
    ;;
  run) ;;
  *) die "usage: automate.sh build|run" ;;
esac

# AUTOMATE_TASKS: names separated by commas, spaces or line breaks. They are all checked before any task starts.
wanted="${AUTOMATE_TASKS:-}"
wanted="${wanted//[$'\n\r\t']/,}"
IFS=', ' read -r -a tasks <<< "$wanted"
for task in ${tasks[@]+"${tasks[@]}"}; do
  [[ "$task" =~ ^[a-z][a-z0-9_]{0,63}$ ]] || die "task \"$task\": a task is the name of a tool of $TOOLS, such as load_triples. Nothing runs"
  [ -f "$TOOLS/$task.py" ] || die "task $task: $TOOLS/$task.py does not exist. Nothing runs"
  [ "$task" != benchmark ] || [ -n "${AUTOMATE_BENCHMARK_QUERIES:-}" ] || die "task benchmark: no benchmark query file (automate.benchmark_queries_file of the module). Nothing runs"
done
if [ ${#tasks[@]} -eq 0 ]; then
  echo "no task requested (AUTOMATE_TASKS): the automation application waits"
fi

# Local copies go to the disk of the application: /tmp is in memory.
mkdir -p work
export TMPDIR
TMPDIR="$(cd work && pwd)"
if [ -n "${AUTOMATE_BENCHMARK_QUERIES:-}" ]; then
  # Strict decoding: any character outside the base64 alphabet is refused, whatever the base64 command of the system.
  printf '%s' "$AUTOMATE_BENCHMARK_QUERIES" \
    | python3 -c 'import base64, sys; sys.stdout.buffer.write(base64.b64decode(sys.stdin.read(), validate=True))' \
    > "$TMPDIR/benchmark_queries.json" 2> /dev/null \
    || die "AUTOMATE_BENCHMARK_QUERIES is not base64: the module sets it from automate.benchmark_queries_file"
  export BENCHMARK_QUERIES_FILE="$TMPDIR/benchmark_queries.json"
fi
unset AUTOMATE_BENCHMARK_QUERIES

# The health server: an empty folder of its own, served in the background on every address, where the platform
# reaches it.
rm -rf "$TMPDIR/health"
mkdir -p "$TMPDIR/health"
python3 -m http.server "${AUTOMATE_TEST_HEALTH_PORT:-$PLATFORM_PORT}" --bind "${AUTOMATE_TEST_HEALTH_BIND:-0.0.0.0}" \
  --directory "$TMPDIR/health" > /dev/null 2>&1 &
health_pid=$!

cd "$TOOLS"
child=""
stopped=0
# shellcheck disable=SC2329  # called by the traps below
relay() {
  stopped=1
  if [ -n "$child" ]; then kill -"$1" "$child" 2>/dev/null || true; fi
}
# INT is passed on as TERM: a task started in the background ignores INT, and Python keeps it ignored.
trap 'relay TERM' TERM INT
trap 'relay HUP' HUP

for task in ${tasks[@]+"${tasks[@]}"}; do
  echo "task $task on ${TARGET_NAME:-?}"
  uv run --python "$python" --locked python "$task.py" &
  child=$!
  code=0
  wait "$child" || code=$?
  # A passed-on signal interrupts the wait: it goes on until the task really ends, and its code is kept.
  while kill -0 "$child" 2>/dev/null; do
    code=0
    wait "$child" || code=$?
  done
  child=""
  if [ "$code" != 0 ]; then
    echo "task $task failed (code $code): the next tasks do not run" >&2
    break
  fi
  echo "task $task done"
  if [ "$stopped" = 1 ]; then break; fi
done
while [ "$stopped" = 0 ] && kill -0 "$health_pid" 2>/dev/null; do
  wait "$health_pid" || true
done
if [ "$stopped" = 1 ]; then
  echo "stop requested: no task is running any more"
  kill "$health_pid" 2>/dev/null || true
  exit 0
fi
die "the health server stopped by itself"
