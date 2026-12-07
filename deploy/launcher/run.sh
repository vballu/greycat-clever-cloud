#!/usr/bin/env bash
# Starts GreyCat on its own on 0.0.0.0:8080. Everything it and this script write lives in one folder, GC_STORE_DIR (on a
# persistent disk, mounted before start-up): the database in GC_STORE_DIR/gcdata, the lock and the markers beside it.
# Only one instance per storage: see scripts/lock.sh.
# By default GreyCat cancels any request after 20 s: GREYCAT_REQUEST_TTL raises this to 2 h, more than the long-query
# test (1 h). This file knows nothing about the project: what is specific to it lives in scripts/project.sh (its
# settings, its accounts, its backups).
set -euo pipefail
# An exported CDPATH would make `cd` look for a relative folder elsewhere, and print where it went: the folder of the
# code, and the storage resolved below, would then be another folder, or a path of two lines.
unset CDPATH
# The script can be started from any folder, the repository root included: it moves itself into the server folder.
cd "$(dirname "$0")/.."
# the single reader of switches; they are all read here, before anything is started: an unknown value stops everything
source ./scripts/switch.sh
# the one "is this process alive" function, shared with lock.sh
source ./scripts/alive.sh
# `stop_on MESSAGE…`: the parts of a long message are joined with spaces.
stop_on() {
  echo "$*: start-up stopped, nothing is started" >&2
  exit 1
}
# A PROJECT_ declaration comes only from scripts/project.sh, never from the environment: otherwise an application
# setting could declare an account, a role or a start check that project.sh does not declare. Such a variable stops
# the start before project.sh is read. The launcher refuses it rather than dropping it silently, because whoever set
# it believes it takes effect.
while IFS= read -r name; do
  stop_on "$name is in the environment: a PROJECT_ declaration comes only from scripts/project.sh, never from an application setting. Remove it from this application's environment"
done < <(compgen -e | grep -E '^PROJECT_' || true)
# what is specific to the project: its PROJECT_ declarations (deploy/launcher/README.md, "The launcher contract")
source ./scripts/project.sh

# --- What the project declares (scripts/project.sh) ---------------------------------------------------------------------
# Every declaration is read before anything else: a wrong value stops the start, with its name. A missing declaration
# takes its neutral value, written here. A PROJECT_ variable the launcher does not know (a typo) also stops the start.
DECLARATIONS=" PROJECT_PREFIXES PROJECT_SETTINGS PROJECT_CEILINGS PROJECT_RANGES PROJECT_SECRETS PROJECT_ACCOUNTS
  PROJECT_ADMIN_ROLE PROJECT_START_CHECK PROJECT_BACKUPS PROJECT_FILES_ON_STORE PROJECT_WARM_UP_FUNCTION PROJECT_WARM_UP_ARGUMENTS
  PROJECT_WARM_UP_ACCOUNT PROJECT_WARM_UP_PASSWORD PROJECT_WARM_UP_FILE PROJECT_BUILD_HOOK PROJECT_CHECKSUMS_FILE "
DECLARATIONS="${DECLARATIONS//$'\n'/ }"
while IFS= read -r name; do
  case "$DECLARATIONS" in *" $name "*) continue ;; esac
  stop_on "scripts/project.sh: $name is not a launcher declaration (typo?). Accepted declarations:${DECLARATIONS% }"
done < <(compgen -v | grep -E '^PROJECT_' || true)
PROJECT_PREFIXES="${PROJECT_PREFIXES-}"
PROJECT_SETTINGS="${PROJECT_SETTINGS-}"
PROJECT_CEILINGS="${PROJECT_CEILINGS-}"
PROJECT_RANGES="${PROJECT_RANGES-}"
PROJECT_SECRETS="${PROJECT_SECRETS-}"
PROJECT_ACCOUNTS="${PROJECT_ACCOUNTS-}"
PROJECT_ADMIN_ROLE="${PROJECT_ADMIN_ROLE-admin}"
PROJECT_START_CHECK="${PROJECT_START_CHECK-}"
PROJECT_FILES_ON_STORE="${PROJECT_FILES_ON_STORE-0}"
PROJECT_WARM_UP_FUNCTION="${PROJECT_WARM_UP_FUNCTION-}"
PROJECT_WARM_UP_ARGUMENTS="${PROJECT_WARM_UP_ARGUMENTS-}"
PROJECT_WARM_UP_ACCOUNT="${PROJECT_WARM_UP_ACCOUNT-}"
PROJECT_WARM_UP_PASSWORD="${PROJECT_WARM_UP_PASSWORD-}"
PROJECT_WARM_UP_FILE="${PROJECT_WARM_UP_FILE-}"
# The forms: a GreyCat account or role name, a setting name, a GreyCat function ("module::function" or
# "module::type::function"). None starts with "--", which the greycat command would take for an option.
NAME_FORM='^[a-z][a-z0-9_]{0,63}$'
SETTING_FORM='^[A-Z][A-Z0-9_]{0,127}$'
FUNCTION_FORM='^[A-Za-z_][A-Za-z0-9_]*(::[A-Za-z_][A-Za-z0-9_]*){1,2}$'
# `declared NAME FORM LIST`: every item of LIST, the declaration NAME, has the form FORM.
declared() {
  local item
  for item in $3; do
    [[ "$item" =~ $2 ]] || stop_on "scripts/project.sh, $1: '$item' does not have the expected form"
  done
}
declared PROJECT_SETTINGS "$SETTING_FORM" "$PROJECT_SETTINGS"
declared PROJECT_CEILINGS "$SETTING_FORM" "$PROJECT_CEILINGS"
declared PROJECT_SECRETS "$SETTING_FORM" "$PROJECT_SECRETS"
declared PROJECT_RANGES '^[A-Z][A-Z0-9_]{0,127}:[0-9]{1,12}:[0-9]{1,12}$' "$PROJECT_RANGES"
# The controlled prefixes: GC_, and the project's own. GREYCAT_ has its own list, further down.
PREFIXES="GC_"
for prefix in $PROJECT_PREFIXES; do
  [[ "$prefix" =~ ^[A-Z][A-Z0-9]{0,31}_$ ]] \
    || stop_on "scripts/project.sh, PROJECT_PREFIXES: '$prefix' is not a settings prefix (capitals and digits, then '_')"
  case " GREYCAT_ $PREFIXES " in
    *" $prefix "*) stop_on "scripts/project.sh, PROJECT_PREFIXES: $prefix is already controlled by the launcher, or named twice" ;;
  esac
  PREFIXES="$PREFIXES $prefix"
done
CONTROLLED="^(${PREFIXES// /|})"
# The GC_ settings of any project that the launcher reads, apart from its secrets (SECRETS, further down) and the
# warm-up's. The one list: the check of the password settings (reserved, below) and the check of every setting
# (KNOWN_SETTINGS, further down) both read it.
LAUNCHER_SETTINGS="GC_STORE_DIR GC_PORT GC_CACHE GC_STORE_SIZE GC_LOCK_EXPIRY_SECONDS GC_LOCK_HEARTBEAT_SECONDS
  GC_STOP_TIMEOUT_SECONDS GC_START_TIMEOUT_SECONDS GC_TEST_LOCK_RETRY_SECONDS GC_TEST_MOUNTS_FILE GC_TEST_CLOCK_FILE GC_MAINTENANCE
  GC_ADMIN_ROLE"
# The warm-up's settings and its password setting, accepted only if the project declares a warm-up, but reserved in
# any case.
WARM_UP_NAMES="GC_WARM_UP GC_WARM_UP_FILE GC_WARM_UP_ACCOUNT GC_WARM_UP_QUERY_TIMEOUT_SECONDS"
WARM_UP_PASSWORD_NAME="GC_WARM_UP_PASSWORD"
# `account_parts ITEM`: sets account_name, account_role and account_secret to the account, its role and the setting
# that holds its password, read from an item of PROJECT_ACCOUNTS: "account:setting" (the role is the account name) or
# "account:role:setting". Several accounts can share a role.
account_parts() {
  account_name="${1%%:*}"
  account_secret="${1##*:}"
  account_role="${1#*:}"
  account_role="${account_role%:*}"
  case "$1" in *:*:*) ;; *) account_role="$account_name" ;; esac
}
# Each account once, each password for a single account. admin is the operator's account (GC_ADMIN_PASSWORD), root is
# GreyCat's own.
names=" admin root "
secrets=" GC_ADMIN_PASSWORD GC_RESTORE_URL $PROJECT_SECRETS "
# A password setting is no setting of the launcher, reserved (below, KNOWN_SETTINGS, and the warm-up, declared or not)
# or declared by the project: an account named warm_up would otherwise get GC_WARM_UP_PASSWORD, the warm-up's own, and
# the launcher would read one value for two uses.
# The names of PROJECT_RANGES, also known settings further down (KNOWN_SETTINGS).
RANGE_NAMES=""
for item in $PROJECT_RANGES; do RANGE_NAMES="$RANGE_NAMES ${item%%:*}"; done
reserved=" $LAUNCHER_SETTINGS $WARM_UP_NAMES $WARM_UP_PASSWORD_NAME $PROJECT_SETTINGS $PROJECT_CEILINGS $RANGE_NAMES "
reserved="${reserved//$'\n'/ }"
for item in $PROJECT_ACCOUNTS; do
  account_parts "$item"
  case "$reserved" in
    *" $account_secret "*) stop_on "scripts/project.sh, PROJECT_ACCOUNTS: account $account_name would take its password from $account_secret, a setting the launcher reserves or the project declares: name another password setting" ;;
  esac
  case "$account_secret" in
    GREYCAT_*|PROJECT_*) stop_on "scripts/project.sh, PROJECT_ACCOUNTS: account $account_name would take its password from $account_secret, under a prefix the launcher reserves (GREYCAT_, PROJECT_): name another password setting" ;;
  esac
done
for item in $PROJECT_ACCOUNTS; do
  account_parts "$item"
  if ! [[ "$item" == *:* && "$account_name" =~ $NAME_FORM && "$account_role" =~ $NAME_FORM && "$account_secret" =~ $SETTING_FORM ]]; then
    stop_on "scripts/project.sh, PROJECT_ACCOUNTS: '$item' is neither 'account:setting' nor 'account:role:setting' (account and role in lower case, digits and '_', password setting in capitals)"
  fi
  case "$names" in
    *" $account_name "*) stop_on "scripts/project.sh, PROJECT_ACCOUNTS: account $account_name is named twice, or is admin or root, which the launcher and GreyCat own" ;;
  esac
  case "$secrets" in
    *" $account_secret "*) stop_on "scripts/project.sh, PROJECT_ACCOUNTS: $account_secret is already used by another account or another secret: one password per account" ;;
  esac
  names="$names$account_name "
  secrets="$secrets$account_secret "
done
[[ "$PROJECT_ADMIN_ROLE" =~ $NAME_FORM ]] \
  || stop_on "scripts/project.sh, PROJECT_ADMIN_ROLE must be a role name (lower case, digits, '_')"
if [ -n "$PROJECT_START_CHECK" ] && ! [[ "$PROJECT_START_CHECK" =~ $FUNCTION_FORM ]]; then
  stop_on "scripts/project.sh, PROJECT_START_CHECK must be a GreyCat function, such as module::function"
fi
case "${PROJECT_BACKUPS-}" in
  0|1) ;;
  *) stop_on "scripts/project.sh, PROJECT_BACKUPS must be 0 or 1" ;;
esac
case "$PROJECT_FILES_ON_STORE" in
  0|1) ;;
  *) stop_on "scripts/project.sh, PROJECT_FILES_ON_STORE must be 0 or 1" ;;
