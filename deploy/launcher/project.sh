#!/usr/bin/env bash
# shellcheck disable=SC2034  # the PROJECT_* variables are read by the launcher that sources this file
# What belongs to the program, sourced by the scripts of the launcher at build and at start: assemble.sh puts this
# file at server/scripts/project.sh. It hands over the settings that the deployment sets (PROGRAM_*), unchanged. The
# launcher checks every declaration, and stops the build or the start on a wrong one, with its name (README.md, "The
# launcher contract"). An absent declaration takes the neutral value of the launcher.
#   PROGRAM_ACCOUNTS     account:role:setting of its password, one per account (accounts)
#   PROGRAM_ADMIN_ROLE   role of the admin account (admin_role)
#   PROGRAM_START_CHECK  function that says whether main registered everything (start_check)
#   the others           launcher: prefixes, settings, ceilings, ranges, build hook, checksums, files/, warm-up

# The launcher always puts the GreyCat backups in GC_STORE_DIR/backups, on the persistent volume, where the backups of
# the deployment read them: the launcher has no setting to move them.
PROJECT_BACKUPS=1
PROJECT_SETTINGS="GC_BACKUPS_MAX ${PROGRAM_SETTING_NAMES:-}"
PROJECT_SECRETS=""

PROJECT_ACCOUNTS="${PROGRAM_ACCOUNTS:-}"
# No default: the deployment always sets it (admin_role, a choice of the installation); empty, the launcher stops.
PROJECT_ADMIN_ROLE="${PROGRAM_ADMIN_ROLE:-}"
PROJECT_START_CHECK="${PROGRAM_START_CHECK:-}"
PROJECT_PREFIXES="${PROGRAM_PREFIXES:-}"
PROJECT_CEILINGS="${PROGRAM_CEILINGS:-}"
PROJECT_RANGES="${PROGRAM_RANGES:-}"
PROJECT_BUILD_HOOK="${PROGRAM_BUILD_HOOK:-}"
PROJECT_CHECKSUMS_FILE="${PROGRAM_CHECKSUMS_FILE:-}"
PROJECT_FILES_ON_STORE="${PROGRAM_FILES_ON_STORE:-0}"
PROJECT_WARM_UP_FUNCTION="${PROGRAM_WARM_UP_FUNCTION:-}"
PROJECT_WARM_UP_ARGUMENTS="${PROGRAM_WARM_UP_ARGUMENTS:-}"
PROJECT_WARM_UP_ACCOUNT="${PROGRAM_WARM_UP_ACCOUNT:-}"
PROJECT_WARM_UP_PASSWORD="${PROGRAM_WARM_UP_PASSWORD:-}"
PROJECT_WARM_UP_FILE="${PROGRAM_WARM_UP_FILE:-}"
