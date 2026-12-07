#!/usr/bin/env bash
# CC_RUN_COMMAND of the GreyCat application: checks what belongs to the platform, then hands over to the launcher in
# deploy/linux/server/scripts/run.sh, which holds the store lock, sets the accounts and starts GreyCat.
# This script checks, and nothing else:
#   - one instance (INSTANCE_NUMBER);
#   - program/ is at PROGRAM_COMMIT when the program comes from a repository of its own;
#   - every account of PROGRAM_ACCOUNTS (account:role:setting) has its password: the launcher leaves out an account
#     without one, without a word;
#   - the FS Bucket is mounted on deploy/linux/store/, the folder of the store (GC_STORE_DIR, set here).
set -euo pipefail
cd "$(dirname "$0")/.."
source clevercloud/common.sh

role greycat
single_instance
if [ -n "${PROGRAM_REPOSITORY:-}" ]; then at_commit program PROGRAM "${PROGRAM_COMMIT:-}"; fi
[ -x server/scripts/run.sh ] || die "server/scripts/run.sh is missing: the build did not assemble the server folder"
for item in ${PROGRAM_ACCOUNTS:-}; do
  password="${item##*:}"
  [ -n "${!password:-}" ] || die "$password is not set: the account ${item%%:*} would not be created"
done
unset item password
mounted "$PWD/store"
[ -z "${GC_STORE_DIR+x}" ] || die "GC_STORE_DIR is set: this script sets it on the FS Bucket, remove it from the environment"

# Everything the launcher keeps lives in GC_STORE_DIR, on the FS Bucket: the store itself in gcdata/, its lock, its
# markers and logs, files/ and the GreyCat archives (backups/).
export GC_STORE_DIR="$PWD/store"

# The read credentials of the program served the build only.
unset PROGRAM_AUTHENTICATION
exec ./server/scripts/run.sh