esac
# The warm-up exists only if the project declares it (PROJECT_WARM_UP_FUNCTION): its GC_WARM_UP… settings and its
# secret are accepted only then. Each line of its list becomes the function's first argument, followed by the project's
# fixed arguments, written in JSON (true, false, null, numbers, simple strings).
WARM_UP_SETTINGS=""
WARM_UP_SECRET=""
if [ -n "$PROJECT_WARM_UP_FUNCTION" ]; then
  [[ "$PROJECT_WARM_UP_FUNCTION" =~ $FUNCTION_FORM ]] \
    || stop_on "scripts/project.sh, PROJECT_WARM_UP_FUNCTION must be a GreyCat function, such as module::function"
  literal='(true|false|null|-?[0-9]{1,18}|"[A-Za-z0-9_ .:/-]{0,200}")'
  [[ "$PROJECT_WARM_UP_ARGUMENTS" =~ ^($literal(,$literal){0,15})?$ ]] \
    || stop_on "scripts/project.sh, PROJECT_WARM_UP_ARGUMENTS: JSON values separated by commas (true, false, null, whole numbers, simple strings in double quotes)"
  [[ "$PROJECT_WARM_UP_ACCOUNT" =~ $NAME_FORM ]] \
    || stop_on "scripts/project.sh, PROJECT_WARM_UP_ACCOUNT must be the name of the warm-up account"
  if [ -n "$PROJECT_WARM_UP_PASSWORD" ]; then
    case "$secrets" in
      *" $PROJECT_WARM_UP_PASSWORD "*) ;;
      *) stop_on "scripts/project.sh, PROJECT_WARM_UP_PASSWORD must be the password setting of an account in PROJECT_ACCOUNTS, or a secret in PROJECT_SECRETS" ;;
    esac
  fi
  if [ -n "$PROJECT_WARM_UP_FILE" ] && ! [[ "$PROJECT_WARM_UP_FILE" =~ ^[A-Za-z0-9_][A-Za-z0-9._/-]{0,255}$ && "/$PROJECT_WARM_UP_FILE/" != */../* ]]; then
    stop_on "scripts/project.sh, PROJECT_WARM_UP_FILE must be a path inside the server folder"
  fi
  WARM_UP_SETTINGS="$WARM_UP_NAMES"
  WARM_UP_SECRET="$WARM_UP_PASSWORD_NAME"
else
  for name in PROJECT_WARM_UP_ARGUMENTS PROJECT_WARM_UP_ACCOUNT PROJECT_WARM_UP_PASSWORD PROJECT_WARM_UP_FILE; do
    [ -z "${!name}" ] || stop_on "scripts/project.sh: $name is set without PROJECT_WARM_UP_FUNCTION, the warm-up function"
  done
fi
unset names secrets prefix literal reserved

# --- Secrets kept out of every environment ------------------------------------------------------------------------------
# `unset` removes a variable for the programs started afterwards, but the kernel keeps the process's initial
# environment: `ps eww` and /proc/PID/environ show it for the process's whole life, and every subshell (the watcher,
# which lives as long as GreyCat; the warm-up) is a copy of it. The script therefore reads the secrets once, here,
# removes them from its environment and restarts itself (`exec`: same process ID). The restarted process starts from an
# environment that no longer holds them, and receives them on descriptor 4, read and then closed. No process in the
# tree, run.sh included, carries them. printf is a shell builtin: nothing secret ever appears on a command line.
SECRETS="GC_ADMIN_PASSWORD GC_RESTORE_URL $WARM_UP_SECRET $PROJECT_SECRETS"
for item in $PROJECT_ACCOUNTS; do SECRETS="$SECRETS ${item##*:}"; done
RELAUNCH=--secrets-on-descriptor-4
if [ "${1:-}" != "$RELAUNCH" ]; then
  if [ $# -gt 0 ]; then stop_on "run.sh takes no arguments: its settings come from the environment"; fi
  for name in $SECRETS; do
    if [ -n "${!name:-}" ]; then printf -v "secret_$name" '%s' "${!name}"; fi
    unset "$name"
  done
  exec "$BASH" ./scripts/run.sh "$RELAUNCH" 4< <(
    for name in $SECRETS; do
      ref="secret_$name"
      if [ -n "${!ref:-}" ]; then printf '%s=%s\0' "$name" "${!ref}"; fi
    done
    printf 'end\0'
  )
fi
shift
[ $# -eq 0 ] || stop_on "run.sh takes no arguments: its settings come from the environment"
for name in $SECRETS; do
  if [ -n "${!name+x}" ]; then stop_on "$name is still in the environment: start run.sh without arguments"; fi
done
received=0
while IFS= read -r -d '' item <&4; do
  if [ "$item" = end ]; then received=1; break; fi
  name="${item%%=*}"
  case " $SECRETS " in
    *" $name "*) printf -v "secret_$name" '%s' "${item#*=}" ;;
    *) stop_on "descriptor 4 carries an unexpected setting: start run.sh without arguments" ;;
  esac
done
exec 4<&-
unset item
[ "$received" = 1 ] || stop_on "run.sh restarted without its secrets (descriptor 4 empty or closed): start run.sh without arguments"
# `value_of NAME`: sets `value` to the secret NAME read at the start, or to nothing
value_of() {
  local ref="secret_$1"
  value="${!ref:-}"
}

# The storage folder: GC_STORE_DIR, or `store` in the server folder (a workstation). It holds the database (`gcdata`)
# and everything the launcher writes beside it, so that a volume mounted on this folder, or above it, holds them all.
store_text="${GC_STORE_DIR:-store}"
# Repeated slashes are joined and trailing slashes dropped before the name is checked: ".//" is ".". A name that
# starts with "-" would be read by `cd` as an option ("-" is the previous folder). The storage folder is also refused
# once resolved if it is the code folder or holds it (below): a link to it, or a path through "..", cannot be seen in
# the text.
while [ "${store_text//\/\//\/}" != "$store_text" ]; do store_text="${store_text//\/\//\/}"; done
while [ "${#store_text}" -gt 1 ] && [ "${store_text%/}" != "$store_text" ]; do store_text="${store_text%/}"; done
case "$store_text" in
  /|.|..|*/.|*/..|-*) stop_on "GC_STORE_DIR must name a storage folder of its own, not '$store_text'" ;;
esac
# Only one instance per storage: the lock refuses the start while another instance is sending heartbeats
# (scripts/lock.sh). After a hard stop, the old instance's lease expires in GC_LOCK_EXPIRY_SECONDS seconds: this
# instance waits its turn, then starts. The lock is a folder in the storage folder, beside the database (LOCK, set
# once GC_STORE_DIR is resolved, below).
LOCK_LIFE="${GC_LOCK_EXPIRY_SECONDS:-90}"
LOCK_EVERY="${GC_LOCK_HEARTBEAT_SECONDS:-1}"
# The lock settings are read before any calculation: decimal integers, within bounds, and consistent
# with each other. The shell would read "0x14" as 20 and "UID" as the variable of that name; an expiry of 0, or one
# shorter than the heartbeat interval, makes a live instance's lease look stale. Better not to start than to
# start alongside another instance. The heartbeat interval is also the time an instance takes to see that another one
# has taken its lock: 5 s at most. The expiry is 6 s at least: the keeper kills what writes once the expiry less 3 s
# has passed without a heartbeat, after the TERM it sends at half the expiry (lock.sh, `keep`).
# Every duration of this script is measured on `clock` (alive.sh), a clock that only moves forward: the heartbeats
# (`renew`, `unrenewed`), the stop bound, the wait for GreyCat at start-up. A correction of the machine's time is then
# never taken for that many seconds gone by. lock.sh's keeper counts on the same clock (LOCK_CLOCK, handed to it); the
# dates written in logs and markers stay the machine's. A clock that cannot be read never gives way to another one:
# every wait then counts as over (a stop goes on to KILL, the start-up wait ends), and the log says why, once.
# `begun` sets `begun` to the start of a wait (0 if the clock cannot be read), `elapsed SINCE` sets `elapsed` to the
# seconds since then.
clock_said=0
clock_lost() {
  if [ "$clock_said" = 0 ]; then
    clock_said=1
    note "the clock ($clock_name) cannot be read: every wait of this launch counts as over"
  fi
}
begun() {
  # shellcheck disable=SC2154  # clock_now is set by clock (alive.sh)
  if clock; then begun="$clock_now"; else begun=0; clock_lost; fi
}
elapsed() {
  if clock; then elapsed=$(( clock_now - $1 )); else elapsed=999999999; clock_lost; fi
}
if ! whole "$LOCK_LIFE" 6 86400; then
  echo "GC_LOCK_EXPIRY_SECONDS must be a whole number of seconds between 6 and 86400, got '$LOCK_LIFE': stopping" >&2
  exit 1
fi
if ! whole "$LOCK_EVERY" 1 5; then
  echo "GC_LOCK_HEARTBEAT_SECONDS must be a whole number of seconds between 1 and 5, got '$LOCK_EVERY': stopping" >&2
  exit 1
fi
if [ $(( LOCK_EVERY * 3 )) -gt "$LOCK_LIFE" ]; then
  echo "GC_LOCK_EXPIRY_SECONDS ($LOCK_LIFE s) must be at least three times GC_LOCK_HEARTBEAT_SECONDS ($LOCK_EVERY s): otherwise a live instance's lease looks stale between two heartbeats. Stopping" >&2
  exit 1
fi
# The lock keeper stops GreyCat (TERM) at half the expiry without a heartbeat that succeeded, and a heartbeat sent every
# interval may take about a second more to come back: half the expiry must cover the interval and 2 s, or a lone keeper
# would stop GreyCat while its heartbeats succeed.
if [ "$LOCK_LIFE" -lt $(( 2 * (LOCK_EVERY + 2) )) ]; then
  echo "GC_LOCK_EXPIRY_SECONDS ($LOCK_LIFE s) must be at least 2 x (GC_LOCK_HEARTBEAT_SECONDS + 2 s) = 2 x ($LOCK_EVERY + 2) = $(( 2 * (LOCK_EVERY + 2) )) s: the lock keeper stops GreyCat at half the expiry without a heartbeat that succeeded. Stopping" >&2
  exit 1
fi
# The stop bound (see `rescue`): how long whatever writes to the storage may take to finish after the stop order,
# before it is killed (KILL). It applies to every orderly stop: a failed start, a platform signal, a lock keeper that
# has gone or can no longer renew the lease. It does not apply once the lease has passed to another instance: whatever
# writes is then killed at once (`overtaken`). Three lock expiries by default.
STOP_MAX="${GC_STOP_TIMEOUT_SECONDS:-$(( LOCK_LIFE * 3 ))}"
if ! whole "$STOP_MAX" "$LOCK_LIFE" 864000; then
  echo "GC_STOP_TIMEOUT_SECONDS must be a whole number of seconds between GC_LOCK_EXPIRY_SECONDS ($LOCK_LIFE) and 864000, got '$STOP_MAX': stopping" >&2
  exit 1
fi
# Retries of the lock acquisition: one attempt every LOCK_RETRY seconds (5 in production), GC_LOCK_EXPIRY_SECONDS /
# LOCK_RETRY + 6 attempts. The test setting GC_TEST_LOCK_RETRY_SECONDS (1 to 5) shortens the interval, and the
# six-attempt margin with it: a second instance gives up within a few seconds in tests instead of about thirty. It stops
# the start on the platform (INSTANCE_ID, set by Clever Cloud; KUBERNETES_SERVICE_HOST, set in the pod), and elsewhere
# it is written to the log: set in production, it would make an instance give up before the lease of an instance stopped
# outright had expired.
LOCK_RETRY=5
if [ -n "${GC_TEST_LOCK_RETRY_SECONDS+x}" ]; then
  if [ -n "${INSTANCE_ID:-}${KUBERNETES_SERVICE_HOST:-}" ]; then
    stop_on "GC_TEST_LOCK_RETRY_SECONDS: test setting, refused on the platform (INSTANCE_ID or KUBERNETES_SERVICE_HOST is set): remove it"
  fi
  if ! whole "$GC_TEST_LOCK_RETRY_SECONDS" 1 5; then
    stop_on "GC_TEST_LOCK_RETRY_SECONDS must be a whole number of seconds between 1 and 5, got '$GC_TEST_LOCK_RETRY_SECONDS'"
  fi
  LOCK_RETRY="$GC_TEST_LOCK_RETRY_SECONDS"
  echo "test setting GC_TEST_LOCK_RETRY_SECONDS: one lock acquisition attempt every $LOCK_RETRY s, instead of 5" >&2
fi
# The test setting GC_TEST_CLOCK_FILE: a file the test moves stands for /proc/uptime (`clock`, alive.sh), for this
# script and for its lock keeper (LOCK_CLOCK). It stops the start on the platform, and elsewhere it is written to the
# log.
if [ -n "${GC_TEST_CLOCK_FILE+x}" ]; then
  if [ -n "${INSTANCE_ID:-}${KUBERNETES_SERVICE_HOST:-}" ]; then
    stop_on "GC_TEST_CLOCK_FILE: test setting, refused on the platform (INSTANCE_ID or KUBERNETES_SERVICE_HOST is set): remove it"
  fi
  LOCK_CLOCK="$GC_TEST_CLOCK_FILE"
  clock_name="$LOCK_CLOCK"
  echo "test setting GC_TEST_CLOCK_FILE: every duration counted on $LOCK_CLOCK, instead of /proc/uptime" >&2
fi
# The LOCK_ settings lock.sh reads. Any other LOCK_ name, a misspelt one for example, would be ignored: it stops the
# start, with its name, never its value. LOCK_MARK is drawn by this script at each launch (further down), whatever the
# environment holds.
LOCK_SETTINGS=" LOCK_INSTANCE LOCK_MARK "
while IFS= read -r name; do
  case "$LOCK_SETTINGS" in *" $name "*) continue ;; esac
  stop_on "$name: lock setting unknown to the launcher (typo?). Accepted LOCK_ settings:${LOCK_SETTINGS% }. Remove it from this application's environment"
done < <(compgen -e | grep -E '^LOCK_' || true)
# The accepted GREYCAT_ settings. GreyCat and the greycat command read many GREYCAT_ settings, and several share their
# names with bridge settings: GREYCAT_USER would have GreyCat serve every unauthenticated request under that account,
# GREYCAT_URL would send the storage's root token to the address it names. Only those in this list get through:
# the GreyCat settings this repository sets, and the installation ones (install_greycat.sh), set on the same
# application. Any other stops the start, with its name, before anything is started.
GREYCAT_SETTINGS=" GREYCAT_REQUEST_TTL GREYCAT_WORKERS GREYCAT_WORKERS_SMALL GREYCAT_WORKERS_LARGE GREYCAT_CACHE_RATIO_SMALL
  GREYCAT_CACHE_RATIO_LARGE GREYCAT_METRICS GREYCAT_VALIDITY GREYCAT_LOG
  GREYCAT_VERSION GREYCAT_EXPLORER_VERSION GREYCAT_ARCH GREYCAT_TEST_ALLOW_UNLISTED_CHECKSUM "
GREYCAT_SETTINGS="${GREYCAT_SETTINGS//$'\n'/ }"
while IFS= read -r name; do
  case "$GREYCAT_SETTINGS" in *" $name "*) continue ;; esac
  case "$name" in
    GREYCAT_USER) why="GreyCat would serve every unauthenticated request under this account. It is the bridge's GreyCat account" ;;
    GREYCAT_URL|GREYCAT_TOKEN) why="the greycat command would send the storage's root token elsewhere, or use another token. It is a bridge or client setting" ;;
    GREYCAT_PASSWORD|GREYCAT_WRITE_USER|GREYCAT_WRITE_PASSWORD) why="it is a bridge setting, not a GreyCat one" ;;
    GREYCAT_UNSECURE) why="GreyCat would serve with no authentication at all" ;;
    GREYCAT_PORT) why="the port is set with GC_PORT" ;;
    GREYCAT_CACHE|GREYCAT_STORE|GREYCAT_BACKUP_PATH|GREYCAT_MAX_BACKUP_FILES) why="run.sh sets it itself (GC_CACHE, GC_STORE_SIZE, the backups folder in the storage folder, GC_BACKUPS_MAX)" ;;
    *) why="a setting run.sh does not accept" ;;
  esac
  stop_on "$name: $why. Remove it from this application's environment. Accepted GREYCAT_ settings:${GREYCAT_SETTINGS% }"
done < <(compgen -e | grep -E '^GREYCAT_' || true)
# GreyCat 8.4.666 also reads the .env file in its current folder, this folder (symbolic link followed, NAME=value
# form), and no other: neither the parent folder's, nor HOME's, nor those of bin/ or lib/. Its GREYCAT_ settings would
# escape the list above: GREYCAT_USER=root there would have every anonymous request served as an administrator.
if [ -e .env ] || [ -L .env ]; then
  stop_on "$PWD/.env: GreyCat would read GREYCAT_ settings from this file, outside run.sh's control. Remove this file from the server folder, and set the settings in the application's environment"
fi
# GreyCat 8.4.666 serves every file under webroot/ without an account, hidden files and subfolders included, and it
# follows symbolic links (a link webroot/ready to ../gcdata/security/token serves the root token; a link to a folder
# serves the whole folder; `..` in the path is refused). A link anywhere in webroot/, or a webroot that is itself a
# link, stops the start-up before anything is started. webroot/ready, the readiness file (see below, after the lock),
# must be a plain file if it exists: the launcher removes it and writes it.
if [ -L webroot ]; then
  stop_on "$PWD/webroot is a symbolic link: GreyCat would serve whatever it points to without an account. Replace it with a plain folder, or remove it"
fi
if [ -e webroot ] && [ ! -d webroot ]; then
  stop_on "$PWD/webroot exists and is not a folder: GreyCat could not serve the readiness file (webroot/ready). Move or remove it"
fi
if [ -d webroot ]; then
  link="$(find webroot -type l -print -quit)" || stop_on "$PWD/webroot could not be read in full (find's message is above): GreyCat serves every file in it without an account. Make it readable"
  if [ -n "$link" ]; then
    stop_on "$PWD/$link is a symbolic link: GreyCat would serve whatever it points to without an account. Remove every symbolic link from webroot/ (find webroot -type l)"
  fi
  unset link
  if [ -e webroot/ready ] && { [ -d webroot/ready ] || [ ! -f webroot/ready ]; }; then
    stop_on "$PWD/webroot/ready exists and is not a plain file: it is the readiness file, which run.sh removes and writes. Remove it"
  fi
fi
# GreyCat's port: 8080 in production. A local test gives another one (GC_PORT), so as never to touch a GreyCat already
# running on the machine.
PORT="${GC_PORT:-8080}"
if ! whole "$PORT" 1 65535; then
  echo "GC_PORT must be a port number between 1 and 65535, got '$PORT': stopping" >&2
  exit 1
fi
export GREYCAT_PORT="$PORT"
# The start wait: 300 s by default. A first start on network storage can take a few minutes: a shorter wait stops such
# a start before GreyCat is ready.
START_WAIT="${GC_START_TIMEOUT_SECONDS:-300}"
if ! whole "$START_WAIT" 1 86400; then
  echo "GC_START_TIMEOUT_SECONDS must be a whole number of seconds between 1 and 86400, got '${GC_START_TIMEOUT_SECONDS:-}': stopping" >&2
  exit 1
fi
# All the other settings are read here, before the lock is acquired: an unknown, misspelt or incomplete setting stops
# the start, with its name and never its value (every step stops at the first error).
# Without this, a misspelt maintenance (GC_MAINTENANCE=defrga) would be logged and GreyCat would then start without it,
# a misspelt size would only be seen by GreyCat, and a misspelt TRIPLESTORE_… ceiling would make every query fail.
# The settings of the controlled prefixes (GC_ and PROJECT_PREFIXES) that this program knows: those of any project,
# then the project's own (project.sh), the warm-up included if the project declares it. A name in PROJECT_RANGES is a
# known setting, even if declared nowhere else (RANGE_NAMES, above); its range is checked further down.
KNOWN_SETTINGS=" $LAUNCHER_SETTINGS $WARM_UP_SETTINGS $SECRETS $PROJECT_SETTINGS $PROJECT_CEILINGS $RANGE_NAMES "
KNOWN_SETTINGS="${KNOWN_SETTINGS//$'\n'/ }"
while IFS= read -r name; do
  case "$KNOWN_SETTINGS" in
    *" $name "*) ;;
    *) stop_on "$name: unknown setting (typo?). The settings are described in the project's settings documentation" ;;
  esac
done < <(compgen -e | grep -E "$CONTROLLED" || true)
# No setting of the controlled prefixes or GREYCAT_ holds a control character. A line break in GC_STORE_DIR would make
# the announcement read wrongly (one line per field): a second launch on another storage would get past the
# announcement, acquire another lock and move the gcdata link under the first GreyCat. The secrets, removed from the
# environment at the restart, are checked further down.
while IFS= read -r name; do
  case "${!name}" in
    *[[:cntrl:]]*) stop_on "$name: a control character (line break, tab) has no place in a setting" ;;
  esac
done < <(compgen -e | grep -E "^(GREYCAT_|${PREFIXES// /|})" || true)
# a switch the project does not know is refused above: when absent, it means "off"
warm_up=0
if switch GC_WARM_UP; then warm_up=1; fi
# The project's ceilings (PROJECT_CEILINGS): whole numbers, 0 included ("no ceiling").
for name in $PROJECT_CEILINGS; do
  value="${!name:-}"
  case "$value" in
    ""|0) ;;
    *) whole "$value" 1 999999999999 || stop_on "$name must be a whole number (a decimal integer, with no leading zero)" ;;
  esac
done
# The project settings with a range of their own (project.sh, PROJECT_RANGES, "name:smallest:largest"): there 0 does
# not mean "no ceiling", and any value outside the range stops the start.
for item in $PROJECT_RANGES; do
  name="${item%%:*}"
  rest="${item#*:}"
  value="${!name:-}"
  if [ -n "$value" ] && ! whole "$value" "${rest%%:*}" "${rest#*:}"; then
    stop_on "$name must be a whole number from ${rest%%:*} to ${rest#*:} (a decimal integer)"
  fi
done
# the sizes GreyCat receives: a number and a unit, such as 200GB
for name in GC_STORE_SIZE GC_CACHE; do
  value="${!name:-}"
  if [ -n "$value" ] && ! [[ "$value" =~ ^[1-9][0-9]{0,5}(KB|MB|GB|TB)$ ]]; then
    stop_on "$name must be a size such as 200GB (a number, then KB, MB, GB or TB)"
  fi
