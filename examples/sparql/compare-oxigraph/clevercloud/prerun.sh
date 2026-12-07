#!/usr/bin/env bash
# CC_PRE_RUN_HOOK: installs the tools of the instance in OXIGRAPH_TOOLS (common.sh), each pinned by version and
# SHA-256 checksum. A download whose checksum does not match is never installed, and stops the deployment.
#
#   Oxigraph  OXIGRAPH_VERSION and OXIGRAPH_SHA256 (module variable oxigraph_release): the server and bulk loader.
#   uv        UV_VERSION and UV_SHA256 (common.sh): installs Python PYTHON_VERSION (common.sh, checksums built into
#             uv) and the packages of requirements.txt, each checked against its hash (--require-hashes).
#   restic    RESTIC_VERSION and RESTIC_SHA256 (module variable restic_release), installed only when the backup is on
#             (OXIGRAPH_BACKUP_INTERVAL_HOURS above 0).
#
# Every setting of the module is required: an absent one stops the deployment, with its name. A tool already
# installed at its pinned version is not downloaded again. The tests alone set the OXIGRAPH_TEST_* settings, to
# download from a folder of their own.
set -euo pipefail
cd "$(dirname "$0")"
source ./common.sh

: "${OXIGRAPH_VERSION:?OXIGRAPH_VERSION is not set: oxigraph_release of the module}"
: "${OXIGRAPH_SHA256:?OXIGRAPH_SHA256 is not set: oxigraph_release of the module}"
: "${RESTIC_VERSION:?RESTIC_VERSION is not set: restic_release of the module}"
: "${RESTIC_SHA256:?RESTIC_SHA256 is not set: restic_release of the module}"
: "${OXIGRAPH_BACKUP_INTERVAL_HOURS:?OXIGRAPH_BACKUP_INTERVAL_HOURS is not set: 0 when the backup is off}"
UV_SHA256="${OXIGRAPH_TEST_UV_SHA256:-$UV_SHA256}"
OXIGRAPH_BASE="${OXIGRAPH_TEST_DOWNLOAD_BASE:-https://github.com/oxigraph/oxigraph/releases/download}"
UV_BASE="${OXIGRAPH_TEST_UV_DOWNLOAD_BASE:-https://github.com/astral-sh/uv/releases/download}"
RESTIC_BASE="${OXIGRAPH_TEST_RESTIC_DOWNLOAD_BASE:-https://github.com/restic/restic/releases/download}"
tools="$OXIGRAPH_TOOLS"
mkdir -p "$tools/bin"
work=$(mktemp -d "${TMPDIR:-/tmp}/prerun.XXXXXXXX")
trap 'rm -rf "$work"' EXIT

# fetch URL SHA256 FILE: downloads URL to FILE, and stops the deployment unless its SHA-256 is SHA256. Each attempt
# stops after 600 s: a download that stalls fails instead of holding the deployment.
fetch() {
  curl -q -sfL --retry 3 --max-time 600 -o "$3" "$1"
  echo "$2  $3" | sha256sum -c - >/dev/null 2>&1 || {
    echo "ERROR: $(basename "$1") does not match its pinned SHA-256 checksum, deployment stopped" >&2
    exit 1
  }
}

# 1. Oxigraph
oxigraph="$tools/bin/oxigraph-$OXIGRAPH_VERSION"
if [ -x "$oxigraph" ]; then
  echo "Oxigraph $OXIGRAPH_VERSION already installed"
else
  fetch "$OXIGRAPH_BASE/v$OXIGRAPH_VERSION/oxigraph_v${OXIGRAPH_VERSION}_x86_64_linux_gnu" "$OXIGRAPH_SHA256" "$work/oxigraph"
  install -m 0755 "$work/oxigraph" "$oxigraph"
  echo "Oxigraph $OXIGRAPH_VERSION installed (checksum verified)"
fi
"$oxigraph" --version

# 2. uv, Python and the packages of the loader
uv="$tools/bin/uv-$UV_VERSION"
if [ ! -x "$uv" ]; then
  archive="uv-x86_64-unknown-linux-gnu.tar.gz"
  fetch "$UV_BASE/$UV_VERSION/$archive" "$UV_SHA256" "$work/$archive"
  tar -xzf "$work/$archive" -C "$work"
  install -m 0755 "$work/uv-x86_64-unknown-linux-gnu/uv" "$uv"
  echo "uv $UV_VERSION installed (checksum verified)"
fi
export UV_PYTHON_INSTALL_DIR="$tools/python" UV_CACHE_DIR="$tools/cache" UV_NO_CONFIG=1
venv="$tools/venv"
want="$PYTHON_VERSION $(sha256sum requirements.txt | cut -d' ' -f1)"
if [ -x "$venv/bin/python" ] && [ "$(cat "$venv/.installed" 2>/dev/null)" = "$want" ]; then
  echo "Python $PYTHON_VERSION and the loader packages already installed"
else
  rm -rf "$venv"
  # uv bounds each read only: timeout bounds each whole call, so that a download that trickles stops the deployment.
  timeout 1800 "$uv" venv --quiet --managed-python --python "$PYTHON_VERSION" "$venv"
  timeout 1800 "$uv" pip install --quiet --python "$venv/bin/python" --require-hashes --no-deps -r requirements.txt
  echo "$want" > "$venv/.installed"
  echo "Python $PYTHON_VERSION and the loader packages installed (hashes verified)"
fi

# 3. restic, for the backup only
case "$OXIGRAPH_BACKUP_INTERVAL_HOURS" in
  0) echo "backup off: restic not installed" ;;
  *)
    restic="$tools/bin/restic"
    if [ -x "$restic" ] && [ "$(cat "$restic.installed" 2>/dev/null)" = "$RESTIC_VERSION $RESTIC_SHA256" ]; then
      echo "restic $RESTIC_VERSION already installed"
    else
      archive="restic_${RESTIC_VERSION}_linux_amd64.bz2"
      fetch "$RESTIC_BASE/v$RESTIC_VERSION/$archive" "$RESTIC_SHA256" "$work/$archive"
      "$venv/bin/python" -c 'import bz2, shutil, sys; shutil.copyfileobj(bz2.open(sys.argv[1]), open(sys.argv[2], "wb"))' \
        "$work/$archive" "$work/restic"
      install -m 0755 "$work/restic" "$restic"
      echo "$RESTIC_VERSION $RESTIC_SHA256" > "$restic.installed"
      echo "restic $RESTIC_VERSION installed (checksum verified)"
    fi
    ;;
esac
