#!/usr/bin/env bash
# Runs the SPARQL conformance suite locally: a test GreyCat on throwaway storage, the Rust bridge in front of it,
# then the suite. Everything is stopped and deleted at the end.
# Usage: ./run_local.sh [bridge|greycat] [--federation [--accounts]]
#   bridge (default): the embedded Oxigraph architecture, with Oxigraph's engine inside the bridge.
#   greycat: the GreyCat-native architecture, with the engine written in GCL inside GreyCat and the bridge as a
#   pass-through.
#   --federation: only the W3C federated queries (the `service` theme). Two extra remote instances, each a GreyCat and
#   its bridge in the same architecture, serve as remote endpoints. The target's bridge has federation switched on and
#   allows only their two addresses. Run by the full verification tier (scripts/verify.sh full), before going into service.
#   --accounts (with --federation): each of the three bridges requires its own account, drawn at random. The suite
#   talks to the target with the target's account (CONFORMANCE_BRIDGE_USER) and passes each remote instance's account in
#   a SPARQL-Service-Authorization line (CONFORMANCE_SOURCE_<n>_USER): this exercises the real hand-over of each
#   source's identity.
# No real data: only the files of the W3C test suites.
# Every step stops at the first error. A misspelt argument ("--federaton"), or a GreyCat or bridge that does not start,
# stops the script with a message and a non-zero exit code: the suite never runs without the federation it was asked
# for, nor against nothing. CONFORMANCE_WAIT_SECONDS: the seconds each GreyCat and each bridge get to answer (60 by default).
set -euo pipefail
cd "$(dirname "$0")"
here="$PWD"
usage() {
  echo "usage: ./run_local.sh [bridge|greycat] [--federation [--accounts]]" >&2
  exit 2
}
target="${1:-bridge}"
case "$target" in bridge|greycat) ;; *) usage ;; esac
federation=""
accounts=""
case "${2:-}" in
  "") ;;
  --federation) federation=1 ;;
  *) usage ;;
esac
case "${3:-}" in
  "") ;;
  --accounts) [ -n "$federation" ] || usage; accounts=1 ;;
  *) usage ;;
esac
[ $# -le 3 ] || usage
# The checks of the ports rest on these tools: without lsof, every port would look held by another program. A missing
# tool stops the script, named, before anything starts. Whether a port is free is asked of curl (`listened`): the
# verification machines have no nc, and there `! nc -z` would take every port for free.
# The order of the list matters: curl comes last, because test_run_proxy_and_settings.py reads every " curl " of the
# script as a call, and "curl;" is not one.
for tool in lsof ps curl; do
  command -v "$tool" > /dev/null || { echo "$tool is missing: the suite checks its ports with curl, lsof and ps. Install it, then start again" >&2; exit 2; }
done
wait_max="${CONFORMANCE_WAIT_SECONDS:-60}"
case "$wait_max" in ''|0*|*[!0-9]*) echo "CONFORMANCE_WAIT_SECONDS must be a whole number of seconds, got '$wait_max': stopping" >&2; exit 2 ;; esac
if [ ! -d data/rdf-tests/sparql ]; then
  echo "the W3C test suites are missing from data/rdf-tests: run ./fetch_suites.sh, or link to a copy" >&2
  exit 1
fi
# The suite refuses to start if ../server/gcdata or ../server/files already exist: a gcdata left by a GreyCat started
# by hand would be lost in the clean-up. The clean-up removes only what the suite created: the gcdata link only if it
# points to the suite's throwaway storage, files only if it appeared during the run.
for left in ../server/gcdata ../server/files; do
  if [ -e "$left" ] || [ -L "$left" ]; then
    echo "extensions/sparql/server/${left##*/} already exists: a GreyCat may be running here, or a test left it behind. Stop it, move or remove gcdata and files, then start the suite again" >&2
    exit 1
  fi