done
# Their defaults, for a first start. The cache is 1GB: GreyCat's own default is three quarters of the memory limit
# (lib/std, skills/reference/cli.md, GreyCat 8.4.666), and 1GB stays below it on any machine with 1.4 GB of memory or
# more, a small instance included. A larger store sets GC_CACHE from its machine's memory.
STORE_SIZE="${GC_STORE_SIZE:-200GB}"
CACHE="${GC_CACHE:-1GB}"
if [ -n "${GC_BACKUPS_MAX:-}" ] && ! whole "$GC_BACKUPS_MAX" 1 1000; then
  stop_on "GC_BACKUPS_MAX must be a whole number of archives between 1 and 1000"
fi
# The secrets hold no control character: a password would break the request body, a link the curl configuration.
for name in $SECRETS; do
  value_of "$name"
  case "$value" in
    *[[:cntrl:]]*) stop_on "$name: a control character has no place in this value" ;;
  esac
done
# an unknown maintenance, or a restore without an archive, does not let GreyCat start without it
case "${GC_MAINTENANCE:-}" in
  ""|defrag) ;;
  restore) [ -n "${secret_GC_RESTORE_URL:-}" ] || stop_on "GC_MAINTENANCE=restore needs GC_RESTORE_URL, the backup link" ;;
  *) stop_on "GC_MAINTENANCE must be defrag, restore or empty" ;;
esac
# The accounts: the admin account's role is a role name, never an option of the greycat command ("--url=…" would send
# the call, and the root token, elsewhere). A wrong value stops the start: otherwise the account would stay as it was,
# and GreyCat would start with an account the operator believes has changed.
if ! [[ "${GC_ADMIN_ROLE:-$PROJECT_ADMIN_ROLE}" =~ $NAME_FORM ]]; then
  stop_on "GC_ADMIN_ROLE must be a role name (lower case, digits, '_')"
fi
# A requested warm-up must be able to run: its list and its password. A failure of its queries, on the other hand,
# stops nothing (see warmup.sh): GreyCat serves in the meantime.
if [ "$warm_up" = 1 ]; then
  [ -f "${GC_WARM_UP_FILE:-$PROJECT_WARM_UP_FILE}" ] || stop_on "GC_WARM_UP=1: the query list GC_WARM_UP_FILE does not exist"
  value=""
  if [ -n "$PROJECT_WARM_UP_PASSWORD" ]; then value_of "$PROJECT_WARM_UP_PASSWORD"; fi
  [ -n "${secret_GC_WARM_UP_PASSWORD:-$value}" ] || stop_on "GC_WARM_UP=1 needs GC_WARM_UP_PASSWORD${PROJECT_WARM_UP_PASSWORD:+ or $PROJECT_WARM_UP_PASSWORD}"
  if [ -n "${GC_WARM_UP_QUERY_TIMEOUT_SECONDS:-}" ] && ! whole "$GC_WARM_UP_QUERY_TIMEOUT_SECONDS" 1 86400; then
    stop_on "GC_WARM_UP_QUERY_TIMEOUT_SECONDS must be a whole number of seconds between 1 and 86400"
  fi
fi
# `shape VALUE`: sets `chars` to the number of characters in the value and `distinct` to the number of different
# characters, whatever the locale. `${#value}` counts bytes under the C locale, which the platform does not guarantee:
# eleven "€" (33 bytes) would pass the 32 rule. The text is read byte by byte (C locale, local to the function): a
# character starts at every byte that is not a UTF-8 continuation byte (80 to BF).
shape() {
  local LC_ALL=C value="$1" i byte current="" seen=$'\001'
  chars=0
  distinct=0
  for (( i = 0; i < ${#value}; i++ )); do
    byte="${value:i:1}"
    case "$byte" in
      [$'\x80'-$'\xbf']) current="$current$byte"; continue ;;
    esac
    counted
    current="$byte"
  done
  counted
}
# the character `current` is counted, and recorded if not seen before (a password has no control character)
counted() {
  [ -n "$current" ] || return 0
  chars=$(( chars + 1 ))
  case "$seen" in
    *$'\001'"$current"$'\001'*) ;;
    *) seen="$seen$current"$'\001'; distinct=$(( distinct + 1 )) ;;
  esac
}
# Logging in to GreyCat (runtime::Identity::login) has no throttle, and GreyCat cannot throttle on its own; a short
# password can be guessed there. A password of fewer than 32 characters, or with fewer than 8 different characters
# (32 times "a" does not pass), stops the start, with the setting's name, never its value.
PASSWORDS="GC_ADMIN_PASSWORD"
for item in $PROJECT_ACCOUNTS; do PASSWORDS="$PASSWORDS ${item##*:}"; done
for name in $PASSWORDS; do
  value_of "$name"
  [ -n "$value" ] || continue
  shape "$value"
  if [ "$chars" -lt 32 ]; then
    stop_on "$name is shorter than 32 characters: GreyCat does not throttle password attempts. Generate one with 'openssl rand -hex 32'"
  fi
  if [ "$distinct" -lt 8 ]; then
    stop_on "$name has fewer than 8 different characters: it can be guessed. Generate one with 'openssl rand -hex 32'"
  fi
done
unset value

# --- One code folder, one storage ---------------------------------------------------------------------------------------
# GreyCat reads and writes its storage through the `gcdata` link in the code folder; the lock protects the storage. A
# second launch in the same folder, on another storage, that rewrote the link before its checks would have the first
# GreyCat write into the second one's storage, each under its own lock. Two rules:
# - each launch announces itself in this folder (file gcdata.launcher.<pid>.<random>: the code folder, the storage, then
#   the process IDs of whatever writes) before touching anything, and reads the others' announcements. A live launch on
#   another storage stops this one. On the same storage, the storage lock decides. Two launches announcing themselves
#   at the same moment on two storages both see each other and both stop: never do both get through. The announcement
#   of a copy of the folder (federated tests) names another folder: it is ignored;
# - the link is created or changed only after the lock of the target storage has been acquired.
# GreyCat's files/ folder (uploads, background task results, GreyCat's log) follows the same rule when the project
# links it to the storage (PROJECT_FILES_ON_STORE=1): a `files` link to the files folder in the storage folder, on the
# same volume. Otherwise (0), files/ is an ordinary folder in the code folder, and a `files` link left by a linked
# launch stops the start: GreyCat would write next to a storage that this launch may not hold.
# A link whose target is gone (an unmounted volume, a folder moved aside) is refused, saying why, and so is a
# storage folder that is a file, or a link to one: `mkdir -p` would fail on either without saying why. These checks
# apply to the storage folder itself; a missing folder further up the path is created by `mkdir -p`, once every check
# has passed.
if [ -L "$store_text" ] && [ ! -e "$store_text" ]; then
  stop_on "the storage folder $store_text is a symbolic link to $(readlink "$store_text"), which does not exist." \
    "Mount the volume, or create the folder the link leads to, then start again"
fi
if [ -e "$store_text" ] && [ ! -d "$store_text" ]; then
  stop_on "the storage folder $store_text is a file, or a link to something other than a folder:" \
    "GC_STORE_DIR must name a folder"
fi
# `resolved PATH` sets `resolved` to the real path of PATH, or stops the start. Resolved by the system (`pwd -P`
# inside the folder), never by the text of the path; a relative path is given as "./…", so that `cd` never looks for
# it elsewhere. The part of PATH that does not exist yet is added to the real path of the part that does: everything
# is checked before anything is created. That part may not go through "." or "..".
resolved() {
  local there="$1" missing=""
  case "$there" in /*) ;; *) there="./$there" ;; esac
  while [ ! -e "$there" ] && [ ! -L "$there" ]; do
    missing="${there##*/}${missing:+/$missing}"
    there="${there%/*}"
    [ -n "$there" ] || there=/
  done
  case "/$missing/" in
    */./*|*/../*) stop_on "GC_STORE_DIR goes through '.' or '..' in folders that do not exist yet:" \
                    "name the storage folder plainly" ;;
  esac
  resolved="$(cd "$there" && pwd -P)" ||
    stop_on "the storage folder $store_text cannot be entered: check that it is a folder the launcher may enter"
  if [ -n "$missing" ]; then resolved="${resolved%/}/$missing"; fi
  case "$resolved" in
    *$'\n'*) stop_on "the storage folder $store_text resolves to a path with a line break" ;;
    /?*) ;;
    *) stop_on "the storage folder $store_text resolves to '$resolved', not to a folder of its own" ;;
  esac
}
# `refused PATH`: stops the start if the resolved storage folder PATH is one the launcher may not use. The code folder,
# or a folder that holds it, would have GreyCat write over the code. An entry of the code folder that the launcher or
# the code owns (the gcdata link and its announcements, files, webroot, bin, lib, src, scripts) would put the database
# where the launcher creates, removes or serves files: in webroot/, GreyCat serves everything without an account, the
# root token of the database included. A folder strictly inside the database that the gcdata link leads to would put
# one database inside another. On macOS, whose disks ignore case by default, the names are compared without regard to
# case (WEBROOT is webroot there); elsewhere, exactly, as the disk compares them.
refused() {
  local code first
  code="$(pwd -P)"
  if [ "$(uname -s)" = Darwin ]; then shopt -s nocasematch; fi
  case "$code/" in
    "$1"/*) stop_on "the storage folder $store_text resolves to $1, which is the code folder or holds it:" \
              "GC_STORE_DIR must name a storage folder of its own" ;;
  esac
  case "$1" in
    "$code"/*) first="${1#"$code"/}"; first="${first%%/*}"
      case "$first" in
        webroot|gcdata|gcdata.*|files|bin|lib|src|scripts)
          local why=""
          case "$first" in webroot) why=" (GreyCat serves all of webroot/ without an account)" ;; esac
          stop_on "the storage folder $store_text resolves to $1: GC_STORE_DIR names $first in the code folder," \
            "which the launcher manages$why. Name a storage folder of its own" ;;
      esac ;;
  esac
  if [ -n "$linked_real" ]; then
    case "$1" in
      "$linked_real"/?*) stop_on "the storage folder $store_text resolves to $1, inside the database that the gcdata" \
                           "link leads to ($linked_real): GC_STORE_DIR must name a storage folder of its own. If the" \
                           "gcdata link was left by an earlier setting, remove it" ;;
    esac
  fi
  shopt -u nocasematch
}
linked_real=""
if [ -L gcdata ]; then linked_real="$(cd ./gcdata 2>/dev/null && pwd -P)" || linked_real=""; fi
resolved "$store_text"
refused "$resolved"
# GC_STORE_DIR names a storage folder of its own, never a database nor a folder inside another storage folder: set to
# the database of a storage, it would start an empty database in GC_STORE_DIR/gcdata, inside the real one. It is
# refused before anything is created: a storage folder with no gcdata that holds what GreyCat writes at the root of its
# database (program/, security/, data_*.bin), or whose parent folder holds an `initialised` that it does not hold
# itself.
misplaced=""
if [ -d "$resolved" ] && [ ! -e "$resolved/gcdata" ] && [ ! -L "$resolved/gcdata" ]; then
  for entry in "$resolved"/program "$resolved"/security "$resolved"/data_*.bin; do
    [ -e "$entry" ] || continue
    misplaced="it holds ${entry##*/}, which GreyCat writes at the root of a database"
    break
  done
fi
if [ -z "$misplaced" ] && [ -e "${resolved%/*}/initialised" ] && [ ! -e "$resolved/initialised" ]; then
  misplaced="its parent folder holds initialised, and it does not"
fi
if [ -n "$misplaced" ]; then
  stop_on "the storage folder $resolved is not a storage folder of its own ($misplaced). The database lies in" \
    "GC_STORE_DIR/gcdata, with initialised beside it, and GC_STORE_DIR is the folder the volume is mounted on, or a" \
    "folder in it: if the database folder is named gcdata, set GC_STORE_DIR to the folder that holds it; otherwise," \
    "move the database into a gcdata folder in GC_STORE_DIR. A storage folder inside another one: name a folder" \
    "elsewhere"
fi
unset misplaced entry
mkdir -p -- "$store_text" || stop_on "the storage folder $store_text could not be created (mkdir's message is above)"
# GC_STORE_DIR is resolved once, to its real folder (STORE), and everything the launcher writes follows from it: the
# database (DATABASE, STORE/gcdata), the folder of the lock, the folder of a restore and the marker of a
# compaction, maintenance.log, initialised, files and backups. A storage folder reached through a symbolic link, or
# through two different links, therefore has a single lock and a single state, wherever the link lies; and a volume
# mounted on that folder holds all of it. Once created, the folder is resolved and checked again: the system has the
# last word.
resolved "$store_text"
refused "$resolved"
STORE="$resolved"
unset resolved linked_real
LOCK="$STORE/instance.lock"
# The lock decides on what the file server answers, and on listings of its folder (lock.sh). On an NFS mount, it needs:
# - `hard`: on a `soft` mount, a creation that times out fails here and may still succeed on the server;
# - `sync`: a creation is answered once the server has it;
# - no `acdirmax` nor `acdirmin` above 60 s: they lengthen what the client keeps of a folder (/proc/mounts shows
#   `actimeo` as the four `ac*` options it sets).
# The FS Bucket mounts `vers=3,sync,hard,nolock` (as /proc/mounts shows on the platform). The mount
# that holds the storage folder is the one with the longest mount point above it; /proc/mounts writes a space, a tab, a
# line break or a backslash in a mount point as an octal escape (`\040`), decoded here. Where /proc exists (Linux), a
# /proc/mounts that cannot be read stops the start: a safety check is never skipped. Without /proc (macOS), there is
# nothing to read: the product runs there on a local disk only. The test setting GC_TEST_MOUNTS_FILE reads another file
# in its place, under the same rule; it stops the start on the platform.
MOUNTS=/proc/mounts
# The local file systems (/proc/mounts types) the server folder may lie on, and the storage folder besides NFS: the
# only ones accepted.
LOCAL_FS=" ext2 ext3 ext4 xfs btrfs zfs f2fs tmpfs overlay fuse.fuse-overlayfs "
[ -d /proc ] || MOUNTS=""
if [ -n "${GC_TEST_MOUNTS_FILE+x}" ]; then
  if [ -n "${INSTANCE_ID:-}${KUBERNETES_SERVICE_HOST:-}" ]; then
    stop_on "GC_TEST_MOUNTS_FILE: test setting, refused on the platform (INSTANCE_ID or KUBERNETES_SERVICE_HOST is set): remove it"
  fi
  MOUNTS="$GC_TEST_MOUNTS_FILE"
  echo "test setting GC_TEST_MOUNTS_FILE: mount options read in $MOUNTS, instead of /proc/mounts" >&2
fi
if [ -n "$MOUNTS" ] && [ ! -r "$MOUNTS" ]; then
  stop_on "$MOUNTS cannot be read: the options of the storage folder's mount cannot be checked"
fi
if [ -n "$MOUNTS" ]; then
  mount_point="" mount_type="" mount_options="" server_point="" server_type="" server_real="$(pwd -P)"
  while read -r _ point kind options _; do
    printf -v point '%b' "${point//\\/\\0}"
    case "$server_real/" in
      "${point%/}/"*) if [ "${#point}" -ge "${#server_point}" ]; then server_point="$point" server_type="$kind"; fi ;;
    esac
    case "$STORE/" in "${point%/}/"*) ;; *) continue ;; esac
    if [ "${#point}" -ge "${#mount_point}" ]; then mount_point="$point" mount_type="$kind" mount_options="$options"; fi
  done < "$MOUNTS"
  # The server folder holds what the lock keeper reads in its loop (the protected processes file, the date of the last
  # heartbeat, see `PROTECTED` below): on a volume whose server stops answering, the keeper would block there, and
  # never stop GreyCat. It must be on this machine's own disk: one of the local file systems of LOCAL_FS, a list of
  # those accepted rather than of those refused, so that a network file system not named here is refused all the same.
  # Refused among others: NFS, CIFS and SMB, SSHFS, Ceph, GlusterFS, the 9p of WSL's /mnt/c, the virtiofs or 9p of
  # the folders a Podman or Docker machine shares with its host.
  case "$LOCAL_FS" in
    *" $server_type "*) ;;
    *) stop_on "the server folder $server_real is on a ${server_type:-unknown} mount ($server_point), not on a local disk (${LOCAL_FS# }): the lock keeper's files must be on this machine's own disk. Start from a folder on a local disk, with the storage folder on the volume (GC_STORE_DIR)" ;;
  esac
  # The storage folder: a local disk, or NFS with the options below. On another network file system, what its server
  # arbitrates and what its client keeps in cache are not known: the lock is not made for them.
  case " nfs nfs4$LOCAL_FS" in
    *" $mount_type "*) ;;
    *) stop_on "the storage folder is on a ${mount_type:-unknown} mount ($mount_point): the lock is proven on a local disk (${LOCAL_FS# }) and on NFS only" ;;
  esac
  case "$mount_type" in
    nfs|nfs4)
      for needed in hard sync; do
        case ",$mount_options," in
          *",$needed,"*) ;;
          *) stop_on "the storage folder is on an NFS mount without the option $needed ($mount_point: $mount_options): the lock cannot be trusted there" ;;
        esac
      done
      for option in ${mount_options//,/ }; do
        case "$option" in
          acdirmax=*|acdirmin=*)
            case "${option#*=}" in
              ''|*[!0-9]*|????*) too_long=1 ;;
              *) too_long=0; [ "${option#*=}" -le 60 ] || too_long=1 ;;
            esac
            if [ "$too_long" = 1 ]; then
              stop_on "the storage folder is on an NFS mount with $option ($mount_point), above 60 s: the lock cannot be trusted there"
            fi ;;
        esac
      done ;;
  esac
  unset mount_point mount_type mount_options server_point server_type server_real point kind options needed option too_long
