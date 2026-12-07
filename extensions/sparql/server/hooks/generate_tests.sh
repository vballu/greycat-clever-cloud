#!/usr/bin/env bash
# The build hook of the triple store (launcher.build_hook): writes what the GCL tests need and git does not track,
# before they are compiled:
# - src/sparql/number_table_test.gcl, the exact arithmetic table, through extensions/sparql/tools/number_table.py.
#   The script reads only the Python standard library and always writes the same file;
# - generated/word_table.tsv, a copy of extensions/sparql/tools/word_table.tsv, which words_test.gcl reads: the tests
#   read nothing outside the server folder (tests/test_hooks.py).
# Run by the build of the launcher before `bin/greycat test`, and by the greycat step of scripts/verify.sh. Also run it
# before a manual `bin/greycat test`: without it, these tests do not run.
# The server folder is this repository's extensions/sparql/server, or a copy of it assembled inside a checkout of this
# repository (deploy/linux): the script looks for the tools in the folders above it.
# Python: through uv if it is installed, otherwise python3. With neither, the build stops.
set -euo pipefail
cd "$(dirname "$0")/.."
tools=""
folder="$PWD"
while [ "$folder" != / ]; do
  if [ -f "$folder/extensions/sparql/tools/number_table.py" ]; then
    tools="$folder/extensions/sparql/tools"
    break
  fi
  folder="$(dirname "$folder")"
done
if [ -z "$tools" ]; then
  echo "test generation stopped: extensions/sparql/tools/number_table.py is missing from every folder above $PWD (the server folder must sit inside a checkout of this repository)" >&2
  exit 1
fi
if [ ! -f "$tools/word_table.tsv" ]; then
  echo "test generation stopped: $tools/word_table.tsv is missing" >&2
  exit 1
fi
if command -v uv > /dev/null 2>&1; then
  run=(uv run --no-project python "$tools/number_table.py")
elif command -v python3 > /dev/null 2>&1; then
  run=(python3 "$tools/number_table.py")
else
  echo "test generation stopped: neither uv nor python3 is installed, so the arithmetic table cannot be written" >&2
  exit 1
fi
# Written to a temporary file first: a run that fails leaves no half file behind.
"${run[@]}" --print > src/sparql/number_table_test.gcl.part
mv src/sparql/number_table_test.gcl.part src/sparql/number_table_test.gcl
mkdir -p generated
cp "$tools/word_table.tsv" generated/word_table.tsv.part
mv generated/word_table.tsv.part generated/word_table.tsv