done
work="$(mktemp -d "${TMPDIR:-/tmp}/conformance.XXXXXXXX")"
# Resolved to its real folder, as run.sh resolves GC_STORE_DIR when it writes the gcdata link: on macOS, TMPDIR and /tmp
# are links (to /private/…), and the clean-up, which compares the link with "$work/store/gcdata", would otherwise
# leave it.
work="$(cd "$work" && pwd -P)"
# Free ports drawn at random, never 8080: several suites or tests may run on the machine. A hundred attempts at most:
# on a machine where no port comes free, the suite stops instead of looping for ever.
# A port that is free when drawn can be taken by another process before the suite's server opens it. GreyCat, which
# listens on IPv6 on all addresses, still starts, and 127.0.0.1 then leads to the other server. `ready` therefore
# checks that everything listening on the port descends from the process started for that server, and stops the
# suite otherwise.
# Ports are drawn between 20000 and 31999, below the ports the system gives to outgoing connections (32768 to 60999 on
# Linux, 49152 to 65535 on macOS). Drawn higher, on Linux they could land on the local port of a test's outgoing
# connection: a connection attempt does not see it, and the bridge could not listen ("Address already in use").
# The ports of the bridges are drawn before the bridges listen, so `listened` cannot see that the suite already gave one
# away: a port is never drawn twice in a run (`drawn`). Drawn twice, the second server could not listen, the first one
# would answer in its place, and the suite would run against the wrong server without stopping.
# `free_port NAME`: sets the variable NAME to a free port not yet drawn by the suite. No command substitution: the list
# of drawn ports would stay in the subshell.
drawn=" "
# `listened PORT`: false only when the connection to 127.0.0.1 on this port is refused (curl's code 7). Anything else
# counts as held: an answer, a connection closed without one, or no answer within 2 s. Under Linux, a port whose listen
# queue is full does not answer: without a deadline the attempt would wait over 100 s, then take the port for free.
listened() {
  local code=0
  curl -q -s --noproxy '*' --connect-timeout 2 -m 2 -o /dev/null "http://127.0.0.1:$1/" || code=$?
  [ "$code" != 7 ]
}
free_port() {
  local candidate tries=0
  while [ "$tries" -lt 100 ]; do
    candidate=$((20000 + RANDOM % 12000))
    if [[ "$drawn" != *" $candidate "* ]] && ! listened "$candidate"; then
      drawn="$drawn$candidate "
      printf -v "$1" '%s' "$candidate"
      return 0
    fi
    tries=$(( tries + 1 ))
  done
  echo "no free port found in a hundred attempts" >&2
  return 1
}
# A port given in the settings counts as drawn before any draw, and the two settings cannot name the same port.
if [ -n "${CONFORMANCE_BRIDGE_PORT:-}" ] && [ "${CONFORMANCE_BRIDGE_PORT}" = "${GC_PORT:-}" ]; then
  echo "CONFORMANCE_BRIDGE_PORT and GC_PORT name the same port, $GC_PORT: the bridge and GreyCat cannot both listen on it. Stopping" >&2
  exit 2
fi
drawn="$drawn${CONFORMANCE_BRIDGE_PORT:-} ${GC_PORT:-} "
if [ -n "${CONFORMANCE_BRIDGE_PORT:-}" ]; then port="$CONFORMANCE_BRIDGE_PORT"; else free_port port; fi
if [ -n "${GC_PORT:-}" ]; then gc_port="$GC_PORT"; else free_port gc_port; fi
# The bridges' accounts with --accounts: one per bridge, passwords drawn at random, never printed or written down.
# Without --accounts these variables stay empty, and the bridges run without an account.
# A bridge gets its account through its environment, in the subshell that starts it, never on its command line. An
# empty account is not set: the bridge refuses to start with SPARQL_PASSWORD set but empty.
bridge_account() {
  if [ -n "$1" ]; then export SPARQL_USER="$1" SPARQL_PASSWORD="$2"; fi
}
target_user="" target_password="" source1_user="" source1_password="" source2_user="" source2_password=""
if [ -n "$accounts" ]; then
  # at least 32 characters, 8 of them distinct: the bridge refuses a shorter password
  target_user="conformance-target" target_password="conformance-$(openssl rand -hex 16)"
  source1_user="conformance-source-1" source1_password="conformance-$(openssl rand -hex 16)"
  source2_user="conformance-source-2" source2_password="conformance-$(openssl rand -hex 16)"