fi
# The database: a plain folder in the storage folder, on the same device, never a link. A link would take it out of the
# folder that the lock protects: two storage folders linking to one database would each hold their own lock on it. A
# volume mounted on gcdata alone would leave the lock and the markers on the local disk. The database folder itself is
# created once the lock is held (below).
DATABASE="$STORE/gcdata"
if [ -L "$DATABASE" ] || { [ -e "$DATABASE" ] && [ ! -d "$DATABASE" ]; }; then
  stop_on "$DATABASE is not a plain folder: the database lies in the storage folder itself." \
    "Move the database there, or remove what is in its place"
fi
# `device PATH` prints the number of the device that holds PATH (GNU `stat`, then BSD), or nothing if it cannot be read.
device() {
  local number
  number="$(stat -c %d "$1" 2>/dev/null)" || number="$(stat -f %d "$1" 2>/dev/null)" || number=""
  case "$number" in
    ''|*[!0-9]*) return 0 ;;
  esac
  echo "$number"
}
# The device of the storage folder is read at every start, and that of the database whenever it exists. A device
# number that cannot be read stops the start: a safety check is never skipped, and fails on the first start.
store_device="$(device "$STORE")"
if [ -z "$store_device" ]; then
  stop_on "the device of the storage folder $STORE cannot be read (stat -c %d, then stat -f %d): nothing would show" \
    "that the database lies on the same disk as the lock. Check the volume and the stat command"
fi
if [ -d "$DATABASE" ]; then
  database_device="$(device "$DATABASE")"
  if [ -z "$database_device" ]; then
    stop_on "the device of $DATABASE cannot be read (stat -c %d, then stat -f %d): nothing shows that the database" \
      "lies on the same disk as the lock. Check the volume and the stat command"
  fi
  if [ "$database_device" != "$store_device" ]; then
    stop_on "$DATABASE is on another device than the storage folder $STORE (a volume mounted on gcdata alone?):" \
      "the lock and initialised would lie on another disk than the database. Mount the volume on the storage folder," \
      "or on a folder above it, then start again"
  fi
  unset database_device
fi
unset store_device
if [ -d gcdata ] && [ ! -L gcdata ]; then
  stop_on "gcdata already exists as a folder (a GreyCat started by hand here?): move or remove it"
fi
FILES_DIR=""
case "$PROJECT_FILES_ON_STORE" in
  1) FILES_DIR="$STORE/files"
     if [ -e files ] && [ ! -L files ]; then
       stop_on "files already exists in the code folder, and PROJECT_FILES_ON_STORE=1 links it to the storage: move or remove it"
     fi ;;
  *) if [ -L files ]; then
       stop_on "files is a link (left by a launch with PROJECT_FILES_ON_STORE=1), and PROJECT_FILES_ON_STORE=0 keeps files/ in the code folder: remove this link"
     fi ;;
esac
CODE_REAL="$(pwd -P)"
ANNOUNCE="gcdata.launcher.$$.$RANDOM"
trap 'rm -f "$ANNOUNCE"' EXIT
printf '%s\n%s\n%s\n' "$CODE_REAL" "$DATABASE" "$$" > "$ANNOUNCE"
for other in gcdata.launcher.*; do
  if [ "$other" = "$ANNOUNCE" ] || [ ! -f "$other" ]; then continue; fi
  its_code="" its_store="" living=""
  { IFS= read -r its_code; IFS= read -r its_store; while IFS= read -r pid; do
      if alive "$pid"; then living="$living $pid"; fi
    done; } < "$other" 2>/dev/null || true
  if [ "$its_code" != "$CODE_REAL" ] || [ "$its_store" = "$DATABASE" ]; then continue; fi
  if [ -n "$living" ]; then
    stop_on "another launch (process$living) serves storage $its_store from this folder, and gcdata can point to only one storage: stop it, or start this one from a copy of the folder. If it is not a GreyCat, remove $other"
  fi
  # the announcement of a launch with nothing left alive
  rm -f "$other"
done

# Two instances can share a name (same host name, two launches by hand): each adds its process ID and a random number
# to its own, so that the lease says which of the two holds it. In any case, lock.sh respects a recent lease whatever
# name it bears.
# A name given deliberately (LOCK_INSTANCE) is kept as it is.
export LOCK_INSTANCE="${LOCK_INSTANCE:-${INSTANCE_ID:-$(hostname)}.$$.$RANDOM}"
# This launch's mark, written into every entry of the lease: lock.sh takes an entry with this mark for this launch's
# own, even when LOCK_INSTANCE is deliberately given to the whole application. 128 bits from the system's random
# source: two launches never draw the same one. Without it, the start stops.
LOCK_MARK="$(od -An -N16 -tx1 /dev/urandom 2>/dev/null | tr -d ' \n' || true)"
if [ "${#LOCK_MARK}" != 32 ] || [ -n "${LOCK_MARK//[0-9a-f]/}" ]; then
  stop_on "the launch mark cannot be drawn from /dev/urandom (od, tr): nothing would tell this launch's lease from another's"
fi
export LOCK_MARK LOCK_CLOCK
# The orderly stop is set up before the lock is acquired: a stop of the script between acquiring and setting up would
# leave the lease without a keeper, and every restart would wait for it to expire.
locked=0
holder=""
watch=""
PROTECTED=""
RENEWED=""
server=""
maintenance=""
placeholder=""
placeholder_root=""
# the check folder of `greycat stats` during a restore (local disk), removed on every exit
check_folder=""
# the download of the archive to restore (curl), stopped on every exit, with its archive and its empty new folder
download=""
# where `guarded` copies a run's output besides the application log: maintenance.log unless a call says otherwise
guarded_log=""
# `drop_download`: removes the downloaded archive (whole or partial), then the new folder of the restore, which holds
# nothing else yet: the next restore is not refused because of it.
drop_download() {
  rm -f "$archive"
  rmdir "$RESTORING" 2>/dev/null || true
}
# the readiness file (see below, after the lock), removed on exit only by the launch that wrote it
READY="webroot/ready"
ready_written=0
# The stop order matters: whatever writes to the storage first, until it has really finished, then the lock.
# While GreyCat or a maintenance run (compaction, restore) is still writing, the lease must stay held, otherwise the
# next instance opens the storage in the meantime.
# The launcher waits for a program that is slow to finish writing after the stop signal, up to the stop bound
# (STOP_MAX, GC_STOP_TIMEOUT_SECONDS), and then kills it. Without the bound, a GreyCat that ignores TERM would run for
# ever and answer on its port with no account set up, and the launcher would never exit.
# If the platform kills everything first, the lease stays and expires on its own. If the lock keeper is dead,
# this script sends heartbeats in its place while it waits, as the watcher does.
# The wait ends with KILL before the bound once the expiry less 3 s has passed since the last heartbeat of this launch
# that succeeded, whoever sent it (`unrenewed`): from then on another instance may take the lease, and writing beside
# it is never waited for.
ended() {
  if [ -n "$1" ] && alive "$1"; then
    kill -TERM "$1" 2>/dev/null || true
    note "stopping process $1: TERM sent, KILL in $STOP_MAX s if it has not finished (GC_STOP_TIMEOUT_SECONDS)"
    local since lost=0 code
    begun
    since="$begun"
    while alive "$1"; do
      # A heartbeat every second, as the watcher sends: if the keeper and the watcher have both gone, nobody else would
      # see the lock pass to another instance, and the wait would run to the bound beside that instance.
      if [ "$lost" = 0 ]; then
        code=0
        renew verify || code=$?
        if [ "$code" = 4 ]; then
          lost=1
          recall
          overtaken "$1"
        elif [ "$code" != 0 ] && unrenewed; then
          lost=1
          recall
          overtaken "$1" "$unrenewed_said, the lease may pass to another instance"
        fi
      fi
      rescue "$1" "$since"
      sleep 1
    done
    wait "$1" 2>/dev/null || true
  fi
  # Waited for, or already ended: the ID is forgotten for good (`gone`). It is still in the protected processes file,
  # and `left_behind` reads that file again a moment later: another process reusing the ID in between would get TERM.
  if [ -n "$1" ]; then gone="$gone$1 "; fi
}
# `parent_of PID` sets `parent` to the parent process ID, or to nothing. It reads /proc/PID/stat when that file exists
# (Linux), and `ps -o ppid=` otherwise, as alive.sh does for the process state.
parent_of() {
  local line=""
  parent=""
  if [ -r "/proc/$1/stat" ]; then
    line="$(cat "/proc/$1/stat" 2>/dev/null || true)"
    line="${line##*) }"
    line="${line#* }"
    parent="${line%% *}"
  else
    parent="$(ps -o ppid= -p "$1" 2>/dev/null || true)"
    parent="${parent// /}"
  fi
}
# The launcher's own start time (`started_at`, alive.sh), read once: `launcher_alive` tells this launcher from another
# process that took its ID after it died (the watcher outlives a launcher killed outright). Without it, that check would
# be lost in silence: the start stops.
started_at "$$"
LAUNCHER_STARTED="$started"
if [ -z "$LAUNCHER_STARTED" ]; then
  stop_on "the start time of this launcher (process $$) cannot be read, from /proc/$$/stat or with ps -o lstart=: nothing would tell this launcher from another process that later takes its ID"
fi
# `launcher_alive`: this launcher still runs. `alive "$$"` alone is also true for a process that has reused the ID.
# A start time that cannot be read at this moment (no process could be started for `ps`) counts as unchanged: the
# launcher keeps its role, and the parent check of `slay` still applies. That is the safe side for the release of the
# lock at the end of the watcher, which needs the launcher dead. For a KILL after a lost lock, the watcher tries again
# every second (`watched`), so a failed read delays it by a second. The writer is left for good only if three
# failures meet: the launcher dead, its ID taken by another process, and no read of its start time ever succeeding
# (under Linux the read starts no process, so it does not fail that way).
launcher_alive() {
  alive "$$" || return 1
  started_at "$$"
  [ -z "$started" ] || [ "$started" = "$LAUNCHER_STARTED" ]
}
# One pass of the wait loop for the process writing to the storage (`$1`), which received the stop order at time `$2`.
# The bound: after STOP_MAX seconds, the process is killed (KILL), and the log records it. Without it, a GreyCat that is
# frozen or ignores TERM would keep the lease fresh for ever, so the storage would stay closed to every other instance,
# and the launcher would never exit. The heartbeats meanwhile are the callers' (`ended`, `watched`).
# Only the process this script started is killed. Its ID comes from `$!`, and while this script lives, that process is
# its child (`parent_of`). An ID reused by another process after the first one ended does not have this parent. Once
# the launcher is dead (only the watcher remains), the parent check is no longer possible, and `alive` decides alone.
# The lease stays held until the killed process has really ended: `ended` and the watcher wait until it is gone before
# the lock is released. This KILL never gives the storage two writers.
# A maintenance run is a subshell (`in_folder`) whose child is GreyCat: its children are killed first, while their
# parent is still the subshell, so that no GreyCat is left writing once the lock is released.
rescue() {
  elapsed "$2"
  [ "$elapsed" -ge "$STOP_MAX" ] || return 0
  if slay "$1"; then
    note "process $1 had not finished writing $STOP_MAX s after the stop order (GC_STOP_TIMEOUT_SECONDS): killed (KILL). The lock is released once it has ended"
  fi
}
# `slay PID`: KILL, at once, to the process this script started (`$1`) and to its children. Returns false, and kills
# nothing, if the process has ended, or if its ID now belongs to another process (the parent check, as described above
# `rescue`). Used by `rescue` at the stop bound, and through `overtaken` as soon as the lock is lost, by the watcher and
# by the launcher's own wait (`ended`). It runs under `set -e` in the launcher: every command that may fail is guarded.
# What a refusal means. While this launcher runs (`launcher_alive`, which checks its start time too), a process it
# started stays its child until it ends: a live `$1` with another parent is another process that took the ID, and
# GreyCat has already ended. Once the launcher has died, even if another process has taken its ID, GreyCat has a new
# parent: the parent check is skipped, and a live `$1` is killed. A live writer is therefore never left running for a
# launcher that only seems alive.
slay() {
  alive "$1" || return 1
  if launcher_alive; then
    parent_of "$1"
    [ "$parent" = "$$" ] || return 1
  fi
  if command -v pkill > /dev/null; then
    pkill -KILL -P "$1" 2>/dev/null || true
  else
    note "pkill is missing: the children of process $1 are not killed with it, and may go on writing"
  fi
  kill -KILL "$1" 2>/dev/null || true
  return 0
}
# The maintenance placeholder server (busybox) is stopped on every exit, and its folder removed: otherwise a failed
# download or a TERM during maintenance would leave it on the port, with no parent.
placeholder_down() {
  if [ -n "$placeholder" ]; then
    kill "$placeholder" 2>/dev/null || true
    wait "$placeholder" 2>/dev/null || true
    placeholder=""
  fi
  if [ -n "$placeholder_root" ]; then rm -rf "$placeholder_root"; placeholder_root=""; fi
  if [ -n "$check_folder" ]; then rm -rf "$check_folder"; check_folder=""; fi
}
# `left_behind`: a process still recorded as writing (other than GreyCat serving) once its maintenance run has ended.
# Only a run killed outright (`in_folder` never had the time to forget its GreyCat) leaves one. It is stopped like any
# writer, within the stop bound (TERM, then KILL), before anything else goes on: the lock is never released, nor
# another program started on the storage, while it writes.
# The IDs it stops are those of the protected processes file, and those read there before (`recall`): a file removed
# meanwhile (by hand, or by a later launch in this folder once this one is dead) still leaves a GreyCat that writes
# stopped. An ID it has waited for is never stopped again (`gone`): if another process reuses it, that process is
# left alone.
# The watcher calls it too, when the launcher and the lock keeper are both dead: nobody else would stop it.
left_behind() {
  local pid since killed code
  recall
  for pid in $writers; do
    if [ -n "$server" ] && [ "$pid" = "$server" ]; then continue; fi
    if alive "$pid"; then
      kill -TERM "$pid" 2>/dev/null || true
      note "process $pid kept writing after its maintenance run had ended: TERM sent, KILL in $STOP_MAX s if it has not finished (GC_STOP_TIMEOUT_SECONDS)"
      begun
      since="$begun"
      killed=0
      while alive "$pid"; do
        # the keeper dead, the heartbeats are sent here: one that meets another instance's entry ends the wait at once.
        # So does the expiry less 3 s without a heartbeat that succeeded, whoever sent it (`unrenewed`), whatever the
        # keeper's state: a keeper alive but frozen sends none, and nothing here would send one in its place.
        code=0
        if ! alive "$holder"; then
          renew heartbeat || code=$?
        fi
        if [ "$code" = 4 ]; then
          kill -KILL "$pid" 2>/dev/null || true
          if [ "$killed" = 0 ]; then
            killed=1
            note "the storage has passed to another instance: process $pid killed at once (KILL), without waiting for its writes to finish"
          fi
        elif elapsed "$since"; [ "$elapsed" -ge "$STOP_MAX" ] || unrenewed; then
          kill -KILL "$pid" 2>/dev/null || true
          if [ "$killed" = 0 ]; then
            killed=1
            note "process $pid had not finished writing $elapsed s after the stop order (GC_STOP_TIMEOUT_SECONDS, or the expiry without a heartbeat): killed (KILL). The lock is released once it has ended"
          fi
        fi
        sleep 1
      done
    fi
    gone="$gone$pid "
    forget "$pid" 2>/dev/null || true
  done
}
# `recall`: `writers` holds the IDs of the processes that write, as read in the protected processes file, and only
# while they are alive. While the file exists, it alone says who writes: an ID that `forget` has removed from it (a
# run that has ended normally) leaves `writers` at once. Only a missing file (deleted by another instance that has
# taken the lock) makes `writers` keep the IDs read before, as with the lock keeper (`refresh` in lock.sh). An ID
# once seen dead, or waited for, is forgotten for good (`gone`): if another process reuses it later, that process is
# never taken for a writer. Its limits, as with the keeper: an ID written, then its file deleted before any read, is
# not known; while the file is missing, an ID that ends and is reused within the second between two reads is taken
# for a writer.
writers=""
gone=" "
recall() {
  local pid listed from="$writers" kept=""
  # one line per process: its ID, then its start time (see `protect`)
  if [ -n "$PROTECTED" ] && [ -f "$PROTECTED" ] && listed="$(cat "$PROTECTED" 2>/dev/null)"; then
    from=""
    while read -r pid _; do from="$from $pid"; done <<< "$listed"
  fi
  for pid in $from; do
    case "$pid" in
      ''|*[!0-9]*) continue ;;
    esac
    case "$gone$kept " in
      *" $pid "*) continue ;;
    esac
    if alive "$pid"; then kept="$kept $pid"; else gone="$gone$pid "; fi
  done
  writers="$kept"
}
release() {
  trap - EXIT
  trap '' TERM INT HUP QUIT PIPE
  # a stop order that came during a pause of the launcher: the pause goes first (`unpause`, alive.sh)
  unpause
  # Not ready any more from the stop order on. A launch that has lost the lock leaves the file alone: it may already be
  # the readiness file of the launch that took the lock, from the same folder. A failed removal (the file replaced by a
  # folder, for example) must not cut the stop short: GreyCat would not be stopped, nor the lock released.
  # As for the watcher, only code 4 from `lock.sh verify` means "lock lost": on any other failure, the file goes.
  if [ "$ready_written" = 1 ]; then
    local owner=0
    ./scripts/lock.sh verify "$LOCK" 2>/dev/null || owner=$?
    if [ "$owner" != 4 ]; then rm -f "$READY" 2>/dev/null || true; fi
  fi
  placeholder_down
  if [ -n "$download" ]; then
    ended "$download"
    drop_download
    echo "restore: download stopped before it finished, nothing has been put in place. Start again to restore" | tee -a "$LOG" >&2 2>/dev/null || true
  fi
  ended "$server"
  ended "$maintenance"
  left_behind
  # the lock keeper ignores TERM (see lock.sh): it stops on USR1, once GreyCat has stopped
  if [ -n "$holder" ]; then
    kill -USR1 "$holder" 2>/dev/null || true
    # a frozen keeper does not take USR1: it is not waited for endlessly, as nothing writes to the storage any more
    local tries=0
    while alive "$holder" && [ "$tries" -lt 10 ]; do
      sleep 1
      tries=$(( tries + 1 ))
    done
    # A keeper that takes USR1 gives up its heartbeat under way (lock.sh, `drop_beat`). One frozen on its own is killed
    # here; a heartbeat it had under way, blocked before its listing, could still create an entry after the release
    # below. The `free` entry of the release ends such a heartbeat (lock.sh, `beat`): the limit remains only when the
    # release cannot create it, and the storage then stays closed until that heartbeat's entry expires.
    if alive "$holder"; then
      kill -KILL "$holder" 2>/dev/null || true
      note "the lock keeper did not take the stop order within 10 s: killed (KILL)"
    fi
    wait "$holder" 2>/dev/null || true
  fi
  if [ -n "$PROTECTED" ]; then rm -f "$PROTECTED" "$PROTECTED".* "$RENEWED" "$RENEWED".*; fi
  # `release` releases only this launch's lease (its mark), and never removes anything: it is called even if the
  # acquisition did not have time to report success
  ./scripts/lock.sh release "$LOCK" || true
  rm -f "$ANNOUNCE"
}
trap release EXIT
# All the usual stop signals go through the same orderly stop: TERM from the platform, INT, HUP from a closed terminal,
# QUIT. PIPE (closed output) is ignored: a failed log write must not kill the script.
trap 'release; exit 0' TERM INT HUP QUIT
trap '' PIPE
# Code 5: the volume's clock cannot be read, so nothing shows whether the lease in place is stale. It is tried
# again like code 3 (a lock held by another instance), and reported separately if it was the last answer: no other
# instance is known to hold the storage, and the volume is what needs checking.
begun
lock_since="$begun"
for _ in $(seq 1 $(( LOCK_LIFE / LOCK_RETRY + 6 ))); do
  code=0
  if ! clock; then stop_on "the clock ($clock_name) cannot be read: nothing would measure the heartbeats of the lock"; fi
  acquired_at="$clock_now"
  ./scripts/lock.sh acquire "$LOCK" "$LOCK_LIFE" || code=$?
  if [ "$code" = 0 ]; then locked=1; break; fi
  # Codes 6 and 7 do not pass with time: a lock folder that is a file or a link, a volume that refuses to create or to
  # read the lock folder, or to write in it. Code 8, an entry dated after the volume's time, passes once the volume's
  # time reaches that date, which may be far off: someone should look rather than wait. The start stops at once on all
  # three, and lock.sh's message says what to do.
  case "$code" in
    6) stop_on "the lock folder is a file or a link, not a plain folder (code 6, lock.sh's message is above)" ;;
    7) stop_on "the volume refuses to create, read or write the lock folder (code 7, lock.sh's message is above)" ;;
    8) stop_on "the last entry of the lock is dated after the volume's time (code 8, lock.sh's message is above): see operations.md, \"When the volume clock goes back\"" ;;
  esac
  pause "$LOCK_RETRY"
