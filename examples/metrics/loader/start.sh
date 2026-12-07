#!/usr/bin/env bash
# Start of the loader application: runs the task TASK against the GreyCat TARGET_NAME.
# TASK: prepare or load; empty, the application waits without doing anything.
# A minimal HTTP server answers the health check of Clever Cloud. If the task fails, it stays in place: no restart in
# a loop, the failure is in the logs of the application. This is the only exception to the fail-fast rule (each step
# stops at the first error): an application that stops is started again by the platform, which would run the task
# again. An unknown task stops everything before anything runs (code 1).
set -euo pipefail
# Clever Cloud runs the start command from the root of the repository, not from APP_FOLDER: the script moves to its
# own folder.
cd "$(dirname "$0")"
case "${TASK:-}" in
  prepare) script=prepare.py ;;
  load) script=loader.py ;;
  "") echo "no task requested" ; script="" ;;
  *) echo "unknown task: $TASK. Tasks: prepare, load. Nothing runs." >&2
     exit 1 ;;
esac
# The health check of the platform gets an empty folder of its own: without it, it would serve the whole of /tmp on
# the public port 8080, file listing included.
mkdir -p work/health
python3 -m http.server 8080 --directory work/health > /dev/null 2>&1 &
if [ -n "$script" ]; then
  echo "task $TASK on ${TARGET_NAME:-?}"
  # the packages of pyproject.toml, at the versions and hashes of uv.lock (--locked: uv.lock must follow pyproject.toml)
  if uv run --python 3.15 --locked python "$script"; then
    echo "task $TASK done"
  else
    echo "task $TASK failed" >&2
  fi
fi
wait