fi
engine=""
if [ "$target" = "greycat" ]; then engine="greycat"; fi
export GC_STORE_DIR="$work/store" GC_CACHE=1GB GC_STORE_SIZE=2GB GC_PORT="$gc_port"
# The workers of each GreyCat in the suite, given to GreyCat only (the bridge refuses this setting): 10, whatever the
# number of cores. By default GreyCat starts one per core, and they share its 1 GB cache (see TEST_SERVER_WORKERS in
# extensions/sparql/tools/test_integration_loading.py).
test_server_workers=10
# at least 32 characters: run.sh refuses a shorter password
GC_AUTOMATE_PASSWORD="conformance-$(openssl rand -hex 16)"
export GC_AUTOMATE_PASSWORD
# The bridges read and write with the accounts of their role: at start-up a bridge refuses a GreyCat account that holds
# more than its job needs, such as automate. automate remains the loading account.
GC_READER_PASSWORD="conformance-$(openssl rand -hex 16)"
GC_WRITER_PASSWORD="conformance-$(openssl rand -hex 16)"
export GC_READER_PASSWORD GC_WRITER_PASSWORD
bridge=""
server=""
# the remote instances of the federated run: the process IDs of their bridges and GreyCats, and their ports
remote_bridges=""
remote_servers=""
remote_gc_ports=""
remote_ports=""
# Stops by process ID only, and only the processes this script started: never by name.
stop() {
  local pid
  for pid in $bridge $remote_bridges; do kill -TERM "$pid" 2>/dev/null || true; wait "$pid" 2>/dev/null || true; done
  for pid in $server $remote_servers; do kill -TERM "$pid" 2>/dev/null || true; wait "$pid" 2>/dev/null || true; done
  # the gcdata link belongs to this suite's GreyCat if it points to its throwaway storage; files did not exist at the start
  if [ -L ../server/gcdata ] && [ "$(readlink ../server/gcdata)" = "$work/store/gcdata" ]; then /bin/rm -f ../server/gcdata; fi
  /bin/rm -rf ../server/files "$work"
}
trap stop EXIT
# `descends PID ANCESTOR`: true if this process is ANCESTOR or descends from it.
descends() {
  local pid="$1"
  while [ -n "$pid" ] && [ "$pid" -gt 1 ]; do
    if [ "$pid" = "$2" ]; then return 0; fi
    pid="$(ps -o ppid= -p "$pid" 2>/dev/null | tr -d ' ')" || true
  done
  return 1
}
# `owned PORT ANCESTOR`: true if something listens on this port and everything listening on it descends from ANCESTOR.
# The check holds when it is made, just before the suite starts: under macOS, another program can still listen on
# 127.0.0.1 beside a server that listens on every address (see `ours` in ../server/scripts/run.sh).
owned() {
  local pid listening
  listening="$(lsof -nP -iTCP:"$1" -sTCP:LISTEN -t 2>/dev/null)" || true
  [ -n "$listening" ] || return 1
  for pid in $listening; do
    descends "$pid" "$2" || return 1
  done
}
# Anything that does not start stops the suite, with the end of its log. `ready WHAT PORT PID LOG`: waits for the port
# to answer while the process is alive, CONFORMANCE_WAIT_SECONDS seconds at most. Whatever answers must be the process
# started for this server, or descend from it. A port taken by another process stops the suite, which never talks to
# someone else's server. So does a port held by another server of the suite: the server started for it could not
# listen, and the suite would query the wrong one.
# Every curl to the local machine carries `-q` first (no ~/.curlrc) and `--noproxy '*'`: curl follows `http_proxy` and
# `ALL_PROXY` even to 127.0.0.1, and the accounts' passwords would go to the proxy in plain text.
ready() {
  local what="$1" where="$2" pid="$3" log="$4"
  for _ in $(seq 1 "$wait_max"); do
    if curl -q -s --noproxy '*' -m 5 -o /dev/null "http://127.0.0.1:$where/"; then
      if owned "$where" "$pid"; then return 0; fi
      if owned "$where" "$$"; then
        echo "$what: port $where answers, but from another server of the suite, not from the one started for it (process $pid): stopping the suite. End of its log:" >&2
        tail -n 20 "$log" >&2 || true
        exit 1
      fi
      echo "$what: port $where is held by a process outside the suite (taken between the draw and the start): stopping the suite. Start the suite again." >&2
      exit 1
    fi
    if ! kill -0 "$pid" 2>/dev/null; then break; fi
    sleep 1
  done
  echo "$what does not answer on port $where (stopped, or more than $wait_max s): stopping the suite. End of its log:" >&2
  tail -n 20 "$log" >&2 || true
  exit 1
}
(cd ../bridge && cargo build --release --quiet)
(cd ../server && GREYCAT_WORKERS="$test_server_workers" exec ./scripts/run.sh) > "$work/greycat.log" 2>&1 &
server=$!
if [ -n "$federation" ]; then
  # Each remote GreyCat runs in its own copy of the server folder: the first one holds the gcdata link of the original
  # folder. The copies and their storage live in the suite's throwaway folder.
  for n in 1 2; do
    copy="$work/remote$n/server"
    mkdir -p "$copy"
    cp -R ../server/bin ../server/lib ../server/src ../server/scripts ../server/project.gcl "$copy/"
    free_port remote_gc_port
    # shellcheck disable=SC2154  # remote_gc_port is set by free_port, by name
    (cd "$copy" && GC_STORE_DIR="$work/remote$n/store" GC_PORT="$remote_gc_port" GREYCAT_WORKERS="$test_server_workers" exec ./scripts/run.sh) > "$work/remote$n/greycat.log" 2>&1 &
    remote_servers="$remote_servers $!"
    remote_gc_ports="$remote_gc_ports $remote_gc_port"
    free_port remote_port
    # shellcheck disable=SC2154  # remote_port is set by free_port, by name
    remote_ports="$remote_ports $remote_port"
  done