done
if [ "$locked" != 1 ] && [ "$code" = 5 ]; then
  elapsed "$lock_since"
  echo "the volume's clock could not be read for $elapsed s: check the volume (a file created" \
    "in $LOCK must have a readable modification time), then start again" >&2
  exit 1
fi
if [ "$locked" != 1 ] && [ "$code" = 3 ]; then
  echo "another instance holds this storage: stopping, so as not to open it twice" >&2
  exit 1
fi
if [ "$locked" != 1 ]; then
  echo "lock.sh failed (code $code, its message is above): stopping, without opening the storage" >&2
  exit 1
fi
# The storage lock is acquired: the database folder is created, and the gcdata link can point to it. A launch on the
# same storage that was still waiting its turn has touched neither.
if [ -L "$DATABASE" ] || { [ -e "$DATABASE" ] && [ ! -d "$DATABASE" ]; }; then
  echo "$DATABASE became something other than a plain folder while the lock was being acquired: stopping" >&2
  exit 1
fi
mkdir -p -- "$DATABASE" || stop_on "the database folder $DATABASE could not be created (mkdir's message is above)"
if [ "$(readlink gcdata 2>/dev/null || true)" != "$DATABASE" ]; then
  if [ -d gcdata ] && [ ! -L gcdata ]; then
    echo "gcdata became a folder while the lock was being acquired: stopping, without opening the storage" >&2
    exit 1
  fi
  ln -sfn "$DATABASE" gcdata
fi
if [ -n "$FILES_DIR" ]; then
  mkdir -p "$FILES_DIR"
  if [ "$(readlink files 2>/dev/null || true)" != "$FILES_DIR" ]; then
    if [ -e files ] && [ ! -L files ]; then
      echo "files became a folder while the lock was being acquired: stopping, without opening the storage" >&2
      exit 1
    fi
    ln -sfn "$FILES_DIR" files
  fi
fi
# The readiness file: GreyCat serves webroot/ready without an account (GET /ready, 200) once every account is set up.
# Until then, GET /ready answers 404, from GreyCat or from the maintenance placeholder server, or nothing answers. A
# platform health check on this path (CC_HEALTH_CHECK_PATH on Clever Cloud) therefore fails a deployment whose start-up
# fails after the port has opened: with `/`, GreyCat or the placeholder would already have answered, and the deployment
# would stay successful with no GreyCat behind it. The file says "ready" and nothing else.
# GreyCat 8.4.666 serves webroot/ only if the folder exists when it starts: it is created here, before any GreyCat. A
# file left by an earlier launch (killed outright) is removed once the lock is held: no other launch serves from this
# folder any more (one storage per code folder, and the lock for that storage). webroot, its links and the kind of
# webroot/ready were checked at the beginning of the start-up; they are checked again here, as the lock may have taken
# a while.
if [ -L webroot ] || { [ -e webroot ] && [ ! -d webroot ]; }; then
  echo "webroot became a symbolic link or something other than a folder while the lock was being acquired: stopping, without starting GreyCat" >&2
  exit 1
fi
mkdir -p webroot
link="$(find webroot -type l -print -quit)" || stop_on "$PWD/webroot could not be read in full while the lock was being acquired (find's message is above): GreyCat serves every file in it without an account. Make it readable"
if [ -n "$link" ]; then
  stop_on "$PWD/$link became a symbolic link while the lock was being acquired: GreyCat would serve whatever it points to without an account. Remove every symbolic link from webroot/ (find webroot -type l)"
fi
unset link
if [ -e "$READY" ] && { [ -d "$READY" ] || [ ! -f "$READY" ]; }; then
  echo "$READY became something other than a plain file while the lock was being acquired: remove it. Stopping, without starting GreyCat" >&2
  exit 1
fi
rm -f "$READY"
# The process IDs of whatever writes to the storage (GreyCat, a maintenance run): the lock keeper reads them if this
# script is killed outright, to keep the lock while one of them is alive, then release it, and to kill them if the lock
# is lost. One line per process: its ID and its start time (`started_at`, alive.sh). The keeper signals a process only
# if its start time is still that one: a writer that ends while the keeper is frozen may leave its ID to another
# process, which must not be killed.
# This file, the keeper's "stop" file beside it, and the date of the last heartbeat that succeeded (`RENEWED`), live in
# the server folder, on this machine's own disk: only this machine reads them, and the keeper reads them in its own
# loop. On the volume, a server that stops answering on a `hard` mount would block that loop: the keeper would never
# reach its patience, and GreyCat would never get TERM.
# In /tmp, an age-based clean-up could delete them on a long-running instance. One storage per server folder: those of
# previous launches are removed, the lock belongs to this one.
for old in gcdata.protected.* gcdata.renewed.*; do
  if [ -e "$old" ]; then rm -f "$old"; fi
