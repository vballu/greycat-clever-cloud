#!/usr/bin/env bash
# GreyCat warm-up after a start: runs a list of queries, so that their data has already been read when the first
# client arrives.
#
# On an FS Bucket, the first read of a resource is slow, later ones are fast. Reading the files of the storage
# beforehand does not help: only the queries themselves make GreyCat read what it needs. This warm-up therefore only
# speeds up the data its list touches. The list must follow real usage.
#
#   warmup.sh <query file> <GreyCat address>
#
# The address has no default: the port is declared once, by run.sh (GC_PORT), which always passes the address.
#
# What the project declares for it (scripts/project.sh, read next to this script when it runs on its own): the
# GreyCat function called for each line (PROJECT_WARM_UP_FUNCTION), the fixed arguments that follow the line, in JSON
# (PROJECT_WARM_UP_ARGUMENTS), the account (PROJECT_WARM_UP_ACCOUNT) and the setting that holds its password
# (PROJECT_WARM_UP_PASSWORD). For the triple store: sparql_api::query, a SPARQL query over the union of the graphs,
# account reader, GC_READER_PASSWORD.
# The file holds one query per line; an empty line or one starting with # is ignored.
# The account is `GC_WARM_UP_ACCOUNT`, otherwise the project's; its password `GC_WARM_UP_PASSWORD`,
# otherwise the project's setting. Each query gets `GC_WARM_UP_QUERY_TIMEOUT_SECONDS` seconds (120 by default).
# A failing query does not stop the next ones: it is recorded, and the next one runs.
# The script writes one line per query, then a summary. Its exit code says whether it succeeded (nothing counts as a
# success unless it is one): 0 if everything ran, 1 if a query or the login fails, 2 if its list, its password or the
# project's declaration is missing. run.sh checks these three before starting, then runs the warm-up in the background
# without waiting for its exit code: a failed warm-up never makes a start fail, and GreyCat serves in the meantime.
set -uo pipefail

# Started by run.sh, the script finds the project's declarations already read; started on its own, it reads
# project.sh next to it (without `dirname`: the script also runs with a PATH reduced to curl and python3).
if [ -z "${PROJECT_WARM_UP_FUNCTION+x}" ]; then
  here="${BASH_SOURCE[0]%/*}"
  if [ "$here" = "${BASH_SOURCE[0]}" ]; then here=.; fi
  source "$here/project.sh"
fi
called="${PROJECT_WARM_UP_FUNCTION:-}"
arguments="${PROJECT_WARM_UP_ARGUMENTS:-}"
password_setting="${PROJECT_WARM_UP_PASSWORD:-}"
file="${1:-}"
url="${2:-}"
user="${GC_WARM_UP_ACCOUNT:-${PROJECT_WARM_UP_ACCOUNT:-}}"
password="${GC_WARM_UP_PASSWORD:-}"
if [ -z "$password" ] && [ -n "$password_setting" ]; then password="${!password_setting:-}"; fi
limit="${GC_WARM_UP_QUERY_TIMEOUT_SECONDS:-120}"
if [ -z "$called" ] || [ -z "$user" ]; then
  echo "warm-up: the project declares no warm-up (PROJECT_WARM_UP_FUNCTION and PROJECT_WARM_UP_ACCOUNT, scripts/project.sh), nothing to do" >&2
  exit 2
fi
if [ -z "$file" ] || [ ! -f "$file" ]; then
  echo "warm-up: no query file (${file:-none}), nothing to do" >&2
  exit 2
fi
if [ -z "$url" ]; then
  echo "warm-up: no GreyCat address (second argument, such as http://127.0.0.1:8080), nothing to do" >&2
  exit 2
fi
if [ -z "$password" ]; then
  echo "warm-up: no password for account $user, nothing to do" >&2
  exit 2
fi
# A text read from standard input, written as a JSON string: double quotes, backslashes and line breaks included.
# With jq if it is available, otherwise with python. Nothing that comes from the environment or the query file is
# pasted as it is into JSON: a password containing " or \ would break the login body.
json_text() {
  if command -v jq > /dev/null; then
    jq -Rs .
  else
    python3 -c 'import json, sys; sys.stdout.write(json.dumps(sys.stdin.read()))'
  fi
}
# The value of a JSON answer that is a string, and nothing if the answer is anything else (a refusal is an object).
json_string() {
  if command -v jq > /dev/null; then
    jq -r 'if type == "string" then . else empty end' 2> /dev/null
  else
    python3 -c 'import json, sys
try:
    value = json.load(sys.stdin)
except ValueError:
    value = None
sys.stdout.write(value if isinstance(value, str) else "")' 2> /dev/null
  fi
}
# the password goes in the request body, read from standard input: it is on no command line
login="[$(printf '%s' "$user" | json_text),$(printf '%s' "$password" | json_text)]"
token="$(printf '%s' "$login" | curl -q -s --noproxy '*' -m 30 -X POST -H 'Content-Type: application/json' --data-binary @- "$url/runtime::Identity::login" | json_string)"
# the token goes in a header: if it is empty, or holds a space, a control character, a double quote or a backslash
# (it is written in double quotes in the curl configuration), it is not sent
case "$token" in
  ""|*[[:space:][:cntrl:]\"\\]*) echo "warm-up: login refused for account $user, nothing to do" >&2; exit 1 ;;
esac
played=0
failed=0
start="$(date +%s)"
while IFS= read -r query || [ -n "$query" ]; do
  case "$query" in ""|\#*) continue ;; esac
  # the query is written in JSON like the password: double quotes and backslashes included; the project's fixed
  # arguments follow it
  body="[$(printf '%s' "$query" | json_text)${arguments:+,$arguments}]"
  # The session goes through a descriptor, never as a curl argument, which any process on the machine can read, like
  # run.sh's root token. It has no space and no double quote (checked above).
  result="$(printf '%s' "$body" | curl -q -s --noproxy '*' -m "$limit" -o /dev/null -w '%{http_code} %{time_total}' -X POST -H 'Content-Type: application/json' -K /dev/fd/3 --data-binary @- "$url/$called" \
    3< <(printf 'header = "Authorization: %s"\n' "$token"))"
  status="${result%% *}"
  seconds="${result##* }"
  played=$(( played + 1 ))
  if [ "$status" != "200" ]; then failed=$(( failed + 1 )); fi
  echo "warm-up: status $status in $seconds s: ${query:0:100}"
done < "$file"
echo "warm-up: queries run: $played, failed: $failed, time: $(( $(date +%s) - start )) s"
if [ "$failed" -gt 0 ]; then exit 1; fi
