#!/usr/bin/env bash
# Smoke test of a triple store deployment: a few seconds of requests against the deployed bridge, stopping at the first
# deviation.
#
#   scripts/smoke_test.sh <bridge address>        for example https://sparql.example.org
#
# The accounts come from the environment, never from the command line, and are never shown:
#   SMOKE_TEST_READER_USER, SMOKE_TEST_READER_PASSWORD
#                                                 required: a bridge account that reads without writing;
#   SMOKE_TEST_WRITER_USER, SMOKE_TEST_WRITER_PASSWORD
#                                                 optional: a bridge account that writes. When given, the test writes a
#                                                 test graph with a unique name, reads it back, then drops it;
#   SMOKE_TEST_SOURCE_URL                         optional: the full address of an endpoint that the bridge can query
#                                                 through SERVICE (an instance of BRIDGE_FEDERATION_INSTANCES);
#   SMOKE_TEST_SOURCE_USER, SMOKE_TEST_SOURCE_PASSWORD
#                                                 the account of that source, given to the bridge in the
#                                                 SPARQL-Service-Authorization header. Required with
#                                                 SMOKE_TEST_SOURCE_URL;
#   SMOKE_TEST_TIMEOUT_SECONDS                    the timeout of each request, in seconds (10 by default).
#
# The steps, each with that timeout, stopping at the first deviation (exit code 1):
#   1. /health answers 200: the bridge is running and reaches GreyCat;
#   2. a bounded read through /sparql (embedded Oxigraph) then through /greycat/sparql (GreyCat-native) answers 200;
#   3. without an account: 401;
#   4. the read account writing: 403 (an empty write: nothing is written, even if the bridge accepted it);
#   5. with the write account: the test graph is empty, it is written, read back through both routes, dropped, and
#      read back empty. A test graph that already holds data stops the test without touching it;
#   6. with a source: a federated query to it answers 200.
# An unknown setting (a misspelt SMOKE_TEST_...), a half-set account or a plain http address outside the machine itself
# stop the test before any request (exit code 2).
set -euo pipefail

usage() {
  sed -n '2,27p' "$0" | sed 's/^# \{0,1\}//' >&2
  exit 2
}
refuse() {
  echo "smoke test: $*" >&2
  exit 2
}

[ $# -eq 1 ] || usage
base="${1%/}"
# An address carries no account and no character that would cut it. Otherwise "http://127.0.0.1:1@other-host" would
# pass the "plain http to the machine itself only" check: curl reads what comes before "@" as an account, and the
# accounts of the test would be sent unencrypted to the other host. The local host is then compared whole: followed by a
# port, a slash, or nothing.
case "$base" in
  *@*) refuse "'$base' contains '@': a bridge address carries no account (curl would send the accounts to the host after '@')" ;;
  *[[:space:][:cntrl:]\"\\]*) refuse "the bridge address must contain no space, control character, double quote or backslash" ;;
esac
# An address of the machine itself goes through no proxy: curl follows `http_proxy` and `ALL_PROXY` even to 127.0.0.1,
# and the accounts would go as Basic, unencrypted, to the proxy of the workstation. Over https, the proxy only sees a
# tunnel: it is still followed.
local_only=()
case "$base" in
  https://*) ;;
  http://127.0.0.1|http://127.0.0.1:*|http://127.0.0.1/*|http://localhost|http://localhost:*|http://localhost/*|http://\[::1\]|http://\[::1\]:*|http://\[::1\]/*) local_only=(--noproxy '*') ;;
  http://*) refuse "'$base' uses plain http: the accounts would be sent unencrypted over http. Give the https address of the bridge." ;;
  *) refuse "'$base' is not an http(s) address: give the address of the bridge, for example https://sparql.example.org" ;;
esac

# the known settings: a misspelt name (SMOKE_TEST_WRTER_USER) would let the test pass without the write, silently
KNOWN=" SMOKE_TEST_READER_USER SMOKE_TEST_READER_PASSWORD SMOKE_TEST_WRITER_USER SMOKE_TEST_WRITER_PASSWORD SMOKE_TEST_SOURCE_URL SMOKE_TEST_SOURCE_USER SMOKE_TEST_SOURCE_PASSWORD SMOKE_TEST_TIMEOUT_SECONDS SMOKE_TEST_GRAPH "
while IFS= read -r name; do
  case "$KNOWN" in
    *" $name "*) ;;
    *) refuse "$name: unknown setting. Settings: $KNOWN" ;;
  esac
done < <(compgen -e | grep '^SMOKE_TEST_' || true)

delay="${SMOKE_TEST_TIMEOUT_SECONDS:-10}"
case "$delay" in
  ''|0*|*[!0-9]*) refuse "SMOKE_TEST_TIMEOUT_SECONDS must be a whole number of seconds, at least 1, got '$delay'" ;;
esac
[ "${#delay}" -le 4 ] || refuse "SMOKE_TEST_TIMEOUT_SECONDS: $delay s is too long for a test of a few seconds"

