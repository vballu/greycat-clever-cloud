#!/usr/bin/env bash
# assemble.sh PROGRAM SERVER: makes the server folder SERVER from the program folder PROGRAM (the folder of its
# project.gcl) and the launcher of this folder. deploy/linux and deploy/cke both start GreyCat this way:
#   1. the program, copied without its .git. A program that holds a name the launcher or GreyCat uses in the server
#      folder (README.md, "The launcher contract"), or a webroot that is a link or holds one, is refused: GreyCat serves
#      webroot/ to anyone and follows links there;
#   2. scripts/: the files of the launcher (README.md, "The launcher contract") and project.sh, which hands the
#      PROGRAM_* settings of the deployment to the launcher.
# SERVER is replaced. Nothing is fetched and nothing is built: the caller runs SERVER/scripts/build.sh, then
# SERVER/scripts/run.sh.
set -euo pipefail

die() {
  echo "ERROR: $*" >&2
  exit 1
}

# The files of the launcher that server/scripts/ receives, besides project.sh.
LAUNCHER_FILES="build.sh install_greycat.sh greycat_checksums.txt run.sh lock.sh alive.sh switch.sh warmup.sh"
# The names that the launcher and GreyCat use in the server folder. gcdata.* is a pattern.
RESERVED="scripts bin lib/std lib/explorer lib/installed gcdata gcdata.* store webroot/ready files .env"

[ $# = 2 ] || die "usage: assemble.sh PROGRAM SERVER"
launcher="$(cd "$(dirname "$0")" && pwd)"
program="$1"
server="$2"

[ -f "$program/project.gcl" ] || die "$program/project.gcl is missing: PROGRAM is the folder of the project.gcl of the program"
program="$(cd "$program" && pwd)"
mkdir -p "$(dirname "$server")"
server="$(cd "$(dirname "$server")" && pwd)/$(basename "$server")"
case "$server/" in
  "$program"/*) die "the server folder $server lies in the program folder" ;;
esac
case "$program/" in
  "$server"/*) die "the program folder $program lies in the server folder, which is replaced" ;;
esac

if [ -L "$program/webroot" ] || { [ -e "$program/webroot" ] && [ ! -d "$program/webroot" ]; }; then
  die "the program holds webroot, which is not a plain folder: GreyCat serves webroot/ to anyone, and the launcher refuses to start on it; make it a folder or remove it"
fi
if [ -d "$program/webroot" ]; then
  link="$(find "$program/webroot" -type l -print -quit)"
  [ -z "$link" ] || die "the program holds the symbolic link ${link#"$program"/}: GreyCat would serve its target to anyone, and the launcher refuses to start on it; remove it"
fi
for name in $RESERVED; do
  for path in "$program"/$name; do
    if [ -e "$path" ] || [ -L "$path" ]; then
      die "the program holds ${path#"$program"/}, which the launcher or GreyCat uses in the server folder: rename or remove it"
    fi
  done
done

rm -rf "$server"
mkdir "$server"
cp -R "$program/." "$server/"
rm -rf "$server/.git"
mkdir "$server/scripts"
for name in $LAUNCHER_FILES project.sh; do
  cp "$launcher/$name" "$server/scripts/"
done

# Every file that the copied scripts load or name outside comments (scripts/<file>, "$(dirname "$0")/<file>",
# "$here/<file>") is in scripts/: a launcher file missing from LAUNCHER_FILES stops here, with its name, instead of
# every start. project.sh is left out: it names files of the program.
# shellcheck disable=SC2016  # the pattern matches the text $0 and $here, not their values
named="$(find "$server/scripts" -maxdepth 1 -type f -name '*.sh' ! -name project.sh -exec grep -hv '^[[:space:]]*#' {} + \
  | grep -oE '(scripts|\(dirname "\$0"\)|\$here)/[A-Za-z0-9_][A-Za-z0-9_.-]*[A-Za-z0-9_]' \
  | sed -E 's|.*/||' | sort -u)" || true
for name in $named; do
  [ -f "$server/scripts/$name" ] || die "the launcher loads scripts/$name, which assemble.sh does not copy: add it to LAUNCHER_FILES and to README.md"
done
echo "server folder $server assembled from $program"