done
PROTECTED="$PWD/gcdata.protected.$LOCK_MARK"
RENEWED="$PWD/gcdata.renewed.$LOCK_MARK"
# `renew ACTION`: one heartbeat of this launch (`lock.sh verify` or `lock.sh heartbeat`), dated at its start. One that
# succeeds records that date in RENEWED: the launcher, the watcher, their waits and the lock keeper read the same date
# (`unrenewed`, lock.sh `latest`), whoever sent the last heartbeat that succeeded; the keeper records its own there
# too. A clock that cannot be read records nothing. Returns lock.sh's code.
renew() {
  local at="" code=0
  if clock; then at="$clock_now"; fi
  ./scripts/lock.sh "$1" "$LOCK" 2>/dev/null || code=$?
  # code 10: a heartbeat after this launch's own release, which created nothing: the lease is no longer this launch's,
  # as a check answers (4), and whatever still writes is stopped at once
  if [ "$code" = 10 ]; then return 4; fi
  if [ "$code" = 0 ] && [ -n "$at" ]; then renewed_at "$at"; fi
  return "$code"
}
# `renewed_at DATE`: written aside under a name of its own (`mktemp`: the watcher, a subshell, shares the launcher's
# `$$` under bash 3.2), then renamed, so that a reader never finds the file half written
renewed_at() {
  local aside
  aside="$(mktemp "$RENEWED.XXXXXX" 2>/dev/null)" || return 0
  { printf '%s\n' "$1" > "$aside" && mv -f "$aside" "$RENEWED"; } 2>/dev/null || rm -f "$aside" 2>/dev/null || true
}
# `unrenewed`: true once the expiry less 3 s has passed since the start of the last heartbeat of this launch that
# succeeded, on the forward-only clock (`clock`): another instance may take the lease from then on. The 3 s: a taker
# reads the age in whole seconds and may round it down, a look every second or so, the clocks. A date that cannot be
# read counts as none: true. So does a date after the clock's time (the machine's time set back, where it stands in
# for the clock): waiting for the clock to catch up would leave writers alive past the expiry. `unrenewed_said` says
# how long.
unrenewed() {
  local last=""
  { read -r last < "$RENEWED"; } 2>/dev/null || true
  case "$last" in
    ''|*[!0-9]*) unrenewed_said="no heartbeat recorded"; return 0 ;;
  esac
  if ! clock; then unrenewed_said="the clock ($clock_name) cannot be read"; return 0; fi
  if [ "$clock_now" -lt "$last" ]; then unrenewed_said="the clock is behind the last heartbeat (set back?): no heartbeat counted"; return 0; fi
  unrenewed_said="no heartbeat for $(( clock_now - last )) s"
  [ $(( clock_now - last )) -ge $(( LOCK_LIFE - 3 )) ]
}
: > "$PROTECTED"
# the acquisition is this launch's first heartbeat that succeeded (`unrenewed`)
renewed_at "$acquired_at"
# `protect PID`: this process writes to the storage. It is recorded for the lock keeper, and in this launch's
# announcement: a launcher killed outright leaves a GreyCat writing through the link, which no other launch may move.
# A start time that cannot be read stops nothing here: the keeper then signals nothing, and the watcher, which checks
# the parent, stops the writer.
protect() {
  started_at "$1"
  echo "$1 $started" >> "$PROTECTED"
  echo "$1" >> "$ANNOUNCE"
}
# A process ID stays there only while its process is writing: a finished maintenance run is removed, so that another
# process that reused the ID is never mistaken for it. A file removed by another instance is not created again.
forget() {
  [ -f "$PROTECTED" ] || return 0
  { grep -Ev -- "^$1( |$)" "$PROTECTED" > "$PROTECTED.new" 2>/dev/null || true; } && mv -f "$PROTECTED.new" "$PROTECTED" 2>/dev/null || true
}
# `bash -c "$WRITER" NAME PROTECTED ANNOUNCE ALIVE LAUNCHER COMMAND…` starts whatever writes to the storage (GreyCat
# serving, or the GreyCat of a maintenance run). The new bash records its own process ID (`$$`) and start time as
# `protect` does, then checks that the launcher is still alive, and only then becomes the command (`exec`). The lock
# keeper of a launcher killed outright reads the protected processes file after it has seen the launcher dead
# (lock.sh, `writing`): a child recorded before that moment is in the file, and a child that finds the launcher dead
# once recorded stops before the command starts. Either way, nothing writes to the storage that the keeper does not
# know about. `alive` (alive.sh) also tells apart a dead launcher whose exit status has not been collected.
ALIVE="$PWD/scripts/alive.sh"
# shellcheck disable=SC2016
WRITER='source "$3" && started_at "$$" && echo "$$ $started" >> "$1" && echo "$$" >> "$2" && alive "$4" || exit 1; shift 4; exec "$@"'
./scripts/lock.sh keep "$LOCK" "$LOCK_EVERY" "$LOCK_LIFE" "$$" "$PROTECTED" "$RENEWED" &
holder=$!
export GREYCAT_REQUEST_TTL="${GREYCAT_REQUEST_TTL:-7200s}"
# Maintenance at start-up, with the GreyCat server stopped, and its log in the storage folder:
# - GC_MAINTENANCE=defrag compacts the storage, then GreyCat starts;
# - GC_MAINTENANCE=restore restores the backup downloaded from GC_RESTORE_URL into a new folder beside the database,
#   puts it in place with one rename, then exits: a start that restores never serves (see the restore, below).
# If busybox is available, a minimal HTTP server answers on the port meanwhile, so that a platform watching the port
# does not judge the application down and redeploy it.
LOG="$STORE/maintenance.log"
# `overtaken PID [REASON]`: the lease has passed to another instance (or may pass to one, as REASON says), which may
# already be writing to the storage. Letting
# GreyCat finish its writes (TERM, then up to GC_STOP_TIMEOUT_SECONDS) would leave two writers on the storage all that
# time: `$1` and whatever else writes (`writers`, read just before by `recall`) get KILL at once. The two writers then
# coexist for the detection time alone: the second between two heartbeats, plus one request to the file server (a
# heartbeat creates the next entry, which the server refuses: no cache delays it).
# What a KILL does to the storage is not established: a killed `greycat defrag` may leave it half compacted, which the
# compaction marker covers (below: no start serves until a new compaction has finished), and what two GreyCat writing
# side by side do to it is not known.
# The log says what happened to `$1`: killed, already ended, or its ID taken by another process (see `slay`), and then
# the caller's own line (`$3`), in the same message: two lines in a row could lose the second (`note`).
# The other writers get KILL without the parent check: a maintenance run's GreyCat is the child of the run, not of the
# launcher. The limit of `recall` therefore weighs on every writer: while the protected processes file is missing, a
# writer that ends and whose ID is reused within the second between two reads gets KILL, not TERM.
overtaken() {
  local pid said reason="${2:-the storage has passed to another instance}" after="${3:-}"
  # `slain`: whether `$1` got its KILL, read by the watcher's retry
  slain=0
  if slay "$1"; then
    slain=1
    said="process $1 killed at once (KILL)"
  elif alive "$1"; then
    said="process $1 left alone: it has ended, and its ID now belongs to another process"
  else
    said="process $1 had already ended"
  fi
  for pid in $writers; do
    # a writer already ended (the run's GreyCat, just killed with the run by `slay`) makes `kill` fail: under `set -e`
    # (the launcher's `ended`, in `release`) that would end the stop half-way
    [ "$pid" = "$1" ] || kill -KILL "$pid" 2>/dev/null || true
  done
  note "$reason: $said; whatever else writes killed at once (KILL), without waiting for its writes to finish${after:+$'\n'$after}"
}
# A maintenance command writes to the storage, as GreyCat does: it runs under the same watcher. If the lock passes to
# another instance, it is stopped. Returns the command's exit code.
# The watcher of whatever writes to the storage (`$1`: its process ID), in a subprocess: it stops it as soon as the
# lock no longer belongs to this instance. Three ways to know: the keeper is dead; the keeper reports that it can no
# longer renew the lease ("stop" file); the lease has passed to another instance.
# Nothing must prevent the signal from going out. The watcher stops on no error (`set +e`), it reads the protected
# processes file once more (`recall`, which fails on nothing) and then sends the signal before writing its message
# (perhaps nobody reads the output any more), and only code 4 from `lock.sh verify` means "lock lost": a check that
# once failed to start (process refused, script briefly unreadable) says nothing about the lease.
# The signal depends on the reason. A lease passed to another instance: KILL at once (`overtaken`). A keeper gone, or
# one that can no longer renew the lease: TERM, and the time to finish writing (the lease is still this instance's,
# nobody else writes yet).
watched() {
  set +e
  trap '' TERM INT HUP QUIT PIPE
  # The stop order (USR1) waits until the reason for stopping GreyCat has been written (`telling`): otherwise the
  # launcher, seeing GreyCat dead, would send it between the stop and the message, and "lock lost" would be missing
  # from the log.
  local telling=0 stop_asked=0
  trap 'stop_asked=1; if [ "$telling" = 0 ]; then unpause; exit 0; fi' USR1
  local code since taken=0 slain=0 why=""
  while alive "$holder" && alive "$1" && [ ! -e "$PROTECTED.stop" ]; do
    recall
    renew verify
    code=$?
    if [ "$code" = 4 ]; then taken=1; break; fi
    # A keeper frozen gives up nothing: the volume failing here too, past the expiry less 3 s, is a loss all the same
    if [ "$code" != 0 ] && unrenewed; then
      taken=1
      why="$unrenewed_said, the lease may pass to another instance"
      break
    fi
    pause 1
  done
  if alive "$1"; then
    telling=1
    # The file is read again first, as the keeper does: a GreyCat recorded during the last second is stopped too, and
    # an ID already waited for (`gone`) is not. Read before the signal to `$1`, not after: `recall` would see `$1` end,
    # and the wait below would then take a process that reuses its ID for it.
    recall
    # A keeper that has left because the lease passed to another instance has already killed what writes
    # (`lock.sh`, `stop_writers KILL`). A GreyCat still alive here, its KILL not yet delivered, gets TERM, then KILL
    # from the first read of the wait below, a few milliseconds later. Both KILL check the process first: an ID that
    # has ended is never signalled.
    if [ "$taken" = 1 ]; then
      overtaken "$1" "$why" "lock lost: $2"
    else
      # The keeper is gone, or it can no longer renew the lease: the lease is still this instance's for now, nobody
      # else writes yet. GreyCat gets the usual stop, TERM, and the time to finish writing (below), as long as the
      # heartbeats succeed: none for the expiry less 3 s, and it gets KILL.
      local pid
      kill -TERM "$1" 2>/dev/null
      # and whatever else writes, as the keeper does (`stop_writers`): the GreyCat of a maintenance run stops at once,
      # without waiting for the run to pass the signal on (up to a second, `in_folder`), and even if the keeper is dead
      for pid in $writers; do
        [ "$pid" = "$1" ] || kill -TERM "$pid" 2>/dev/null
      done
      note "lock lost: $2"
    fi
    telling=0
    if [ "$stop_asked" = 1 ]; then exit 0; fi
  fi
  # Whatever writes to the storage can take a while to finish. If the keeper was killed outright (out-of-memory killer,
  # operator error), nobody else sends heartbeats: the lease would expire in the meantime and another instance would
  # come in. The watcher sends one every second anyway, while the lease still belongs to this instance, until the
  # process ends, or until the bound after which it kills it (`rescue`).
  # The bound also applies while the lock keeper is alive, so a GreyCat that ignores TERM does not run for ever.
  # If the lease passes to another instance during this wait (a normal stop, a keeper gone), the next heartbeat sees
  # it, and the time to finish writing ends there, with KILL.
  begun
  since="$begun"
  while alive "$1"; do
    recall
    if [ "$taken" = 0 ]; then
      renew verify
      code=$?
      if [ "$code" = 4 ] || { [ "$code" != 0 ] && unrenewed; }; then
        taken=1
        telling=1
        if [ "$code" = 4 ]; then
          overtaken "$1" "" "lock lost while $1 was finishing its writes: $2"
        else
          overtaken "$1" "$unrenewed_said, the lease may pass to another instance" \
            "lock lost while $1 was finishing its writes: $2"
        fi
        telling=0
        if [ "$stop_asked" = 1 ]; then exit 0; fi
      fi
    # After the loss, a writer that `slay` refused (on a start time that could not be read, `launcher_alive`) is tried
    # again on every pass. One already sent its KILL is only waited for: it may take a moment to end.
    elif [ "$slain" = 0 ] && slay "$1"; then
      slain=1
      note "process $1 killed (KILL) on a later attempt: the storage has passed to another instance"
    fi
    rescue "$1" "$since"
    pause 1
  done
  # The keeper and the start script are both dead: nobody else will release the lock. The watcher releases it once
  # nothing writes any more. A maintenance run killed outright may leave its GreyCat writing (recorded in the protected
  # processes file): the watcher stops it first, as the launcher would (`left_behind`: TERM, heartbeats, KILL at the
  # stop bound).
  if ! alive "$holder" && ! launcher_alive; then
    # the process waited for above is forgotten for good, as in `ended`: if another process reuses its ID, that
    # process is not stopped
    gone="$gone$1 "
    left_behind
    ./scripts/lock.sh release "$LOCK" 2>/dev/null
  fi
  exit 0
}
# The launcher watches over the other two for as long as something writes to the storage (`$1`), maintenance and the
# wait for GreyCat's start-up included. A vanished watcher is restarted. Returns false when the keeper has vanished
# too: nobody is watching any more, and the caller stops whatever writes (`ended`, which sends heartbeats in the
# keeper's place in the meantime).
keep_watch() {
  if alive "$watch"; then return 0; fi
  if alive "$holder"; then
    note "the watcher has vanished: restarted ($2)"
    ( watched "$1" "$2" ) &
    watch=$!
    return 0
  fi
  note "the lock keeper and the watcher have vanished: $2"
  return 1
}
# It is started by the script itself, not in a pipeline: its process ID is known to the stop (`release`), which waits
# for it before releasing the lock. Its log goes through a `tee` that ignores the process group's stop signal.
# A run that this function told to stop (keeper and watcher vanished) is a failure, even if it exits with code 0. The
# watcher and the keeper (`lock.sh`, `stop_writers`) stop it too when the lock is lost: the caller reads the lock again
# after the run, and never trusts its exit code alone.
guarded() {
  # `guarded_log=/dev/null guarded …` keeps a run's output in the application log only, out of maintenance.log
  "$@" > >(trap '' TERM INT HUP QUIT PIPE; exec tee -a "${guarded_log:-$LOG}") 2>&1 &
  maintenance=$!
  protect "$maintenance"
  local job=$maintenance
  # the watcher survives the process group's stop signals, like the keeper: it stops on USR1
  ( watched "$job" "stopping the maintenance run" ) &
  watch=$!
  local code=0 stopped=0
  while alive "$job"; do
    recall
    if ! keep_watch "$job" "stopping the maintenance run"; then
      ended "$job"
      stopped=1
      break
    fi
    pause 1
  done
  wait "$job" || code=$?
  # the run has ended and been waited for: its ID is never stopped again, even if another process reuses it
  gone="$gone$job "
  maintenance=""
  forget "$job"
  left_behind
  kill -USR1 "$watch" 2>/dev/null || true
  wait "$watch" 2>/dev/null || true
  if [ "$stopped" = 1 ]; then
    echo "the maintenance run was told to stop before it finished (exit code $code): it counts as failed" | tee -a "$LOG" >&2
    if [ "$code" = 0 ]; then code=1; fi
  fi
  return "$code"
}
# `curl_text VALUE`: sets `quoted` to the value written in double quotes for the curl configuration (-K), with
# backslashes and double quotes escaped (no control characters: refused at the start).
curl_text() {
  quoted="${1//\\/\\\\}"
  quoted="\"${quoted//\"/\\\"}\""
}
# `database_is_empty`: true if the database folder holds nothing at all, hidden entries included. A folder that cannot
# be read stops the start: nobody can tell whether it is empty.
database_is_empty() {
  local entries
  entries="$(ls -A -- "$DATABASE")" ||
    stop_on "the database $DATABASE cannot be read, so nobody can tell whether it is empty"
  [ -z "$entries" ]
}
# `in_listing PATH`: 0 if the listing of the storage folder shows the name of PATH (a file, a folder or a link, even one
# that leads nowhere), 1 if it does not, 2 if the folder cannot be listed.
# The decision rests on the listing alone, never on a test of the name (`[ -e ]`), which may answer from this machine's
# cache on a network volume. An FS Bucket is mounted over NFS version 3. On one FS Bucket shared by two machines
# (default cache times), a name this machine looked up while it was missing stays missing for 28 s after the other
# machine has created it, to `[ -e ]`, `[ -L ]`, `readlink` and a read of the file, while `ls -A` of the folder, then
# `[ -e ]`, sees it in under 20 ms, in a folder of the volume as at its root (up to 60 s by default without a listing:
# nfs(5), `acdirmax`). Why: a listing opens the folder, and the
# client then asks the server for the folder's attributes (close-to-open, which nfs(5) describes for files and the
# Linux client applies to folders too, unless the volume is mounted with `nocto`; the FS Bucket mount does not use
# it). When the folder's modification time has changed, the client drops what it held for the folder and reads the
# listing again (nfs(5), directory entry caching).
# The markers read this way (a restore or a compaction that did not finish, the proof of service) may have been written
# from another machine. lock.sh lists the folder while it acquires the lock, but a marker written after that listing
# (by an instance that resumes after it lost the lock, for example) is not in it. This machine's own writes in the
# folder are not counted on to refresh its view either.
# `ls` writes the names as they are (QUOTING_STYLE=literal): a quoting style set in the environment would hide every
# marker.
in_listing() {
  local listing
  listing="$(QUOTING_STYLE=literal ls -A -- "$STORE")" || return 2
  case $'\n'"$listing"$'\n' in *$'\n'"${1##*/}"$'\n'*) return 0 ;; esac
  return 1
}
# `in_store PATH`: true if the listing shows PATH's name (`in_listing`). A folder that cannot be listed stops the start:
# nobody can tell what lies in it.
in_store() {
  local code=0
  in_listing "$1" || code=$?
  if [ "$code" = 2 ]; then
    stop_on "the storage folder $STORE cannot be listed, so nobody can tell whether ${1##*/} lies in it"
  fi
  [ "$code" = 0 ]
}
# `placeholder_up`: if busybox is available, a minimal HTTP server answers on the port during a maintenance run, so
# that a platform watching the port does not judge the application down and redeploy it in the middle.
placeholder_up() {
  command -v busybox > /dev/null || return 0
  # a randomly named folder, for this launch alone: a fixed name would clash with another one in a shared /tmp
  placeholder_root="$(mktemp -d "${TMPDIR:-/tmp}/maintenance.XXXXXXXX")"
  echo "GreyCat maintenance in progress" > "$placeholder_root/index.html"
  busybox httpd -f -p "0.0.0.0:$PORT" -h "$placeholder_root" &
  placeholder=$!
}
# `within SECONDS COMMAND…`: runs the command, and stops it (TERM, then KILL 5 s later) once it has lasted SECONDS.
# Returns the command's code, or 124 when it was stopped. COMMAND is a program, never a shell function: a function
# would run in a subshell, and TERM would stop the subshell and leave the program running. The watchdog writes
# nothing, so that a caller that reads the command's output does not wait for it; it exits with 3 once it has stopped
# the command, 0 otherwise. The launcher waits for the command in the background: a stop signal is handled at once.
within() {
  local most="$1" job dog code=0 fired=0
  shift
  "$@" &
  job=$!
  # (`|| true` in the traps: under `set -e`, the kill of a nap already over would end the watchdog with 1)
  # The traps stop the watchdog's own background jobs (`jobs -p`), not `$nap`: a TERM between the start of a nap and
  # the line that records its number would leave that nap running, alone in the start's process group, for up to
  # SECONDS.
  ( nap=""
    trap 'kill $(jobs -p) 2>/dev/null || true; exit 0' TERM
    sleep "$most" & nap=$!
    wait "$nap" || exit 0
    trap 'kill $(jobs -p) 2>/dev/null || true; exit 3' TERM
    kill -TERM "$job" 2>/dev/null || exit 3
    sleep 5 & nap=$!
    wait "$nap" || exit 3
    kill -KILL "$job" 2>/dev/null || true
    exit 3 ) > /dev/null 2>&1 &
  dog=$!
  wait "$job" || code=$?
  kill -TERM "$dog" 2>/dev/null || true
  wait "$dog" 2>/dev/null || fired=$?
  if [ "$fired" = 3 ]; then
    return 124
  fi
  return "$code"
}
# `lock_held`: true if a heartbeat finds the lease still this launch's, and its keeper is alive. Otherwise `unheld`
# says why: a lock passed to another instance or a keeper gone, or a volume that did not answer the check (code 1).
unheld=""
lock_held() {
  local code=0
  ./scripts/lock.sh verify "$LOCK" 2>/dev/null || code=$?
  if [ "$code" = 0 ] && alive "$holder"; then return 0; fi
  case "$code" in
    0|4) unheld="the lock no longer belongs to this instance" ;;
    *) unheld="the lock could not be checked (the volume did not answer, lock.sh code $code)" ;;
  esac
  return 1
}
# The proof that this storage has served: written in the storage folder, beside the database, after the first start
# that set up every account. A database that is empty or absent while this proof exists has been lost, moved or
# cleared: GreyCat is not started on it, since it would serve an empty database as if nothing had happened. A new
# installation has no proof and starts from an empty database with no setting.
INITIALISED="$STORE/initialised"

