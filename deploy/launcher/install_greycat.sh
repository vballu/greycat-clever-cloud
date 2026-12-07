#!/usr/bin/env bash
# Installs GreyCat (binary and std) and the Explorer (web interface on /explorer/), then compiles the project.
# By default, the versions are those in project.gcl: the ones the repository is tested with.
# GREYCAT_VERSION: version of GreyCat and std, in the form 8.4.666-stable, or "latest" for the latest stable version.
#   Default: the one in @library("std", …) in project.gcl.
# GREYCAT_EXPLORER_VERSION: version of the Explorer, same form. Default: the one in @library("explorer", …).
# A given version, or "latest", rewrites its line in project.gcl. A default version leaves it as it is.
# GREYCAT_ARCH: x64-linux on a Linux server (the default), arm64-apple on a macOS workstation (tests only, no data).
#
# Each archive is checked against its SHA-256 checksum, written in scripts/greycat_checksums.txt, or in the file the
# project names (scripts/project.sh, PROJECT_CHECKSUMS_FILE: a path inside the server folder, holding at least one
# checksum; otherwise the installation stops, GREYCAT_TEST_ALLOW_UNLISTED_CHECKSUM=1 included). get.greycat.io publishes
# none (no .sha256, no checksum list, no signature; its file listing gives only sizes and dates). The repository's
# checksums are therefore those of the archives of the versions in project.gcl, downloaded and recorded once, for each
# platform in use. An archive whose checksum differs stops the installation. A version with no known checksum (another
# version, or "latest" when it answers with a new version) also stops the installation, unless
# GREYCAT_TEST_ALLOW_UNLISTED_CHECKSUM=1, which accepts it and logs a warning: keep this for tests, and add the checksum
# to the file once the version is adopted.
set -euo pipefail
# The script moves into the server folder, whatever folder it is started from: otherwise, started elsewhere, it would
# delete `bin` in the current folder.
cd "$(dirname "$0")/.."
ARCH="${GREYCAT_ARCH:-x64-linux}"
BASE="https://get.greycat.io/files"
FORM='^[0-9]+\.[0-9]+\.[0-9]+-stable$'
# A PROJECT_ declaration comes only from scripts/project.sh, never from the environment (see run.sh): such a variable
# stops the installation before project.sh is read. Otherwise a PROJECT_CHECKSUMS_FILE set in the environment would
# choose the accepted checksums.
while IFS= read -r name; do
  echo "$name is in the environment: a PROJECT_ declaration comes only from scripts/project.sh, never from an application setting. Remove it from the environment. Nothing is installed" >&2
  exit 1
done < <(compgen -e | grep -E '^PROJECT_' || true)
# The GREYCAT_ settings: the four of this script, and the others that run.sh accepts at start-up (the build of an
# application runs in the environment of its start-up). Any other GREYCAT_ name, such as a misspelt GREYCAT_VERSON,
# would be ignored and the pinned version installed in its place: it stops the installation, with its name, never its
# value. This list is the GREYCAT_SETTINGS of run.sh (test_install_greycat.py checks that both are the same).
ACCEPTED=" GREYCAT_REQUEST_TTL GREYCAT_WORKERS GREYCAT_WORKERS_SMALL GREYCAT_WORKERS_LARGE GREYCAT_CACHE_RATIO_SMALL
  GREYCAT_CACHE_RATIO_LARGE GREYCAT_METRICS GREYCAT_VALIDITY GREYCAT_LOG
  GREYCAT_VERSION GREYCAT_EXPLORER_VERSION GREYCAT_ARCH GREYCAT_TEST_ALLOW_UNLISTED_CHECKSUM "
ACCEPTED="${ACCEPTED//$'\n'/ }"
while IFS= read -r name; do
  case "$ACCEPTED" in *" $name "*) continue ;; esac
  echo "$name: GreyCat setting unknown to the launcher (typo?). Accepted GREYCAT_ settings:${ACCEPTED% }. Nothing is installed" >&2
  exit 1
