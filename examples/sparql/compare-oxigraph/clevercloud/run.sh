#!/usr/bin/env bash
# CC_RUN_COMMAND: serves the Oxigraph store behind the password gate.
#
# 1. With OXIGRAPH_LOADS, load.py loads the datasets from Cellar with the bulk loader of Oxigraph. A file already
#    loaded is never loaded again (journal next to the store). With OXIGRAPH_OPTIMIZE_AFTER_LOAD=1, a load that added
#    files is followed by `oxigraph optimize`.
# 2. Oxigraph serves the store, data/store on the FS Bucket, on OXIGRAPH_LOCAL_ADDRESS (common.sh) only: read-only, or
#    read-write with OXIGRAPH_WRITABLE=1. The start stops when it does not answer within OXIGRAPH_START_SECONDS.
# 3. gate.py listens on PLATFORM_PORT (common.sh), asks for the password of OXIGRAPH_USER and relays to Oxigraph:
#    Oxigraph has no accounts.
#
# Every step stops at the first error, with a non-zero exit code: an FS Bucket that is not mounted on data/, a failed
# load or optimisation, a switch that is neither 1 nor 0, an Oxigraph that does not answer, a gate or an Oxigraph that
# stops. While a long step runs, a placeholder server answers on PLATFORM_PORT for the platform, from an empty
# directory of its own.
set -euo pipefail
# From the module folder, whatever folder the platform starts the run command from: the FS Bucket is mounted on its
# data/ folder (OXIGRAPH_MOUNT, common.sh).
cd "$(dirname "$0")/.."
source clevercloud/common.sh

tools="$OXIGRAPH_TOOLS"
oxigraph="$tools/bin/oxigraph-${OXIGRAPH_VERSION:?OXIGRAPH_VERSION is not set}"
python="$tools/venv/bin/python"
store="$PWD/$OXIGRAPH_MOUNT/store"
: "${OXIGRAPH_PASSWORD:?OXIGRAPH_PASSWORD is not set: the gate would let anyone through}"
seconds="${OXIGRAPH_START_SECONDS:?OXIGRAPH_START_SECONDS is not set: start_seconds of the module}"
[[ "$seconds" =~ ^[1-9][0-9]*$ ]] || { echo "ERROR: OXIGRAPH_START_SECONDS is a whole number of seconds, got \"$seconds\": start stopped" >&2; exit 1; }
export OXIGRAPH_UPSTREAM="http://$OXIGRAPH_LOCAL_ADDRESS"
export PORT="$PLATFORM_PORT"

# switch NAME [optional]: true for 1, false for 0; any other value stops the start, and so does an unset one, unless
# the switch is optional. The module always sets OXIGRAPH_WRITABLE, OXIGRAPH_UNION_DEFAULT_GRAPH and OXIGRAPH_QUERY_PAGE;
# OXIGRAPH_OPTIMIZE_AFTER_LOAD exists with load only.
switch() {
  case "${!1:-}" in
    1) return 0 ;;
    0) return 1 ;;
    "") if [ "${2:-}" = optional ]; then return 1; fi
        echo "ERROR: $1 is not set: it is 1 or 0, set by the module: start stopped" >&2; exit 1 ;;
    *) echo "ERROR: $1 is 1 or 0, got \"${!1}\": start stopped" >&2; exit 1 ;;
  esac
}
mode=serve-read-only union=() optimize=()
if switch OXIGRAPH_WRITABLE; then mode=serve; echo "WARNING: Oxigraph accepts writes (OXIGRAPH_WRITABLE=1)"; fi
if switch OXIGRAPH_UNION_DEFAULT_GRAPH; then union=(--union-default-graph); fi
if switch OXIGRAPH_OPTIMIZE_AFTER_LOAD optional; then optimize=(--optimize); fi
switch OXIGRAPH_QUERY_PAGE || true  # read by the gate: checked here, before anything starts

mounted "$PWD/$OXIGRAPH_MOUNT"
mkdir -p "$store" "$tools/work" "$tools/health"
export TMPDIR="$tools/work"

# What this script started, stopped by process ID on exit, whatever the exit.
placeholder="" server="" gate=""
finish() {
  local pid
  for pid in $placeholder $gate $server; do kill -TERM "$pid" 2>/dev/null || true; done
}
trap finish EXIT
trap 'exit 143' TERM
trap 'exit 130' INT