fi
ready "the target's GreyCat" "$gc_port" "$server" "$work/greycat.log"
if [ -n "$federation" ]; then
  read -r rs1 rs2 <<< "$remote_servers"
  read -r rg1 rg2 <<< "$remote_gc_ports"
  ready "remote GreyCat 1" "$rg1" "$rs1" "$work/remote1/greycat.log"
  ready "remote GreyCat 2" "$rg2" "$rs2" "$work/remote2/greycat.log"
fi
# GreyCat answers before run.sh has set its accounts' passwords, one after the other, writer last. A fixed wait is
# not always enough under load: a bridge started earlier would be refused its account, and its queries would return
# 502. The suite waits until both bridge accounts, reader and writer, can log in to each GreyCat, CONFORMANCE_WAIT_SECONDS
# seconds at most. The password goes to curl on standard input, never as an argument.
# `logged PORT NAME PASSWORD`: true if this account can log in to the GreyCat on this port
logged() {
  curl -q -s --noproxy '*' -f -m 5 -o /dev/null -H "Content-Type: application/json" --data-binary @- \
    "http://127.0.0.1:$1/runtime::Identity::login" <<< "[\"$2\",\"$3\"]"
}
accounts_ready() {
  local where="$1" what="$2"
  for _ in $(seq 1 "$wait_max"); do
    if logged "$where" reader "$GC_READER_PASSWORD" && logged "$where" writer "$GC_WRITER_PASSWORD"; then return 0; fi
    sleep 1
  done
  echo "$what: the reader and writer accounts still cannot log in $wait_max s after its first answer: stopping the suite." >&2
  exit 1
}
accounts_ready "$gc_port" "the target's GreyCat"
if [ -n "$federation" ]; then
  accounts_ready "$rg1" "remote GreyCat 1"
  accounts_ready "$rg2" "remote GreyCat 2"
fi
if [ -z "$federation" ]; then
  # BRIDGE_TEST_PRIVATE_LOAD_TARGETS=1: the suite's LOAD documents and SERVICE endpoints are on this machine
  GREYCAT_URL=http://127.0.0.1:$gc_port GREYCAT_USER=reader GREYCAT_PASSWORD="$GC_READER_PASSWORD" PORT="$port" BRIDGE_PUBLIC_URL="http://127.0.0.1:$port/sparql" BRIDGE_ENGINE="$engine" \
    BRIDGE_TEST_PRIVATE_LOAD_TARGETS=1 \
    GREYCAT_WRITE_USER=writer GREYCAT_WRITE_PASSWORD="$GC_WRITER_PASSWORD" \
    ../bridge/target/release/oxigraph-bridge > "$work/bridge.log" 2>&1 &
  bridge=$!
