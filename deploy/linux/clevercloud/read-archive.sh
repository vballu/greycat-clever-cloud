#!/usr/bin/env bash
# read-archive.sh ARCHIVE: writes ARCHIVE on the standard output once its SHA-256 matches ARCHIVE.sha256, for
# restic backup --stdin-from-command. A checksum that does not match fails: restic then writes no snapshot.
set -euo pipefail
[ $# -eq 1 ] || { echo "usage: read-archive.sh ARCHIVE" >&2; exit 2; }
archive="$1"
[ -f "$archive" ] && [ -f "$archive.sha256" ] || { echo "ERROR: $archive or its checksum file is missing" >&2; exit 1; }
want="$(head -n 1 "$archive.sha256")"
[[ "$want" =~ ^[0-9a-f]{64}$ ]] || { echo "ERROR: $archive.sha256 does not hold a SHA-256 checksum" >&2; exit 1; }
echo "$want  $archive" | sha256sum -c - > /dev/null 2>&1 || { echo "ERROR: $archive does not match its checksum: not sent" >&2; exit 1; }
exec cat "$archive"