# only "NAME..." COMMAND...: runs COMMAND with these variables of the environment and no other one. Every other
# variable is removed, never copied to a command line: the gate and the placeholder, which answer on the public port,
# never hold the backup password or the Cellar keys, and the loader never holds the gate password.
# It runs in a shell of its own, a background job or ( ... ), and replaces it with COMMAND: the process ID that the
# script stops on exit is the one of COMMAND itself.
base="PATH HOME LANG TZ"
only() {
  local kept=" $1 " name
  shift
  while IFS= read -r name; do
    case "$kept" in
      *" $name "*) ;;
      *) unset "$name" ;;
    esac
  done < <(compgen -e)
  exec "$@"
}

# step WHAT COMMAND...: a long step, while the platform waits for an answer on PLATFORM_PORT. COMMAND runs in a shell of
# its own.
step() {
  local what="$1"
  shift
  # An empty directory of its own: the placeholder never serves other files on the public port.
  only "$base" "$python" -m http.server "$PLATFORM_PORT" --directory "$tools/health" >/dev/null 2>&1 &
  placeholder=$!
  if ! ("$@"); then
    echo "ERROR: $what failed: Oxigraph is not served. Read the log above, then fix the setting or start again." >&2
    exit 1
  fi
  kill "$placeholder"
  wait "$placeholder" 2>/dev/null || true
  placeholder=""
}

# 1. Load: a file already loaded is never loaded again.
if [ -n "${OXIGRAPH_LOADS:-}" ]; then
  step "load (OXIGRAPH_LOADS)" only "$base TMPDIR SSL_CERT_FILE SSL_CERT_DIR OXIGRAPH_LOADS OXIGRAPH_LOAD_BUCKET \
OXIGRAPH_LOAD_STEP_SECONDS CELLAR_ADDON_HOST CELLAR_ADDON_KEY_ID CELLAR_ADDON_KEY_SECRET" \
    env OXIGRAPH_BIN="$oxigraph" "$python" clevercloud/load.py "$store" "${optimize[@]}"
fi

# 2. Oxigraph, on a local address, without the secrets of the environment. Oxigraph read-only cannot open a store
#    that does not exist yet: a new store is created empty first.
if [ ! -e "$store/CURRENT" ]; then
  "$oxigraph" optimize --location "$store"
  echo "empty store created in $store"
fi
env -u OXIGRAPH_PASSWORD -u RESTIC_PASSWORD -u CELLAR_ADDON_KEY_SECRET -u CELLAR_ADDON_KEY_ID \
  -u OXIGRAPH_BACKUP_S3_KEY_ID -u OXIGRAPH_BACKUP_S3_KEY_SECRET \
  "$oxigraph" "$mode" --location "$store" --bind "$OXIGRAPH_LOCAL_ADDRESS" "${union[@]}" &
server=$!
ready=0
for _ in $(seq 1 "$seconds"); do
  if curl -q -s --max-time 5 -o /dev/null "$OXIGRAPH_UPSTREAM/"; then ready=1; break; fi
  kill -0 "$server" 2>/dev/null || break
  sleep 1
done
if [ "$ready" != 1 ]; then
  echo "ERROR: Oxigraph does not answer on $OXIGRAPH_LOCAL_ADDRESS (stopped, or more than $seconds s): start stopped" >&2
  exit 1
fi

# 3. The gate, on the public port, with the variables it reads only.
only "$base PORT OXIGRAPH_USER OXIGRAPH_PASSWORD OXIGRAPH_UPSTREAM OXIGRAPH_QUERY_PAGE" "$python" clevercloud/gate.py &
gate=$!

# Oxigraph and the gate live together: when one stops, the other is stopped, and the script exits non-zero.
while kill -0 "$server" 2>/dev/null && kill -0 "$gate" 2>/dev/null; do
  sleep 1
done
if ! kill -0 "$gate" 2>/dev/null; then
  code=0; wait "$gate" || code=$?
  echo "ERROR: the gate (gate.py) stopped (exit code $code): Oxigraph is stopped too" >&2
else
  code=0; wait "$server" || code=$?
  echo "ERROR: Oxigraph stopped (exit code $code): the gate is stopped too" >&2
fi
exit 1