# pair NAME PASSWORD: the two settings of an account, set together or not at all. A name with a colon or a control
# character cannot be written in a Basic account: refused, without showing the value.
pair() {
  local user="${!1:-}" secret="${!2:-}"
  if [ -n "$user" ] && [ -z "$secret" ]; then refuse "$1 is set without $2"; fi
  if [ -z "$user" ] && [ -n "$secret" ]; then refuse "$2 is set without $1"; fi
  case "$user" in *:*|*[[:cntrl:]]*) refuse "$1: an account name has no colon and no control character" ;; esac
  case "$secret" in *[[:cntrl:]]*) refuse "$2: a password has no control character" ;; esac
}
pair SMOKE_TEST_READER_USER SMOKE_TEST_READER_PASSWORD
pair SMOKE_TEST_WRITER_USER SMOKE_TEST_WRITER_PASSWORD
pair SMOKE_TEST_SOURCE_USER SMOKE_TEST_SOURCE_PASSWORD
[ -n "${SMOKE_TEST_READER_USER:-}" ] || refuse "SMOKE_TEST_READER_USER and SMOKE_TEST_READER_PASSWORD are required: the read account of the bridge"
source_url="${SMOKE_TEST_SOURCE_URL:-}"
if [ -n "$source_url" ]; then
  case "$source_url" in
    http://*|https://*) ;;
    *) refuse "SMOKE_TEST_SOURCE_URL must be the full address of an endpoint, over http or https" ;;
  esac
  case "$source_url" in *[[:space:][:cntrl:]\"\\]*) refuse "SMOKE_TEST_SOURCE_URL: an address without space, double quote or backslash" ;; esac
  [ -n "${SMOKE_TEST_SOURCE_USER:-}" ] || refuse "SMOKE_TEST_SOURCE_URL is set without SMOKE_TEST_SOURCE_USER and SMOKE_TEST_SOURCE_PASSWORD: the identity of the source goes in SPARQL-Service-Authorization"
elif [ -n "${SMOKE_TEST_SOURCE_USER:-}" ]; then
  refuse "SMOKE_TEST_SOURCE_USER is set without SMOKE_TEST_SOURCE_URL"
fi
# The test graph: a random name, never that of an existing graph. SMOKE_TEST_GRAPH is only used by the tests of this
# script, and stays in the same namespace.
graph="${SMOKE_TEST_GRAPH:-urn:smoke-test:$(date +%s)-$RANDOM$RANDOM}"
case "$graph" in
  urn:smoke-test:*) ;;
  *) refuse "SMOKE_TEST_GRAPH must start with urn:smoke-test:" ;;
esac
case "$graph" in *[!A-Za-z0-9:._-]*) refuse "SMOKE_TEST_GRAPH: letters, digits, ':', '.', '_' and '-' only" ;; esac

work="$(mktemp -d "${TMPDIR:-/tmp}/smoke-test.XXXXXXXX")"
written=0
finish() {
  local code=$?
  trap - EXIT
  # a written test graph is dropped even if a later step failed
  if [ "$written" = 1 ]; then
    if call writer POST /sparql update "DROP SILENT GRAPH <$graph>" > /dev/null 2>&1; then
      echo "smoke test: test graph dropped after the failure" >&2
    else
      echo "smoke test: the test graph $graph could not be dropped: run DROP GRAPH <$graph> with the write account" >&2
    fi
  fi
  /bin/rm -rf "$work"
  exit "$code"
}
trap finish EXIT

# A text written between double quotes in the curl configuration: backslashes and double quotes escaped.
quoted() {
  local text="${1//\\/\\\\}"
  printf '"%s"' "${text//\"/\\\"}"
}
# call ACCOUNT METHOD PATH [FIELD TEXT]: one request to the bridge. Writes the status; the body goes to $work/body.
# ACCOUNT: anonymous, reader or writer. The accounts and the source header go in the curl configuration, read from a
# separate descriptor: printf is a shell builtin, so no secret is on the command line of a process (ps). The SPARQL
# text holds nothing secret.
call() {
  local who="$1" method="$2" path="$3" field="${4:-}" text="${5:-}" extra="${6:-}" config=""
  case "$who" in
    reader) config="user = $(quoted "$SMOKE_TEST_READER_USER:$SMOKE_TEST_READER_PASSWORD")" ;;
    writer) config="user = $(quoted "$SMOKE_TEST_WRITER_USER:$SMOKE_TEST_WRITER_PASSWORD")" ;;
    anonymous) ;;
  esac
  if [ "$extra" = source ]; then
    local identity
    identity="$(printf '%s:%s' "$SMOKE_TEST_SOURCE_USER" "$SMOKE_TEST_SOURCE_PASSWORD" | base64 | tr -d '\n')"
    config="$config
header = $(quoted "SPARQL-Service-Authorization: $source_url Basic $identity")"
  fi
  # `-q` first: ~/.curlrc is not read (a trace, a proxy or an account it might name)
  local args=(-q -sS ${local_only[@]+"${local_only[@]}"} -o "$work/body" -w '%{http_code}' -m "$delay" --connect-timeout "$delay" -K /dev/fd/3
              -H 'Accept: application/sparql-results+json')
  if [ "$method" = POST ]; then args+=(-X POST --data-urlencode "$field=$text"); fi
  curl "${args[@]}" "$base$path" 3< <(printf '%s\n' "$config")
}