done < <(compgen -e | grep -E '^GREYCAT_' || true)
# what is specific to the project: PROJECT_CHECKSUMS_FILE, the checksums file if it is not the launcher's own
source ./scripts/project.sh
PRINTS="${PROJECT_CHECKSUMS_FILE:-scripts/greycat_checksums.txt}"
if ! [[ "$PRINTS" =~ ^[A-Za-z0-9_][A-Za-z0-9._/-]{0,255}$ && "/$PRINTS/" != */../* ]]; then
  echo "scripts/project.sh, PROJECT_CHECKSUMS_FILE: '$PRINTS' is not a path inside the server folder. Nothing is installed." >&2
  exit 1
fi
# the single reader of switches: a value other than 1, 0 or nothing stops everything (code 2), before any download
source ./scripts/switch.sh
unchecked=0
if switch GREYCAT_TEST_ALLOW_UNLISTED_CHECKSUM; then unchecked=1; fi
# A test setting, like the GC_TEST_ ones of run.sh: on the platform (INSTANCE_ID, set by Clever Cloud;
# KUBERNETES_SERVICE_HOST, set in the pod), it would let an archive without a known checksum into production.
if [ "$unchecked" = 1 ] && [ -n "${INSTANCE_ID:-}${KUBERNETES_SERVICE_HOST:-}" ]; then
  echo "GREYCAT_TEST_ALLOW_UNLISTED_CHECKSUM: test setting, refused on the platform (INSTANCE_ID or KUBERNETES_SERVICE_HOST is set): remove it, and add the checksum of the version to $PRINTS. Nothing is installed" >&2
  exit 1
fi
case "$ARCH" in
  x64-linux|arm64-apple|x64-apple) ;;
  *) echo "GREYCAT_ARCH: '$ARCH' is not a GreyCat platform (x64-linux, arm64-apple, x64-apple)" >&2; exit 1 ;;
esac

# pinned <library>: the version project.gcl pins for it
pinned() {
  sed -n -E "s/^@library\(\"$1\", \"([^\"]+)\"\);.*/\1/p" project.gcl | head -n 1
}

# resolve <setting> <library> <folder on get.greycat.io> <requested value>: writes "branch/version", for example
# 8.4/8.4.666-stable. Empty value: the version in project.gcl.
resolve() {
  local name="$1" library="$2" kind="$3" asked="$4" version
  if [ -z "$asked" ]; then
    version="$(pinned "$library")"
    if ! [[ "$version" =~ $FORM ]]; then
      echo "project.gcl: no readable version for @library(\"$library\", …) ('$version'). Set $name." >&2
      exit 1
    fi
  elif [ "$asked" = latest ]; then
    # "latest" answers, for example, 8.4/8.4.648-stable
    version="$(curl -q -fsSL --retry 3 --connect-timeout 30 --max-time 60 "$BASE/$kind/stable/latest")"
    version="${version#*/}"
    if ! [[ "$version" =~ $FORM ]]; then
      echo "$name=latest: unexpected answer from get.greycat.io ('$version')" >&2
      exit 1
    fi
  else
    version="$asked"
    if ! [[ "$version" =~ $FORM ]]; then
      echo "$name: '$asked' is neither a version of the form 8.4.666-stable nor latest" >&2
      exit 1
    fi
  fi
  echo "${version%.*}/$version"
}

# sha256 <file>: the file's SHA-256 checksum, with sha256sum (Linux) or shasum (macOS)
sha256() {
  if command -v sha256sum > /dev/null; then
    sha256sum "$1" | cut -d ' ' -f 1
  elif command -v shasum > /dev/null; then
    shasum -a 256 "$1" | cut -d ' ' -f 1
  else
    echo "neither sha256sum nor shasum: the archives' checksums cannot be checked. Install one of them" >&2
    exit 1
  fi
}

# checked <path on get.greycat.io> <downloaded file>: the archive's checksum is the repository's, or the archive is
# accepted with no known checksum because GREYCAT_TEST_ALLOW_UNLISTED_CHECKSUM=1 asks for it. Otherwise, stop.
checked() {
  local path="$1" file="$2" want have
  want="$(awk -v p="$path" '$2 == p { print $1; exit }' "$PRINTS")"
  have="$(sha256 "$file")"
  if [ -n "$want" ]; then
    if [ "$have" != "$want" ]; then
      echo "$path: checksum $have, the repository expects $want ($PRINTS). Archive refused, nothing is installed." >&2
      exit 1
    fi
    echo "$path: checksum verified"
    return 0
  fi
  if [ "$unchecked" = 1 ]; then
    echo "$path: no known checksum in $PRINTS, archive accepted without a check (GREYCAT_TEST_ALLOW_UNLISTED_CHECKSUM=1). Checksum found: $have" >&2
    return 0
  fi
  echo "$path: no known checksum in $PRINTS: archive refused, nothing is installed. Keep the versions in project.gcl, or set GREYCAT_TEST_ALLOW_UNLISTED_CHECKSUM=1 for a test, then add the checksum to the file once the version is adopted." >&2
  exit 1
}

[ -f "$PRINTS" ] && [ -r "$PRINTS" ] || { echo "$PRINTS is missing: the GreyCat archives cannot be checked" >&2; exit 1; }
# A file with no checksum at all would check nothing: with GREYCAT_TEST_ALLOW_UNLISTED_CHECKSUM=1, any archive would
# pass. It stops the installation, before any download.
if ! grep -q -E '^[0-9a-f]{64} [^ ]+$' "$PRINTS"; then
  echo "$PRINTS holds no checksum (a line 'SHA-256 checksum, path on get.greycat.io'): the GreyCat archives cannot be checked. Nothing is installed." >&2
  exit 1
fi
CORE="$(resolve GREYCAT_VERSION std core "${GREYCAT_VERSION:-}")"
EXPLORER="$(resolve GREYCAT_EXPLORER_VERSION explorer explorer "${GREYCAT_EXPLORER_VERSION:-}")"
VERSION="${CORE#*/}"
EXPLORER_VERSION="${EXPLORER#*/}"
CORE_PATH="core/stable/${CORE%/*}/$ARCH/$VERSION.zip"
EXPLORER_PATH="explorer/stable/${EXPLORER%/*}/noarch/$EXPLORER_VERSION.zip"
tmp="$(mktemp -d "${TMPDIR:-/tmp}/greycat.XXXXXXXX")"
trap 'rm -rf "$tmp"' EXIT
# --max-time: a stalled download stops the installation instead of holding the build indefinitely
curl -q -fsSL --retry 3 --connect-timeout 30 --max-time 600 -o "$tmp/core.zip" "$BASE/$CORE_PATH"
curl -q -fsSL --retry 3 --connect-timeout 30 --max-time 600 -o "$tmp/explorer.zip" "$BASE/$EXPLORER_PATH"
checked "$CORE_PATH" "$tmp/core.zip"
checked "$EXPLORER_PATH" "$tmp/explorer.zip"
# The archives are unpacked separately: bin and lib are replaced only once both have been fully unpacked.
mkdir "$tmp/new"
unzip -q "$tmp/core.zip" -d "$tmp/new"
unzip -q "$tmp/explorer.zip" -d "$tmp/new"
if [ ! -x "$tmp/new/bin/greycat" ] || [ ! -d "$tmp/new/lib/std" ] || [ ! -d "$tmp/new/lib/explorer" ]; then
  echo "the archives do not contain bin/greycat, lib/std and lib/explorer: nothing is installed" >&2
  exit 1
fi
rm -rf bin lib/std lib/explorer
mkdir -p lib
mv "$tmp/new/bin" bin
mv "$tmp/new/lib/std" lib/std
mv "$tmp/new/lib/explorer" lib/explorer
printf "std=%s\nexplorer=%s\n" "$VERSION" "$EXPLORER_VERSION" > lib/installed
# project.gcl is rewritten only for a requested version: the default version is already there
if [ -n "${GREYCAT_VERSION:-}" ]; then
  sed -i.bak -E "s/@library\(\"std\", \"[^\"]+\"\)/@library(\"std\", \"$VERSION\")/" project.gcl
fi
if [ -n "${GREYCAT_EXPLORER_VERSION:-}" ]; then
  sed -i.bak -E "s/@library\(\"explorer\", \"[^\"]+\"\)/@library(\"explorer\", \"$EXPLORER_VERSION\")/" project.gcl
fi
rm -f project.gcl.bak
echo "GreyCat $VERSION, Explorer $EXPLORER_VERSION"
bin/greycat --version
bin/greycat build
