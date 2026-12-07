#!/usr/bin/env bash
# Measures what a read from storage takes in the cache of a GreyCat worker, against what the memory budget of a query
# counts for it (docs/measurements.md, "What a query reads from storage").
#
#   tools/measure_reads.sh RESULTS [PEOPLE]
#
# Writes a synthetic graph laid out as a bulk load lays it out (src/sparql/read_weight_test.gcl, `weighed_people`), then
# runs each query of the campaign in a GreyCat process of its own, so with a cold cache, through `SpEngine::reads_of`, the
# function `diagnostic::reads` calls on a deployment. Writes one line per query in RESULTS/reads.tsv: what the budget counted
# for its reads (blocks of storage, elements of lists, bytes counted), and what its task took, from the task
# metrics of GreyCat (`memory`, the bytes of its worker when it ended, cache included; `cache_misses`, the blocks it
# loaded). The cost of a resource or an element is the difference of memory between two queries that differ by it.
#
# RESULTS: the folder of the results, created; the graph is written in RESULTS/server, a storage of its own, never the
# storage of the server folder. PEOPLE: the people of the graph, 524,288 by default: 4,096 of them born in <e:S128>, one
# in each block of 128 resources, and 256 born in <e:S2048>, one in 2,048, with an abstract kept in a node of its own;
# below 101,024, the people side by side in <e:P2> are fewer, or none.
# GreyCat must be installed in ../server (scripts/install_greycat.sh there). Each process runs with one worker
# (GREYCAT_WORKERS=1), so that the query gets the whole cache, GREYCAT_CACHE, 16GB by default: enough for no query to
# evict anything, so that `memory` counts all it loaded. A query that fills it all the same is written with the status
# of its task, `error`, and its log in RESULTS/greycat.log.
set -euo pipefail
SERVER="$(cd "$(dirname "$0")/../server" && pwd)"

fail() {
  echo "measure_reads: $*" >&2
  exit 1
}

[ $# -ge 1 ] && [ $# -le 2 ] || fail "usage: tools/measure_reads.sh RESULTS [PEOPLE]"
people="${2:-524288}"
case "$people" in
  ''|0*|*[!0-9]*) fail "PEOPLE must be a whole number" ;;
esac
[ -x "$SERVER/bin/greycat" ] || fail "GreyCat is not installed in $SERVER (bin/greycat is missing): run scripts/install_greycat.sh"
mkdir -p "$1/server"
results="$(cd "$1" && pwd)"
home="$results/server"
[ ! -e "$home/gcdata" ] || fail "$home already holds a storage: give a new RESULTS folder"
for name in bin lib project.gcl; do
  ln -s "$SERVER/$name" "$home/$name"
done
# `greycat run` leaves the test modules out of the program: the functions that write the graph run from a copy of
# their module under another name, in the sources of this storage only
cp -R "$SERVER/src" "$home/src"
cp "$home/src/sparql/read_weight_test.gcl" "$home/src/sparql/read_weight_measure.gcl"
export GREYCAT_CACHE="${GREYCAT_CACHE:-16GB}" GREYCAT_WORKERS="${GREYCAT_WORKERS:-1}"
log="$results/greycat.log"
cd "$home"

# run FUNCTION [NAME=value…]: one function of the copied module in a GreyCat process of its own
run() {
  local function="$1"
  shift
  env "$@" bin/greycat run "read_weight_measure::$function" >> "$log" 2>&1 || fail "read_weight_measure::$function $* failed: see $log"
}

started=$SECONDS
packed=2048
large=200000
[ "$large" -le "$people" ] || large="$people"
batch=16384
from=0
while [ "$from" -lt "$people" ]; do
  to=$((from + batch))
  [ "$to" -le "$people" ] || to="$people"
  run weighed_build WEIGHED_FROM="$from" WEIGHED_TO="$to" WEIGHED_PACKED="$packed"
  from="$to"
done
run weighed_finish WEIGHED_PEOPLE="$people" WEIGHED_LARGE="$large"
echo "graph: $people people written in $((SECONDS - started)) s" | tee "$results/summary.txt"

# The fields of a line of files/root/streams/task_metrics.csv, in the order of `TaskMetric` (lib/std/runtime.gcl,
# GreyCat 8.4.666): 16 read_bytes, 25 cache_misses, 26 cache_evictions, 27 cache_blocks, 28 memory, 29 cache_budget,
# 35 status.
metrics="$home/files/root/streams/task_metrics.csv"
printf 'query\tblocks\tlists\telements\tcache_bytes\tpeak\tmemory\tcache_misses\tcache_blocks\tcache_evictions\tread_bytes\tcache_budget\tstatus\n' > "$results/reads.tsv"
while IFS='|' read -r name text; do
  before=0
  [ ! -f "$metrics" ] || before="$(wc -l < "$metrics")"
  # what the call returns is printed alone on its line, after the log lines of GreyCat; nothing when it fails
  counted="$(GREYCAT_METRICS=task bin/greycat run read_weight_measure::weighed_reads "$text" 2>> "$log" | tee -a "$log" | grep '^{"blocks":' | tail -1)" || true
  field() { printf '%s' "$counted" | sed -n "s/.*\"$1\":\([0-9]*\).*/\1/p"; }
  metric() { printf '%s' "$task" | cut -d, -f"$1"; }
  [ -f "$metrics" ] || fail "no task metrics after $name: GREYCAT_METRICS=task wrote nothing"
  task="$(tail -n +"$((before + 1))" "$metrics" | grep ',read_weight_measure::weighed_reads,' | tail -1)"
  [ -n "$task" ] || fail "no task metric for $name: see $log"
  printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$name" "$(field blocks)" "$(field lists)" "$(field elements)" \
    "$(field cache_bytes)" "$(field peak)" "$(metric 28)" "$(metric 25)" "$(metric 27)" "$(metric 26)" "$(metric 16)" "$(metric 29)" \
    "$(metric 35)" >> "$results/reads.tsv"
done <<'QUERIES'
baseline|ASK { <e:nothing> ?p ?o }
born_s128|SELECT ?p { ?p <e:born> <e:S128> }
born_s256|SELECT ?p { ?p <e:born> <e:S256> }
born_s16|SELECT ?p { ?p <e:born> <e:S16> }
lives_p1|SELECT ?p { ?p <e:lives> <e:P1> }
lives_p2|SELECT ?p { ?p <e:lives> <e:P2> }
objects_s128|SELECT ?o { <e:hubS> <e:has> ?o }
list_large|SELECT ?o { <e:hubL> <e:absent> ?o }
list_half|SELECT ?o { <e:hubM> <e:absent> ?o }
join_s128|SELECT ?p ?n { ?p <e:born> <e:S128> . ?p <e:name> ?n }
join_p1|SELECT ?p ?n { ?p <e:lives> <e:P1> . ?p <e:name> ?n }
group_s128|SELECT ?y (COUNT(?p) AS ?k) { ?p <e:born> <e:S128> . ?p <e:year> ?y } GROUP BY ?y
all_s128|SELECT ?p ?q ?o { ?p <e:born> <e:S128> . ?p ?q ?o }
born_s2048|SELECT ?p { ?p <e:born> <e:S2048> }
abstract_s2048|SELECT ?p ?a { ?p <e:born> <e:S2048> . ?p <e:abstract> ?a }
d5_s2048|SELECT ?q (COUNT(*) AS ?n) { ?p <e:born> <e:S2048> . ?p ?q ?o } GROUP BY ?q ORDER BY DESC(?n) LIMIT 10
QUERIES
tee -a "$results/summary.txt" < "$results/reads.tsv"