# --- Restore -------------------------------------------------------------------------------------------------------------
# A start with GC_MAINTENANCE=restore restores, then exits: it never starts GreyCat to serve. The service comes back
# with a normal start, once the operator has removed GC_MAINTENANCE and GC_RESTORE_URL.
# The archive is restored into a new folder in the storage folder (gcdata.restoring), never into the database itself.
# Into a filled database, `greycat restore` reports success and GreyCat then fails on the mixed database (`block load
# fail`, measured on GreyCat 8.4.666): the database must be empty or absent, and it is checked before anything else.
# The new folder is moved into place only if `greycat restore` ended without an error and was never told to stop,
# `greycat stats` opens the restored database, the lock still belongs to this launch, and the database is still empty;
# then the empty database folder is removed and the restored one renamed in its place. Any error, and any stop or loss
# of the lock before the rename, leave the new folder beside the database, never in place: there is no marker to read
# and nothing to remove from the database. While the new folder exists, no start goes ahead (see below): a start that
# stops between the removal and the rename therefore serves nothing either. An existing new folder (an earlier
# restore that did not finish) also stops the restore, so that two runs never mix.
# The new folder and the database lie in the same folder, STORE (resolved at the start), on the same volume: the rename
# never crosses a volume, whether the volume is mounted on the storage folder or above it.
RESTORING="$DATABASE.restoring"
# The compaction marker: written beside the database (gcdata.compacting), before `greycat defrag`, which writes into it
# in service, and removed only once the compaction has succeeded. A compaction that is killed (platform stop, memory,
# lost machine, lost lock) leaves it behind, and while it exists no start serves: only a new compaction
# (GC_MAINTENANCE=defrag) goes ahead, and removes it once it has finished.
COMPACTING="$DATABASE.compacting"
# `in_folder FOLDER COMMAND…`: runs COMMAND as a child, in FOLDER (GreyCat writes the database `gcdata` of its current
# folder). A stop signal is passed on to the child, and a run that received one ends with a failure once the child has
# ended, whatever the child's own code: `greycat restore` that ends cleanly on TERM has still written half an archive,
# and `greycat defrag` half a compaction. Run under `guarded`, in a subshell of its own, which the watcher and the lock
# keeper stop like any maintenance run; the compaction (below) uses it too.
in_folder() {
  set +e
  local stopped=0 child="" code=0
  trap 'stopped=1; [ -z "$child" ] || kill -TERM "$child" 2>/dev/null' TERM INT HUP QUIT
  # The announcement is named relative to the server folder: it is made absolute (in this subshell only) before it
  # moves to FOLDER, so that nothing is written into FOLDER. The protected processes file is named by its absolute
  # path, in the server folder.
  ANNOUNCE="$PWD/$ANNOUNCE"
  cd "$1" || exit 1
  shift
  # GreyCat is recorded among the processes that write, besides this run: if this run is killed outright, the lock
  # keeper still sees GreyCat writing, and the launcher stops it before it goes on (`left_behind`). The child records
  # itself before it becomes GreyCat (`exec`): a kill of this run between the start of GreyCat and its record would
  # otherwise leave a GreyCat that nobody knows about. The child is a new bash, whose `$$` is its own ID, written as
  # `protect` does. A subshell would need bash's own variable for its ID, which bash 3.2 (/bin/bash on macOS) lacks.
  # A failed record (the server folder refusing the write) stops the child before GreyCat starts: GreyCat never writes
  # unrecorded.
  # Once recorded, the child checks that the launcher is still alive (see WRITER, below).
  # A stop signal received before the child's ID is known reaches nobody through the trap: a run told to stop by then
  # does not start GreyCat, and one told to stop between this check and the ID passes it on as soon as it knows the ID,
  # then once more after its first pause. Bash 3.2 (/bin/bash on macOS) loses a signal sent to a child that has just
  # been started (the child still holds this run's handlers): the second one reaches it.
  if [ "$stopped" = 1 ]; then
    echo "$1 $2: told to stop before it started: it counts as failed" >&2
    exit 1
  fi
  "$BASH" -c "$WRITER" in_folder "$PROTECTED" "$ANNOUNCE" "$ALIVE" "$$" "$@" &
  child=$!
  local early="$stopped"
  if [ "$early" = 1 ]; then kill -TERM "$child" 2>/dev/null; fi
  # No `wait` starts while GreyCat runs. A stop signal ends `wait` early, and bash (5.3, on Linux) may then lose the
  # code of a child that ended at the same moment, as when the lock keeper stops the run and GreyCat together: the
  # next `wait` for GreyCat would then wait for ever, on the `tee` of `guarded`. And a `wait` that ends early without
  # the trap having run would let this run forget a GreyCat still writing. The run therefore watches GreyCat in pauses
  # of one second in the foreground: bash runs the trap once the pause has ended, and passes the stop on to GreyCat
  # within a second. The watcher and the lock keeper stop GreyCat themselves at once. Its code is collected once it has
  # ended. Known limits: a process that takes GreyCat's ID during a pause holds the run until it ends, as for `guarded`,
  # and nothing is forgotten meanwhile; and the trap, which runs after the pause, may send TERM to that process, since
  # GreyCat stopped by the watcher or the keeper has often ended by then. The second early TERM goes only to a GreyCat
  # still alive just before; between that check and the signal, its ID may still have passed to another process.
  while alive "$child"; do
    sleep 1
    if [ "$early" = 1 ]; then
      early=0
      if alive "$child"; then kill -TERM "$child" 2>/dev/null; fi
    fi
  done
  wait "$child"
  code=$?
  forget "$child"
  if [ "$stopped" = 1 ]; then
    echo "$1 $2: told to stop before it finished (exit code $code): it counts as failed" >&2
    exit 1
  fi
  exit "$code"
}
if [ "${GC_MAINTENANCE:-}" = restore ]; then
  if in_store "$COMPACTING"; then
    echo "restore refused: $COMPACTING shows that a compaction did not finish on this storage. Nothing has been" \
      "changed and GreyCat is not started. Either compact again (GC_MAINTENANCE=defrag), or, to replace the database" \
      "with the backup, move the database aside in the storage folder, remove $COMPACTING, then start again" \
      | tee -a "$LOG" >&2
    exit 1
  fi
  if ! database_is_empty; then
    echo "restore refused: the database $DATABASE is not empty, and an archive is only restored into an empty" \
      "database. Nothing has been changed and GreyCat is not started. If $LOG shows 'restore: finished' just before," \
      "this start is a restart with the same settings: the restore is done, remove GC_MAINTENANCE and GC_RESTORE_URL." \
      "Otherwise, move the database aside in the storage folder (for example to $DATABASE.before-restore), keep it" \
      "until the restored database has been checked, then start again" | tee -a "$LOG" >&2
    exit 1
  fi
  if in_store "$RESTORING"; then
    echo "restore refused: an earlier restore that did not finish left $RESTORING behind, and it was never put in place. Remove it, then start again" | tee -a "$LOG" >&2
    exit 1
  fi
  placeholder_up
  mkdir "$RESTORING"
  archive="$RESTORING/archive.gcbkp"
  echo "restore: downloading $(date -u +%FT%TZ)" | tee -a "$LOG"
  # A signed link gives access to the whole backup: it goes through a descriptor, never as a curl argument, which any
  # process on the machine can read. A value starting with "-" is not read as an option.
  curl_text "$secret_GC_RESTORE_URL"
  # `-q`: ~/.curlrc is not read (a trace there would record the link). The machine's proxy, however, is followed: the
  # backup is elsewhere, over https, and the proxy sees only a tunnel.
  # An archive can weigh tens of GB: no total bound, but a download that stalls (under 64 KiB/s for two minutes) fails,
  # instead of holding the start indefinitely.
  # It runs in the background, and the launcher waits for it: bash runs the TERM trap only once a foreground command has
  # ended, so a stop during a download of several hours would otherwise do nothing. The orderly stop (`release`) stops
  # the download, removes the archive and the empty new folder.
  # A stop signal between the start of curl and the record of its process ID would leave curl unknown to `release`:
  # it is held back until the ID is recorded, then honoured. (A trapped signal, unlike an ignored one, is reset to its
  # default in curl, which therefore still stops on TERM.)
  stop_pending=0
  trap 'stop_pending=1' TERM INT HUP QUIT
  curl -q -fsS --retry 3 --connect-timeout 30 --speed-limit 65536 --speed-time 120 -o "$archive" -K /dev/fd/3 3< <(printf 'url = %s\n' "$quoted") &
  download=$!
  trap 'release; exit 0' TERM INT HUP QUIT
  if [ "$stop_pending" = 1 ]; then release; exit 0; fi
  downloaded=0
  wait "$download" || downloaded=$?
  download=""
  if [ "$downloaded" != 0 ]; then
    drop_download
    echo "restore: download failed, nothing has been put in place. Check the GC_RESTORE_URL link (a signed link expires), then start again" | tee -a "$LOG" >&2
    exit 1
  fi
  unset quoted
  echo "restore: $(wc -c < "$archive" | tr -d ' ') bytes, started $(date -u +%FT%TZ)" | tee -a "$LOG"
  # Measured on GreyCat 8.4.666: `greycat restore` with no archive logs "No file to restore", writes nothing and exits
  # with code 0; with a missing archive it exits with code 1; a truncated archive exits with code 1.
  # Neither `greycat restore` nor `greycat stats` has a time limit: their duration grows with the archive and has not
  # been measured on a large database (a known limit, written in extensions/sparql/docs/operations.md). A stop of the
  # launcher still ends them, within GC_STOP_TIMEOUT_SECONDS.
  failed=""
  GREYCAT="$PWD/bin/greycat"
  guarded in_folder "$RESTORING" "$GREYCAT" restore "$archive" || failed="greycat restore failed"
  rm -f "$archive"
  if [ -z "$failed" ] && [ ! -d "$RESTORING/gcdata" ]; then failed="greycat restore wrote no storage"; fi
  # `greycat stats` opens the restored storage offline, as GreyCat will: on GreyCat 8.4.666, it fails ("no store
  # here") on the storage left by a truncated archive. It also writes a log stream and a task result in the `files`
  # folder of its current folder: it runs in a check folder of its own, on the local disk, whose `gcdata` is a link to
  # the restored storage, so that the new folder holds nothing but the storage to rename.
  if [ -z "$failed" ]; then
    check_folder="$(mktemp -d "${TMPDIR:-/tmp}/restore-check.XXXXXXXX")"
    ln -s "$RESTORING/gcdata" "$check_folder/gcdata"
    # Its output (about twenty lines of node sizes) goes to the application log only:
    # maintenance.log keeps the lines an operator reads, and the result below says whether the storage opened.
    guarded_log=/dev/null guarded in_folder "$check_folder" "$GREYCAT" stats || failed="greycat stats could not open the restored storage"
    rm -rf "$check_folder"
    check_folder=""
  fi
  if [ -z "$failed" ] && ! lock_held; then failed="$unheld"; fi
  # No other launch creates the database folder again in the meantime: a launcher creates it only once it holds the
  # lock, which this one holds.
  if [ -z "$failed" ] && ! database_is_empty; then failed="the database $DATABASE is no longer empty"; fi
  if [ -z "$failed" ] && ! rmdir "$DATABASE"; then failed="the empty database folder $DATABASE could not be removed"; fi
  # A database folder present at the rename (a launcher frozen past the lock's expiry, whose lock another one took)
  # would receive the restored database inside it, as gcdata/gcdata: nothing is renamed then.
  # A folder that cannot be listed at this point fails the restore too: the database folder is already removed, and
  # the log must say why the restore did not finish.
  if [ -z "$failed" ]; then
    appeared=0
    in_listing "$DATABASE" || appeared=$?
    if [ "$appeared" = 0 ]; then failed="$DATABASE appeared again before the rename: another instance may hold the storage"; fi
    if [ "$appeared" = 2 ]; then
      failed="the storage folder $STORE cannot be listed, so nobody can tell whether $DATABASE appeared again before the rename"
    fi
  fi
  if [ -z "$failed" ] && ! mv -- "$RESTORING/gcdata" "$DATABASE"; then
    failed="the restored database could not be renamed to $DATABASE"
  fi
  if [ -n "$failed" ]; then
    echo "restore failed: $failed. Nothing has been put in place and GreyCat is not started. Read $LOG," \
      "remove $RESTORING, then start again" | tee -a "$LOG" >&2
    exit 1
  fi
  # The lock is read again once the database is in place: lost in the meantime, the restore does not finish, and
  # $RESTORING stays, so that no start serves before an operator has looked.
  if ! lock_held; then
    echo "restore failed: $unheld after the rename. The restored database is in" \
      "$DATABASE, but another instance may hold the storage. $RESTORING stays, and no start serves while it exists:" \
      "check that no other instance runs, check the database, remove $RESTORING, then start again without" \
      "GC_MAINTENANCE and GC_RESTORE_URL" | tee -a "$LOG" >&2
    exit 1
  fi
  if ! rmdir "$RESTORING" 2>/dev/null; then
    echo "restore: the restored database is in $DATABASE, but $RESTORING is not empty after the rename, and no start" \
      "serves while it exists. Read it, remove it, then start again without GC_MAINTENANCE and GC_RESTORE_URL" \
      | tee -a "$LOG" >&2
    exit 1
  fi
  if ! { date -u +%FT%TZ > "$INITIALISED"; } 2>/dev/null; then
    echo "restore: the restored database is in $DATABASE, but $INITIALISED could not be written (the volume refuses" \
      "writes). The next start that serves writes it. Remove GC_MAINTENANCE and GC_RESTORE_URL, then start again" \
      | tee -a "$LOG" >&2
    exit 1
  fi
  echo "restore: finished $(date -u +%FT%TZ), the restored database is in $DATABASE. This start does not serve it:" \
    "remove GC_MAINTENANCE and GC_RESTORE_URL, then start again" | tee -a "$LOG"
  exit 0
fi

# --- A restore that did not finish is never followed by a start that serves ------------------------------------------
# Its new folder stays beside the database. On a volume that has not served yet (no proof), the database is empty and
# would otherwise be served as a new database, as it would between the removal of the empty database folder and the
# rename.
if in_store "$RESTORING"; then
  echo "$RESTORING was left by a restore that did not finish: GreyCat is not started, since the database $DATABASE" \
    "may be empty in its place. Read $LOG, then either restore again (remove $RESTORING, then" \
    "GC_MAINTENANCE=restore), or remove $RESTORING and start again" | tee -a "$LOG" >&2
  exit 1
fi

# --- A compaction that did not finish is never followed by a start that serves ---------------------------------------
# `greycat defrag` writes into the storage in service: killed, it may leave it half compacted. Only a new compaction
# goes ahead, and it serves only once it has finished.
if in_store "$COMPACTING"; then
  # A name that the listing shows and a test of the name does not yet see (this machine's cache) is not judged here:
  # it is read as a compaction that did not finish, below.
  if [ -L "$COMPACTING" ] || { [ -e "$COMPACTING" ] && [ ! -f "$COMPACTING" ]; }; then
    echo "$COMPACTING is not the file a compaction writes: GreyCat is not started. Read it, remove it, then start again" | tee -a "$LOG" >&2
    exit 1
  fi
  if [ "${GC_MAINTENANCE:-}" != defrag ]; then
    echo "$COMPACTING was left by a compaction that did not finish: GreyCat is not started, since the database" \
      "$DATABASE may be half compacted. Read $LOG, then compact again: start with GC_MAINTENANCE=defrag, which removes" \
      "$COMPACTING once the compaction has finished, then serves" | tee -a "$LOG" >&2
    exit 1
  fi
fi

# --- A storage that has served is never replaced by an empty one --------------------------------------------------------
if in_store "$INITIALISED" && database_is_empty; then
  echo "the database $DATABASE is empty, but $INITIALISED shows that a database has been served from this volume:" \
    "GreyCat is not started on an empty database. Put the database back, or restore it (GC_MAINTENANCE=restore). To" \
    "start afresh with an empty database on purpose, remove $INITIALISED, then start again" | tee -a "$LOG" >&2
  exit 1
fi

# --- Compaction ----------------------------------------------------------------------------------------------------------
if [ "${GC_MAINTENANCE:-}" = defrag ]; then
  placeholder_up
  # The marker comes first: without it, a compaction killed in the middle would leave no trace, and the next start would
  # serve a half-compacted storage.
  if ! { date -u +%FT%TZ > "$COMPACTING"; } 2>/dev/null; then
    echo "compaction refused: $COMPACTING could not be written (the volume refuses writes), and a compaction" \
      "without it would leave no trace if it were killed. GreyCat is not started. Make the volume writable, then" \
      "start again" | tee -a "$LOG" >&2
    exit 1
  fi
  # Written to the disk before greycat defrag writes anything: a machine lost just after would otherwise keep a
  # half-compacted storage without its marker. `sync` runs within the start wait (GC_START_TIMEOUT_SECONDS) and in the
  # background: on a frozen network volume it would otherwise hold the start, and a stop signal, for ever. `sync`
  # writes every file system of the machine (a single file is not accepted everywhere): a frozen mount other than the
  # storage's also refuses the compaction, which is safe.
  synced=0
  within "$START_WAIT" sync || synced=$?
  if [ "$synced" != 0 ]; then
    why="sync failed"
    if [ "$synced" = 124 ]; then why="sync did not finish within $START_WAIT s, GC_START_TIMEOUT_SECONDS"; fi
    echo "compaction refused: $COMPACTING could not be written to the disk ($why). GreyCat is not started." \
      "Read $LOG, then start again with GC_MAINTENANCE=defrag" | tee -a "$LOG" >&2
    exit 1
  fi
  echo "compaction: started $(date -u +%FT%TZ)" | tee -a "$LOG"
  # A failed compaction stops the start: GreyCat is not started on a half-compacted storage. It runs through
  # `in_folder`, as the restore does: a `greycat defrag` told to stop (by the watcher, the lock keeper or the launcher)
  # counts as failed even if it exits with code 0. The marker stays.
  # The lock is read first, whatever the run's code: the marker is removed only while the lock still belongs to this
  # launch, and while no writer has been told to stop. A compaction that ended as the lock passed to another
  # instance proves nothing about the storage, and the log gives that reason, rather than the stop it caused.
  compacted=0
  guarded in_folder "$PWD" "$PWD/bin/greycat" defrag || compacted=$?
  # The keeper writes its `stop` file only when no heartbeat has succeeded for half the expiry (a volume that refuses
  # writes or does not answer, for example): the lock is then not known to have passed to anyone.
  why=""
  if [ -e "$PROTECTED.stop" ]; then
    why="the lock could not be kept (no heartbeat for half its expiry)"
  elif ! lock_held; then
    why="$unheld"
  fi
  if [ -n "$why" ]; then
    echo "compaction failed: $why at the end of the compaction." \
      "GreyCat is not started, and no start serves while $COMPACTING exists." \
      "Read $LOG, then compact again (GC_MAINTENANCE=defrag)" | tee -a "$LOG" >&2
    exit 1
  fi
  if [ "$compacted" != 0 ]; then
    echo "compaction failed: GreyCat is not started, and no start serves while $COMPACTING exists." \
      "Read $LOG, then compact again (GC_MAINTENANCE=defrag)" | tee -a "$LOG" >&2
    exit 1
  fi
  if ! rm -f "$COMPACTING" 2>/dev/null; then
    echo "compaction: the compaction has finished, but $COMPACTING could not be removed, and no start serves while it exists. GreyCat is not started. Remove it, then start again" | tee -a "$LOG" >&2
    exit 1
  fi
  echo "compaction: finished $(date -u +%FT%TZ)" | tee -a "$LOG"
  placeholder_down
fi
# The lock may have passed to another instance during maintenance, which was then stopped: GreyCat is not started on a
# storage that belongs to another instance.
# A heartbeat is sent right here: the keeper's next one may come up to GC_LOCK_HEARTBEAT_SECONDS later, and without this
# one, GreyCat could be started for that long after the loss.
lost=0
./scripts/lock.sh verify "$LOCK" 2>/dev/null || lost=$?
if [ "$lost" = 4 ] || ! alive "$holder"; then
  echo "lock lost before GreyCat started: stopping, without opening the storage" >&2
  exit 1
