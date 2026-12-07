#!/usr/bin/env bash
# CC_BUILD_COMMAND of the applications of deploy/linux, by role (SCENARIO_ROLE). Work folders lie in deploy/linux.
#   greycat  assembles deploy/linux/server/ with deploy/launcher/assemble.sh, from the program: PROGRAM_FOLDER of this
#            repository, or of PROGRAM_REPOSITORY at PROGRAM_COMMIT (fetched into program/). Then runs the build of
#            the launcher in it: GreyCat installed from archives checked by their SHA-256, the build hook of the program
#            if it declares one, the program compiled, its GCL tests run. A failed test, or no test at all, stops the
#            deployment;
#   backup   installs the restic release RESTIC_VERSION, after checking its archive against RESTIC_SHA256.
set -euo pipefail
cd "$(dirname "$0")/.."
source clevercloud/common.sh

case "${SCENARIO_ROLE:-}" in
  greycat)
    folder="${PROGRAM_FOLDER:-}"
    [[ "$folder" =~ ^[A-Za-z0-9._][A-Za-z0-9._/-]*$ ]] || die "PROGRAM_FOLDER is not a relative path"
    case "/$folder/" in
      */../*) die "PROGRAM_FOLDER goes out of its repository (..)" ;;
    esac
    if [ -n "${PROGRAM_REPOSITORY:-}" ]; then
      fetch_commit program PROGRAM "$PROGRAM_REPOSITORY" "${PROGRAM_COMMIT:-}" "${PROGRAM_AUTHENTICATION:-}"
      echo "program at ${PROGRAM_COMMIT}, folder $folder"
      source="program/$folder"
    else
      [ -z "${PROGRAM_COMMIT:-}" ] || die "PROGRAM_COMMIT is set without PROGRAM_REPOSITORY"
      # The same list as the validation of program.folder (variables.tf): the root holds no program, deploy/ holds the
      # work folders of this application, scripts/, tests/ and docs/ belong to the repository.
      case "${folder%%/*}" in
        .|deploy|scripts|tests|docs) die "PROGRAM_FOLDER \"$folder\" is not a folder of a program in this repository, such as examples/hello" ;;
      esac
      echo "program in the folder $folder of this repository"
      source="../../$folder"
    fi
    ../launcher/assemble.sh "$source" server
    # The read token served the fetch only: the build of the launcher and the tests never see it.
    unset PROGRAM_AUTHENTICATION
    cd server
    exec ./scripts/build.sh
    ;;
  backup)
    : "${RESTIC_VERSION:?RESTIC_VERSION is not set}"
    : "${RESTIC_SHA256:?RESTIC_SHA256 is not set}"
    # The pattern of restic_release.version in variables.tf: restic 0.17.0 or a later 0.x release.
    [[ "$RESTIC_VERSION" =~ ^0\.(1[7-9]|[2-9][0-9])\.[0-9]+$ ]] \
      || die "RESTIC_VERSION is not 0.17.0 or a later 0.x release, such as 0.20.0 (restic_release.version of the module)"
    [[ "$RESTIC_SHA256" =~ ^[0-9a-f]{64}$ ]] || die "RESTIC_SHA256 is not a SHA-256 checksum"
    # The tests alone set SCENARIO_TEST_RESTIC_DOWNLOAD_BASE, to a local folder of releases.
    base="${SCENARIO_TEST_RESTIC_DOWNLOAD_BASE:-https://github.com/restic/restic/releases/download}"
    archive="restic_${RESTIC_VERSION}_linux_amd64.bz2"
    work="$(mktemp -d "${TMPDIR:-/tmp}/restic.XXXXXXXX")"
    trap 'rm -rf "$work"' EXIT
    curl -q -sfL --retry 3 --max-time 600 -o "$work/$archive" "$base/v$RESTIC_VERSION/$archive" || die "$archive cannot be downloaded"
    echo "$RESTIC_SHA256  $work/$archive" | sha256sum -c - > /dev/null 2>&1 || die "$archive does not match RESTIC_SHA256, deployment stopped"
    bunzip2 "$work/$archive"
    mkdir -p bin
    install -m 0755 "$work/${archive%.bz2}" bin/restic
    echo "restic $RESTIC_VERSION installed (checksum verified)"
    ;;
  *)
    die "SCENARIO_ROLE is \"${SCENARIO_ROLE:-}\": greycat or backup"
    ;;
esac
