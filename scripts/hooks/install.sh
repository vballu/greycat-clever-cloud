#!/usr/bin/env bash
# Installs the pre-commit and pre-push hooks in the given git repository (this one by default).
# Usage: scripts/hooks/install.sh [folder of a git repository]
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
repo="${1:-$here/../..}"
hooks="$(git -C "$repo" rev-parse --git-common-dir)/hooks"
case "$hooks" in /*) ;; *) hooks="$(cd "$repo" && pwd)/$hooks" ;; esac
for hook in pre-commit pre-push; do
  /bin/cp "$here/$hook" "$hooks/$hook"
  chmod 755 "$hooks/$hook"
done
echo "pre-commit and pre-push hooks installed in $hooks"
