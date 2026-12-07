#!/usr/bin/env bash
# Init container of the GreyCat pod (greycat.yaml): fetches this repository at CODE_COMMIT, and the program repository
# at PROGRAM_COMMIT when the program lives elsewhere, then assembles the server folder with
# deploy/launcher/assemble.sh, as deploy/linux does, into WORK/assembled. The GreyCat container copies it to a folder
# of its own at each start, so a restart in the same pod builds from a clean folder again.
# The code is fetched, not shipped in a ConfigMap as an archive made on the operator's machine: a ConfigMap holds
# 1 MiB at most, and the code must be the checked commit.
# The read tokens are files of the Secret greycat-read-tokens (code, program), mounted in this
# container only: the GreyCat container never sees them. They go to git through its environment, never on a command
# line.
set -euo pipefail
WORK="${WORK:-/work}"
SECRETS="${SECRETS:-/secrets}"

die() {
  echo "ERROR: $*" >&2
  exit 1
}

# fetch DIR REPOSITORY COMMIT TOKEN_FILE: DIR holds REPOSITORY at COMMIT, and nothing else. Every received object is
# checked, a fetch that hangs stops after 300 s, redirects are not followed.
fetch() {
  local dir="$1" repository="$2" commit="$3" token="$4"
  rm -rf "$dir"
  git init -q "$dir"
  (
    export GIT_TERMINAL_PROMPT=0 GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null
    if [ -s "$token" ]; then
      export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=http.extraHeader
      GIT_CONFIG_VALUE_0="Authorization: Basic $(base64 < "$token" | tr -d '\n')"
      export GIT_CONFIG_VALUE_0
    fi
    timeout 300 git -C "$dir" -c credential.helper= -c http.followRedirects=false -c transfer.fsckObjects=true \
      fetch -q --no-tags --depth 1 "$repository" "$commit"
  ) || die "$commit cannot be fetched from $repository: check the address, the commit and the read token"
  git -C "$dir" -c advice.detachedHead=false checkout -q --detach FETCH_HEAD
  [ "$(git -C "$dir" rev-parse HEAD)" = "$commit" ] || die "$repository gave another commit than $commit"
}

commit_pattern='^[0-9a-f]{40}$'
repository_pattern='^(https|file)://[^[:space:]]+$'
[[ "${CODE_COMMIT:-}" =~ $commit_pattern ]] || die "CODE_COMMIT is not a full commit hash"
[[ "${CODE_REPOSITORY:-}" =~ $repository_pattern ]] || die "CODE_REPOSITORY is not a git address"
folder="${PROGRAM_FOLDER:-}"
[[ "$folder" =~ ^[A-Za-z0-9._][A-Za-z0-9._/-]*$ ]] || die "PROGRAM_FOLDER is not a relative path"
case "/$folder/" in
  */../*) die "PROGRAM_FOLDER goes out of its repository (..)" ;;
esac

fetch "$WORK/code" "$CODE_REPOSITORY" "$CODE_COMMIT" "$SECRETS/code"
if [ -n "${PROGRAM_REPOSITORY:-}" ]; then
  [[ "${PROGRAM_COMMIT:-}" =~ $commit_pattern ]] || die "PROGRAM_COMMIT is not a full commit hash"
  [[ "$PROGRAM_REPOSITORY" =~ $repository_pattern ]] || die "PROGRAM_REPOSITORY is not a git address"
  fetch "$WORK/program" "$PROGRAM_REPOSITORY" "$PROGRAM_COMMIT" "$SECRETS/program"
  program="$WORK/program/$folder"
else
  [ -z "${PROGRAM_COMMIT:-}" ] || die "PROGRAM_COMMIT is set without PROGRAM_REPOSITORY"
  program="$WORK/code/$folder"
fi

"$WORK/code/deploy/launcher/assemble.sh" "$program" "$WORK/assembled"
# The assembled folder holds everything GreyCat needs: the repositories are not kept on the pod.
rm -rf "$WORK/code" "$WORK/program"
echo "server folder assembled: code at $CODE_COMMIT, program $folder${PROGRAM_COMMIT:+ at $PROGRAM_COMMIT}"
