#!/usr/bin/env bash
# Gives a program folder of this repository the launcher, for a run on this machine (tests, local walkthrough):
#
#   scripts/link_launcher.sh FOLDER...
#
# FOLDER/scripts/ receives a symbolic link to each script of deploy/launcher and to its greycat_checksums.txt, so that
# an edit of the launcher reaches every local run at once, and project.sh: FOLDER/hooks/project.sh when the program has
# one (the triple store: extensions/sparql/server), else deploy/launcher/project.sh, which takes the declarations from
# the PROGRAM_* settings, none by default. GreyCat is then installed with FOLDER/scripts/install_greycat.sh, run from
# FOLDER.
# FOLDER/scripts/ is ignored by git: a deployment assembles its server folder from deploy/launcher itself
# (deploy/linux/clevercloud/build.sh), and refuses a program folder that holds scripts/.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"

fail() {
  echo "link_launcher: $*" >&2
  exit 1
}

[ $# -gt 0 ] || fail "usage: scripts/link_launcher.sh FOLDER... (a folder of a program, holding project.gcl)"
for folder in "$@"; do
  [ -f "$folder/project.gcl" ] || fail "$folder holds no project.gcl: name the folder of a program"
  folder="$(cd "$folder" && pwd)"
  case "$folder/" in
    "$ROOT"/*) ;;
    *) fail "$folder is not inside this repository ($ROOT)" ;;
  esac
  if [ -e "$folder/scripts" ] && [ -n "$(git -C "$ROOT" ls-files -- "$folder/scripts")" ]; then
    fail "$folder/scripts holds files tracked by git: a program keeps its own files elsewhere (hooks/)"
  fi
  rm -rf "$folder/scripts"
  mkdir "$folder/scripts"
  for file in "$ROOT"/deploy/launcher/*.sh "$ROOT/deploy/launcher/greycat_checksums.txt"; do
    [ "$(basename "$file")" != project.sh ] || continue
    ln -s "$file" "$folder/scripts/$(basename "$file")"
  done
  if [ -f "$folder/hooks/project.sh" ]; then
    ln -s "$folder/hooks/project.sh" "$folder/scripts/project.sh"
  else
    ln -s "$ROOT/deploy/launcher/project.sh" "$folder/scripts/project.sh"
  fi
  echo "launcher linked in ${folder#"$ROOT"/}/scripts"
done