step_number=0
STEPS=6
say() { echo "[$step_number/$STEPS] $*"; }
# expect "EXPECTED STATUSES" RECEIVED_STATUS WHAT: a deviation stops the test, with the start of the response body
expect() {
  if [[ " $1 " != *" $2 "* ]]; then
    echo "FAILED: $3: status $2, expected: $1" >&2
    if [ -s "$work/body" ]; then echo "response: $(head -c 400 "$work/body")" >&2; fi
    exit 1
  fi
}
# send ...: the request, then its status; a request that does not complete (timeout, connection refused) stops the test
send() {
  local status
  if ! status="$(call "$@")"; then
    echo "FAILED: the bridge did not answer within $delay s ($base$3). Check the address, the domain and the state of the application." >&2
    exit 1
  fi
  echo "$status"
}
# the JSON answer of an ASK: true or false, otherwise the test stops
answer() {
  local text
  text="$(tr -d ' \n' < "$work/body")"
  case "$text" in
    *'"boolean":true'*) echo true ;;
    *'"boolean":false'*) echo false ;;
    *) echo "FAILED: $1: answer without a boolean: $(head -c 400 "$work/body")" >&2; exit 1 ;;
  esac
}
timed() {
  local start end
  start="$(date +%s)"
  "$@"
  end="$(date +%s)"
  echo "  ok ($(( end - start )) s)"
}

health() {
  local status
  status="$(send anonymous GET /health)"
  expect 200 "$status" "/health (503: the bridge cannot reach GreyCat, check the private network and GREYCAT_URL)"
}
reads() {
  local route status
  for route in /sparql /greycat/sparql; do
    status="$(send reader POST "$route" query 'SELECT * WHERE { ?s ?p ?o } LIMIT 1')"
    expect 200 "$status" "read through $route with the read account"
    grep -q '"head"' "$work/body" || { echo "FAILED: read through $route: answer without SPARQL results: $(head -c 400 "$work/body")" >&2; exit 1; }
  done
}
anonymous() {
  local status
  status="$(send anonymous POST /sparql query 'ASK { }')"
  expect 401 "$status" "read without an account"
}
reader_writes() {
  local status
  status="$(send reader POST /sparql update 'INSERT DATA { }')"
  expect 403 "$status" "write with the read account"
}
writes() {
  local status route
  status="$(send writer POST /sparql query "ASK { GRAPH <$graph> { ?s ?p ?o } }")"
  expect 200 "$status" "is the test graph empty"
  if [ "$(answer "is the test graph empty")" != false ]; then
    echo "FAILED: the test graph $graph is not empty: the test leaves it untouched" >&2
    exit 1
  fi
  written=1
  status="$(send writer POST /sparql update "INSERT DATA { GRAPH <$graph> { <urn:smoke-test:subject> <urn:smoke-test:says> \"test\" } }")"
  expect "200 204" "$status" "write of the test graph"
  for route in /sparql /greycat/sparql; do
    status="$(send writer POST "$route" query "ASK { GRAPH <$graph> { <urn:smoke-test:subject> <urn:smoke-test:says> \"test\" } }")"
    expect 200 "$status" "read back of the test graph through $route"
    [ "$(answer "read back through $route")" = true ] || { echo "FAILED: the written test graph does not read back through $route" >&2; exit 1; }
  done
  status="$(send writer POST /sparql update "DROP GRAPH <$graph>")"
  expect "200 204" "$status" "drop of the test graph"
  status="$(send writer POST /sparql query "ASK { GRAPH <$graph> { ?s ?p ?o } }")"
  expect 200 "$status" "read back after the drop"
  [ "$(answer "read back after the drop")" = false ] || { echo "FAILED: the test graph still reads back after its drop" >&2; exit 1; }
  written=0
}
federated() {
  local status
  status="$(send reader POST /sparql query "SELECT * WHERE { SERVICE <$source_url> { ?s ?p ?o } } LIMIT 1" source)"
  expect 200 "$status" "federated query to the source"
}

echo "smoke test of the deployment $base, at most $delay s per request"
step_number=1; say "health: /health"; timed health
step_number=2; say "read through /sparql and /greycat/sparql"; timed reads
step_number=3; say "without an account: 401 expected"; timed anonymous
step_number=4; say "the read account writes: 403 expected"; timed reader_writes
step_number=5
if [ -n "${SMOKE_TEST_WRITER_USER:-}" ]; then
  say "write, read back and drop of a test graph"; timed writes
else
  say "write: no write account given (SMOKE_TEST_WRITER_USER), step skipped"
fi
step_number=6
if [ -n "$source_url" ]; then
  say "federated query to $source_url"; timed federated
else
  say "federation: no source given (SMOKE_TEST_SOURCE_URL), step skipped"
fi
echo "smoke test passed"
