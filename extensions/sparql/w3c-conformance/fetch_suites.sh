#!/usr/bin/env bash
# Fetches the W3C SPARQL 1.0 and 1.1 test suites (repository w3c/rdf-tests) into data/rdf-tests, at revision REVISION.
# Only the folders of the SPARQL suites are downloaded. The data/ folder is not under version control.
# The expected reports in reports/ hold for this revision: the manifests of the repository change often, and with them
# the numbers of the conformance suite. The full verification, on a workstation or on the platform
# (scripts/platform/verify_on_platform.sh), reads the suites this script fetches.
set -euo pipefail
REVISION=7b5afb91857a9c282c03d2e45d3f76485797c901
# Each git call to the remote gives up once it has moved less than 1 KiB per second for 60 s: a server that stops
# answering fails here.
export GIT_HTTP_LOW_SPEED_LIMIT=1024 GIT_HTTP_LOW_SPEED_TIME=60
cd "$(dirname "$0")"
mkdir -p data
rm -rf data/rdf-tests
git clone -q --depth 1 --filter=blob:none --sparse https://github.com/w3c/rdf-tests.git data/rdf-tests
git -C data/rdf-tests sparse-checkout set sparql/sparql10 sparql/sparql11
git -C data/rdf-tests fetch -q --depth 1 origin "$REVISION"
git -C data/rdf-tests checkout -q "$REVISION"
if [ "$(git -C data/rdf-tests rev-parse HEAD)" != "$REVISION" ]; then
  echo "the W3C suites are not at revision $REVISION" >&2
  exit 1
fi
echo "suites in data/rdf-tests, revision $REVISION"