fi
# Backups go in the storage folder (backups/), on the same volume, when the project asks for them (PROJECT_BACKUPS):
# the instance's local disk is too small for an archive, and it disappears at every redeployment. GC_BACKUPS_MAX
# archives are kept. PROJECT_BACKUPS is 0 or 1, checked with the other declarations.
backup_options=()
case "$PROJECT_BACKUPS" in
  1) BACKUP_DIR="$STORE/backups"
     mkdir -p -- "$BACKUP_DIR"
     backup_options=(--backup_path="$BACKUP_DIR" --max_backup_files="${GC_BACKUPS_MAX:-3}") ;;
esac
# Is the port really that of the GreyCat started here? The calls that follow carry the storage's root token, then
# passwords. If GreyCat could not take the port (another program was already listening on it), or if another program
# is also listening on this port (macOS lets 127.0.0.1 listen alongside 0.0.0.0, and the connection goes to the most
# specific), the start wait would see an answer, and the root token would go to that other program.
# `ours` returns true only if every socket listening on the port belongs to process `$1`. On Linux (Clever Cloud, the
# pod), /proc says it: the sockets listening on this port (/proc/net/tcp and tcp6, state 0A), for all users, compared
# with those the process holds open (/proc/PID/fd). Elsewhere (macOS), lsof says which processes listen on this port.
# If nothing can tell, the answer is no.
# On Linux, the commands and processes bash starts for one check do not grow in number with the sockets of the machine
# nor with the files the process holds open: grep picks the listening lines out of the tables, and find looks for each
# listening socket among the process's descriptors (grep and find still read them all). find must know `-lname` (GNU or
# BSD find; BusyBox's does not). A find that fails for another reason than a descriptor or a process that vanished
# while it read them stops the start with its message: otherwise it would read as a port held by another program. A
# table is never read with `read`: byte by byte, the kernel would rebuild it on every read.
ours() {
  local pid="$1" hex table tables=() rows code=0 inode listening="" said line
  if [ -r /proc/net/tcp ]; then
    printf -v hex '%04X' "$PORT"
    for table in /proc/net/tcp /proc/net/tcp6; do
      if [ -r "$table" ]; then tables+=("$table"); fi
    done
    # "  sl: local_address rem_address st": a local address ending in this port, in state 0A (LISTEN). Code 1: no
    # socket listens on the port; 2: a table could not be read. Either way, the answer is no.
    rows="$(grep -h -E "^ *[0-9]+: [0-9A-F]+:$hex [0-9A-F]+:[0-9A-F]+ 0A " "${tables[@]}")" || code=$?
    [ "$code" = 0 ] || return 1
    while read -r _ _ _ _ _ _ _ _ _ inode _; do listening="$listening $inode"; done <<< "$rows"
    for inode in $listening; do
      # a found descriptor is a line of its own; find starts each of its errors with "find:"
      code=0
      said="$(find "/proc/$pid/fd" -lname "socket:\[$inode\]" -print 2>&1)" || code=$?
      case $'\n'"$said" in
        *$'\n'"/proc/$pid/fd/"*) continue ;;
      esac
      if [ "$code" != 0 ] && [ -d "/proc/$pid" ]; then
        while IFS= read -r line; do
          case "$line" in
            *"No such file or directory") ;;
            *) echo "the check of port $PORT cannot read the descriptors of process $pid with find ($line). It needs a find that knows -lname (GNU or BSD find): stopping" >&2
               exit 1 ;;
          esac
        done <<< "$said"
      fi
      return 1
    done
    return 0
  fi
  if command -v lsof > /dev/null; then
    [ "$(lsof -nP -iTCP:"$PORT" -sTCP:LISTEN -t 2>/dev/null | sort -u)" = "$pid" ]
    return
  fi
  return 1
}
# Calls to GreyCat on this machine go through no proxy. curl follows `http_proxy` and `ALL_PROXY` even towards
# 127.0.0.1, and reads ~/.curlrc: the root token and the passwords would go unencrypted to the proxy, or into a trace,
# and the start wait would get its 200 from the proxy. `ours` checks who listens on the port, not where the connection
# goes. Every local curl therefore carries `-q` first (no ~/.curlrc) and `--noproxy '*'`. The greycat command does not
# follow the proxy (measured on GreyCat 8.4.666): it is still started without any proxy variable, so that a future
# version that read them would not send the root token there.
WITHOUT_PROXY=(env -u http_proxy -u HTTP_PROXY -u https_proxy -u HTTPS_PROXY -u all_proxy -u ALL_PROXY -u no_proxy -u NO_PROXY)
no_proxy_env() {
  "${WITHOUT_PROXY[@]}" "$@"
}
# The longest wait for one call of the greycat command during the start: 30 s, or GC_START_TIMEOUT_SECONDS if shorter.
# A GreyCat that accepts the connection without answering would otherwise hold the start until its own request
# timeout (GREYCAT_REQUEST_TTL, 2 h): GC_START_TIMEOUT_SECONDS is only read between two calls.
CALL_MAX=$(( START_WAIT < 30 ? START_WAIT : 30 ))
# `ours_or_stop WHAT`: stops the script, without sending anything, if the port is not held by the GreyCat started here
# alone.
ours_or_stop() {
  if ! ours "$server"; then
    echo "port $PORT is not held by the GreyCat started here alone (process $server): GreyCat could not take it, or another program is listening on it. $1 not sent, stopping. Find what is listening on this port, stop it, then start again" >&2
    exit 1
  fi
}
# GreyCat records itself among the processes that write before it becomes GreyCat (`exec`), then checks that the
# launcher is still alive (WRITER), as in `in_folder`: a launcher killed around the start of GreyCat would otherwise
# leave a GreyCat that the lock keeper does not know about, and the keeper would release the lock while it serves.
"$BASH" -c "$WRITER" serve "$PROTECTED" "$ANNOUNCE" "$ALIVE" "$$" \
  bin/greycat serve --port="$PORT" --store="$STORE_SIZE" --cache="$CACHE" \
  ${backup_options[@]+"${backup_options[@]}"} &
server=$!
# As soon as GreyCat is started: if the lock passes to another instance, the watcher stops it. The watcher starts
# before the start wait, not after. It survives the process group's stop signals (it stops on USR1) and sends a
# heartbeat every second, whether the keeper lives or not: an instance whose keeper is frozen, or that was frozen as a
# whole for longer than the expiry, sees that the lock belongs to another within the second.
( watched "$server" "stopping GreyCat" ) &
watch=$!
unwatched=0
# The wait is counted in elapsed seconds, and each curl attempt lasts 5 s at most. Without a maximum duration, a program
# that holds the port without ever answering (GreyCat frozen during start-up, or another program on this port) would
# block the first attempt for ever: GC_START_TIMEOUT_SECONDS would not be honoured, and a lock lost in the meantime
# would stop GreyCat without the script ever stopping.
begun
waited_from="$begun"
echo "GreyCat started (process $server): answer expected within $START_WAIT s (GC_START_TIMEOUT_SECONDS)"
ready=0
while elapsed "$waited_from"; [ "$elapsed" -lt "$START_WAIT" ]; do
  # an answer counts only if the port is held by this GreyCat: an answer from another program holding the port does
  # not mean that GreyCat has started (see `ours`, above)
  if curl -q -s --noproxy '*' -m 5 -o /dev/null "http://127.0.0.1:$PORT/" && ours "$server"; then ready=1; break; fi
  # GreyCat stopped during start-up, on its own or because the lock was lost: no point waiting
  alive "$server" || break
  # the launcher starts watching as soon as GreyCat is started, not after its start-up
  if ! keep_watch "$server" "stopping GreyCat"; then
    ended "$server"
    unwatched=1
    break
  fi
  pause 1
done
if ! alive "$server"; then
  code=0
  if [ "$unwatched" = 0 ]; then wait "$server" || code=$?; fi
  echo "GreyCat stopped during start-up (code $code): read its log above" >&2
  exit 1
fi
# A live GreyCat that has never answered does not count as started.
# Stopping, without sending it anything; `release` stops it and releases the lock.
if [ "$ready" != 1 ]; then
  echo "GreyCat did not answer within $START_WAIT s (GC_START_TIMEOUT_SECONDS): stopping, no account is set up. Read its log above" >&2
  exit 1
fi
# The registrations made by `main` (project.sh, PROJECT_START_CHECK): GreyCat 8.4.666 does not stop on an error raised
# in `main`, writes nothing about it, and serves without the registrations that follow it (checks on uploaded files,
# scan of files/, background rounds). The check function returns "registrations: complete" if nothing is missing,
# otherwise what is missing. GreyCat runs `main` as a task and answers in the meantime: the check is repeated every
# second, within the same wait as the start-up (GC_START_TIMEOUT_SECONDS, counted from the launch). Whatever is still
# missing at the deadline stops the start, before any account is set up.
if [ -n "${PROJECT_START_CHECK:-}" ]; then
  while :; do
    ours_or_stop "the storage's root token (registration check)"
    called=0
    said="$(within "$CALL_MAX" "${WITHOUT_PROXY[@]}" bin/greycat call --url="http://127.0.0.1:$PORT" "$PROJECT_START_CHECK" 2>&1)" || called=$?
    if [ "$called" = 124 ]; then
      echo "start-up: $PROJECT_START_CHECK did not answer within $CALL_MAX s: GreyCat accepts connections without answering. Read its log above: stopping, no account is set up" >&2
      exit 1
    elif [ "$called" != 0 ]; then
      said="call failed: $said"
    fi
    case "$said" in *"registrations: complete"*) break ;; esac
    elapsed "$waited_from"
    if [ "$elapsed" -ge "$START_WAIT" ]; then
      echo "start-up: registrations from main are missing after $START_WAIT s (GC_START_TIMEOUT_SECONDS; $PROJECT_START_CHECK: $said). Read GreyCat's log above: stopping, no account is set up" >&2
      exit 1
    fi
    pause 1
  done
  unset said
fi
# Accounts are created or updated at every start, with passwords read at the start of the script (outside any
# environment), never displayed.
# create on an existing account only changes its role.
# The greycat command takes anything starting with "--" for one of its options: a name or role "--url=..." would send
# the call, and the root token, to another address; "--zz" would stop the start.
# Such a value is never passed to the command: the account is left as it is, and the log records it, without the value.
# A password is never passed as a command argument: any process on the machine can read the others' arguments (ps).
# `bin/greycat call` cannot read its arguments from anywhere else: the password therefore goes in the body of an HTTP
# call to GreyCat, which curl reads on its standard input; the address and the root token reach it through a separate
# descriptor. printf is a shell builtin: nothing secret appears on any process's command line.
account() {
  local value
  for value in "$1" "$2"; do
    case "$value" in
      --*) echo "account $1: its name or role starts with '--', which the greycat command would take for an option. Account not updated: change this value." >&2
           return 0 ;;
    esac
  done
  # a password is written in JSON: double quotes and backslashes escaped. A control character has no place in a
  # password: the account is left as it is, and the log records it, without the value.
  case "$3" in
    *[[:cntrl:]]*) echo "account $1: its password contains a control character. Account not updated: change this value." >&2
                   return 0 ;;
  esac
  # the greycat command calls GreyCat on this port with the root token, as curl does next
  ours_or_stop "the storage's root token (account $1)"
  # the address is given as an option: it takes precedence over GREYCAT_URL (measured on GreyCat 8.4.666)
  local called=0
  within "$CALL_MAX" "${WITHOUT_PROXY[@]}" bin/greycat call --url="http://127.0.0.1:$PORT" runtime::Identity::create "$1" "$2" > /dev/null || called=$?
  if [ "$called" = 124 ]; then
    echo "account $1: runtime::Identity::create did not answer within $CALL_MAX s: GreyCat accepts connections without answering. Read its log above: stopping" >&2
    exit 1
  elif [ "$called" != 0 ]; then
    echo "account $1: runtime::Identity::create failed (code $called). Read GreyCat's log above: stopping" >&2
    exit 1
  fi
  ours_or_stop "the storage's root token (account $1)"
  local name="${1//\\/\\\\}" secret="${3//\\/\\\\}" root
  name="${name//\"/\\\"}"
  secret="${secret//\"/\\\"}"
  root="$(< gcdata/security/token)"
  curl -q -sS --noproxy '*' -m 30 -f -o /dev/null -K /dev/fd/3 --data-binary @- \
    3< <(printf 'url = "http://127.0.0.1:%s/runtime::Identity::set_password"\nheader = "Authorization: %s"\nheader = "Content-Type: application/json"\n' "$PORT" "$root") \
    <<< "[\"$name\",\"$secret\"]"
}
# the admin account, the human administrator's: the role the project gives it (PROJECT_ADMIN_ROLE, admin if it gives
# none), or the one in GC_ADMIN_ROLE, for example full_admin to see other accounts' tasks, the scheduler and the logs in
# the Explorer.
if [ -n "${secret_GC_ADMIN_PASSWORD:-}" ]; then account admin "${GC_ADMIN_ROLE:-$PROJECT_ADMIN_ROLE}" "$secret_GC_ADMIN_PASSWORD"; fi
# the project's accounts (project.sh): the role of their name, or the one their item names
for item in $PROJECT_ACCOUNTS; do
  account_parts "$item"
  value_of "$account_secret"
  if [ -n "$value" ]; then account "$account_name" "$account_role" "$value"; fi
done
unset value
# Every account is set up: this storage has served. The proof stays beside the database, outside it (see INITIALISED).
# A short outage of the volume stops nothing else (see lock.sh): a proof that cannot be written yet is logged once, and
# tried again every second while GreyCat serves.
proof_logged=0
record_service() {
  [ ! -e "$INITIALISED" ] || return 0
  if ! { date -u +%FT%TZ > "$INITIALISED"; } 2>/dev/null; then
    if [ "$proof_logged" = 0 ]; then
      if in_listing "$INITIALISED"; then
        echo "$INITIALISED could not be written (the volume refuses writes): tried again every second. Its name is" \
          "already in the storage folder (a link that leads nowhere?): an empty database is still refused at the" \
          "next start" >&2
      else
        echo "$INITIALISED could not be written (the volume refuses writes): tried again every second. Until it is" \
          "written, an empty database is not refused at the next start" >&2
      fi
      proof_logged=1
    fi
  fi
}
record_service
# Every account is set up: GET /ready now answers 200 (see the readiness file, above). The warm-up that follows is not
# waited for: it stops nothing when it fails, and GreyCat serves in the meantime.
# `ready_written` is set only once the write has succeeded: `release` removes the file only if this launch wrote it.
printf 'ready\n' > "$READY"
ready_written=1
echo "GreyCat is ready: accounts set up, GET /ready answers 200"
# GC_WARM_UP=1: the lines of GC_WARM_UP_FILE (PROJECT_WARM_UP_FILE by default) are run in the background
# by the project's warm-up function, so that their data has already been read when the first client arrives. GreyCat
# serves in the meantime, and a failed warm-up stops nothing.
# The warm-up runs in a subprocess of this script, with no new program: it reads its password from a variable that is
# not exported, and nothing puts it into an environment. It always exits with 0: `set +e`.
if [ "$warm_up" = 1 ]; then
  # the warm-up logs in with a password: same rule as for the root token
  ours_or_stop "the warm-up password"
  (
    set +e
    if [ -n "$PROJECT_WARM_UP_PASSWORD" ]; then
      value_of "$PROJECT_WARM_UP_PASSWORD"
      printf -v "$PROJECT_WARM_UP_PASSWORD" '%s' "$value"
    fi
    # shellcheck disable=SC2034  # read by warmup.sh, sourced on the next line
    GC_WARM_UP_PASSWORD="${secret_GC_WARM_UP_PASSWORD:-}"
    source ./scripts/warmup.sh "${GC_WARM_UP_FILE:-$PROJECT_WARM_UP_FILE}" "http://127.0.0.1:$PORT"
  ) &
fi
# The script lives as long as GreyCat does; a stop signal interrupts this wait and runs `release`, which exits with 0.
# It also watches over the other two. A watcher killed on its own is reported and restarted. If the keeper has vanished
# too, nobody is watching any more: GreyCat is stopped here, and `ended` sends heartbeats in the keeper's place while
# it finishes.
while alive "$server"; do
  if ! keep_watch "$server" "stopping GreyCat"; then unwatched=1; break; fi
  record_service
  pause 1
done
if alive "$server"; then ended "$server"; fi
# GreyCat stopped without being asked to: a crash, or a stop on loss of the lock. The script logs it and exits with a
# failure: a crashed GreyCat does not pass for a normal stop. The code is GreyCat's, or 1 if it returned zero.
code=0
if [ "$unwatched" = 0 ]; then wait "$server" 2>/dev/null || code=$?; fi
kill -USR1 "$watch" 2>/dev/null || true
echo "GreyCat stopped with code $code without a stop order (crash, or lock lost: read the lines above)" >&2
if [ "$code" = 0 ]; then code=1; fi
exit "$code"