else
  # the addresses of the remote endpoints, in instance order
  read -r p1 p2 <<< "$remote_ports"
  read -r g1 g2 <<< "$remote_gc_ports"
  d1="http://127.0.0.1:$p1/sparql"
  d2="http://127.0.0.1:$p2/sparql"
  # The target: federation switched on, only the two remote instances allowed. No BRIDGE_TEST_PRIVATE_LOAD_TARGETS: as in production,
  # the list is what allows these private addresses, and any other address is refused without an outbound request.
  (bridge_account "$target_user" "$target_password"
   GREYCAT_URL=http://127.0.0.1:$gc_port GREYCAT_USER=reader GREYCAT_PASSWORD="$GC_READER_PASSWORD" PORT="$port" BRIDGE_PUBLIC_URL="http://127.0.0.1:$port/sparql" BRIDGE_ENGINE="$engine" \
    BRIDGE_FEDERATION=1 BRIDGE_FEDERATION_INSTANCES="$d1,$d2" \
    GREYCAT_WRITE_USER=writer GREYCAT_WRITE_PASSWORD="$GC_WRITER_PASSWORD" \
    exec ../bridge/target/release/oxigraph-bridge) > "$work/bridge.log" 2>&1 &
  bridge=$!
  # The remote instances: the same architecture as the target, with federation switched on towards the other remote
  # instance. A SERVICE block nested in another one (service3) therefore reaches an instance that can federate, and
  # only the loop rule (the Bridge-Federation header) stops it from calling out in turn.
  for spec in "$p1 $g1 $d2 1" "$p2 $g2 $d1 2"; do
    read -r rp rg other n <<< "$spec"
    if [ "$n" = 1 ]; then ru="$source1_user" rw="$source1_password"; else ru="$source2_user" rw="$source2_password"; fi
    (bridge_account "$ru" "$rw"
     GREYCAT_URL=http://127.0.0.1:$rg GREYCAT_USER=reader GREYCAT_PASSWORD="$GC_READER_PASSWORD" PORT="$rp" BRIDGE_PUBLIC_URL="http://127.0.0.1:$rp/sparql" BRIDGE_ENGINE="$engine" \
      BRIDGE_FEDERATION=1 BRIDGE_FEDERATION_INSTANCES="$other" \
      exec ../bridge/target/release/oxigraph-bridge) > "$work/remote-bridge-$rp.log" 2>&1 &
    remote_bridges="$remote_bridges $!"
  done
fi
# the suite starts only once every bridge answers
ready "the target's bridge" "$port" "$bridge" "$work/bridge.log"
if [ -n "$federation" ]; then
  read -r rb1 rb2 <<< "$remote_bridges"
  ready "remote bridge 1" "$p1" "$rb1" "$work/remote-bridge-$p1.log"
  ready "remote bridge 2" "$p2" "$rb2" "$work/remote-bridge-$p2.log"
fi
if [ -z "$federation" ]; then
  CONFORMANCE_ENDPOINT_URL="http://127.0.0.1:$port/sparql" GREYCAT_URL=http://127.0.0.1:$gc_port GREYCAT_USER=automate \
    GREYCAT_PASSWORD="$GC_AUTOMATE_PASSWORD" \
    uv run --python 3.15 --with pyoxigraph --with rdflib python "$here/sparql_suite.py" data/rdf-tests reports "$target"
else
  CONFORMANCE_ENDPOINT_URL="http://127.0.0.1:$port/sparql" GREYCAT_URL=http://127.0.0.1:$gc_port GREYCAT_USER=automate \
    GREYCAT_PASSWORD="$GC_AUTOMATE_PASSWORD" \
    CONFORMANCE_REMOTE_URLS="$d1,$d2" CONFORMANCE_REMOTE_GREYCAT_URLS="http://127.0.0.1:$g1,http://127.0.0.1:$g2" \
    CONFORMANCE_BRIDGE_USER="$target_user" CONFORMANCE_BRIDGE_PASSWORD="$target_password" \
    CONFORMANCE_SOURCE_1_USER="$source1_user" CONFORMANCE_SOURCE_1_PASSWORD="$source1_password" \
    CONFORMANCE_SOURCE_2_USER="$source2_user" CONFORMANCE_SOURCE_2_PASSWORD="$source2_password" \
    uv run --python 3.15 --with pyoxigraph --with rdflib python "$here/sparql_suite.py" data/rdf-tests reports "$target" --federation
fi
