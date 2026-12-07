#!/usr/bin/env bash
# Build, started from the server folder: installs GreyCat, compiles, then runs the GCL tests on the target machine. A
# failing test stops the deployment before GreyCat starts.
# The tests write to the local gcdata of the build folder, never to the persistent storage: run.sh links gcdata to the
# storage only at start-up, and this local gcdata is deleted after the tests.
# The tests also leave one folder per test account (automate, root…) in files/: it is deleted after the tests,
# otherwise GreyCat refuses on first start to create an account whose folder exists, and the launcher stops.
# Nothing counts as a success unless it is one. A build whose tests did not run (zero tests, or a summary missing
# from the output) fails just like a build with a failing test.
# What is specific to the project comes from scripts/project.sh: PROJECT_BUILD_HOOK, a script in the server folder run
# before the tests, such as a script that writes tests that git does not track.
# Without it, nothing runs before the tests.
set -euo pipefail
# A PROJECT_ declaration comes only from scripts/project.sh, never from the environment (see run.sh): such a variable
# stops the build before project.sh is read.
while IFS= read -r name; do
  echo "$name is in the environment: a PROJECT_ declaration comes only from scripts/project.sh, never from an application setting. Remove it from the environment. Nothing is built" >&2
  exit 1
done < <(compgen -e | grep -E '^PROJECT_' || true)
source ./scripts/project.sh
# The hook is checked before installation: a path outside the server folder, or a script that is missing or not
# executable, stops the build before any download.
hook="${PROJECT_BUILD_HOOK-}"
if [ -n "$hook" ]; then
  if ! [[ "$hook" =~ ^[A-Za-z0-9_][A-Za-z0-9._/-]{0,255}$ && "/$hook/" != */../* ]]; then
    echo "scripts/project.sh, PROJECT_BUILD_HOOK: '$hook' is not a path inside the server folder, stopping" >&2
    exit 1
  fi
  if [ ! -f "$hook" ] || [ ! -x "$hook" ]; then
    echo "scripts/project.sh, PROJECT_BUILD_HOOK: $hook is not an executable script in the server folder, stopping" >&2
    exit 1
  fi
fi
./scripts/install_greycat.sh
for left in gcdata files; do
  if [ -e "$left" ]; then
    echo "$left exists before the tests, stopping: the build starts from a folder with no GreyCat storage or files" >&2
    exit 1
  fi
done
# the project's hook, before the tests
if [ -n "$hook" ]; then
  "./$hook"
fi
out="$(mktemp "${TMPDIR:-/tmp}/construction.XXXXXXXX")"
trap '/bin/rm -f "$out"' EXIT
bin/greycat test 2>&1 | tee "$out"
# GreyCat's summary: "tests success: 574, failed: 0, skipped: 0". A skipped GCL test is not a passed one: any skipped
# test, like a summary without the count of skipped tests, stops the build.
counts="$(sed -n -E 's/.*tests success: ([0-9]+), failed: ([0-9]+), skipped: ([0-9]+).*/\1 \2 \3/p' "$out" | tail -n 1)"
read -r passed failed skipped <<< "${counts:-0 0 0}"
if [ -z "$counts" ] || [ "$passed" = 0 ] || [ "$failed" != 0 ] || [ "$skipped" != 0 ]; then
  echo "build stopped: the GreyCat tests did not all run and pass (summary: '${counts:-missing}'). Read the output above." >&2
  exit 1
fi
rm -rf gcdata files
