#!/usr/bin/env bash
# Verification of the repository on a bare Linux x86_64 machine, started for a single job: continuous integration of
# the repository (.forgejo/workflows/ci.yml) runs this script in each verification job, then the machine stops when it
# returns.
#
#   scripts/platform/verify_on_platform.sh
#
# The script installs what the machine lacks, at pinned versions checked by their SHA-256 checksum:
# Rust (rustup, then the RUST_VERSION toolchain, with rustfmt and clippy), cargo-nextest, uv, gitleaks, OpenTofu,
# GreyCat in each program folder (scripts/link_launcher.sh, then the install_greycat.sh of deploy/launcher),
# and, for the full tier, the W3C suites at the revision pinned in fetch_suites.sh. Then it runs `scripts/verify.sh`
# at the tier PLATFORM_VERIFY_LEVEL, in an emptied environment: none of the variables of the platform (PORT, CC_…,
# INSTANCE_…) reaches the tests.
#
# Its last line gives the result, for whoever looks for it in the log of the machine:
#   VERIFY PASSED (level <level>[, group <group>], code 0, commit <commit>, nonce <nonce>)
#   VERIFY PARTIAL (level <level>, step|from <step>, code 3, commit <commit>, nonce <nonce>)
#   VERIFY FAILED (level <level>[, group <group>][, step|from <step>], code <code>, commit <commit>, nonce <nonce>)
# "level" is the name of the field; its value is the tier of verify.sh (quick or full).
# The line of a group speaks for that group only: the tier passes only when each of its groups passes (verify.sh,
# --group).
# A verification reduced by PLATFORM_VERIFY_STEP or PLATFORM_VERIFY_FROM that passes says PARTIAL, never PASSED, and
# each line gives its tier: the line of a single step cannot pass for that of a full tier. It returns 3,
# everywhere: with 0, a continuous integration job started without FORGEJO_ACTIONS or GITHUB_ACTIONS would be green.
# The local mode of verify.sh that makes it return 0 (--accept-partial) is never passed here.
# The nonce is PLATFORM_VERIFY_NONCE, drawn at random by whoever starts the verification ("none" without it). The
# tests do not receive it: a line that they would write cannot pass for this one.
# The script returns this code. A job runs only once: it is not restarted in a loop, and needs no
# port and no inbound traffic (docs/verification.md, "Verifying on the platform").
#
# Settings, set in the environment of the machine:
#   PLATFORM_VERIFY_LEVEL  quick or full (full by default): continuous integration sets it for each job;
#   PLATFORM_VERIFY_GROUP  optional: run only this group of steps, whole (verify.sh --group). Each continuous
#                        integration job has its own, fixed in .forgejo/workflows/ci.yml, and it must be the one
#                        that the job names (GITHUB_JOB, verify-<group>). An unknown group, or one without steps at the
#                        tier, stops everything before the installation;
#   VERIFY_PROCESSES   the number of processes of the suites in parallel (see verify.sh), PROCESSES by default;
#   PLATFORM_VERIFY_STEP   optional: run only this step of the tier (verify.sh --step), for a benchmark;
#   PLATFORM_VERIFY_FROM  optional: resume at this step (verify.sh --from), after a fix.
#                        These two settings are refused in continuous integration (FORGEJO_ACTIONS or GITHUB_ACTIONS set
#                        to true), where the tier must also match the run: full for a pull request,
#                        develop and main.
#   PLATFORM_VERIFY_NONCE  optional: 32 hexadecimal digits, drawn on each run.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"

# --- pinned versions ------------------------------------------------------------------------------------------------
# Each checksum is the one of the published archive, the same as the one that rustup, cargo-nextest, uv and gitleaks
# publish next to their archives. Changing a version means taking its checksum the same way.
RUSTUP_VERSION=1.29.3
RUSTUP_SHA256=b1c8cb14e30889e7e2999e6b69e62d9e9b9ffc0f4df8180564d306d9680e6c55
# the latest stable Rust toolchain, as in the workstation tests; at least the rust-version of Cargo.toml (checked by
# verify.sh)
RUST_VERSION=1.100.0
UV_VERSION=0.13.10
UV_SHA256=bf65ac1a0af10f92c522d91ac096c7c0a39657647b155577e7836c2cbbb4526c
GITLEAKS_VERSION=8.30.1
GITLEAKS_SHA256=551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb
# the test runner of the bridge: a timeout per test and a stop at the first failure
# (extensions/sparql/bridge/.config/nextest.toml)
NEXTEST_VERSION=0.9.152
NEXTEST_SHA256=d039b43c3e0958441b6ad0a39c8884d018b3d2e8fb9928f209074b1100b5e17a
# OpenTofu, for the tofu steps (the tests of the modules and of the examples)
TOFU_VERSION=1.13.10
TOFU_SHA256=c1f0d6b34d8328f963d3b1ad10896fae30a6c6890596190ffef477dab991090f
# The number of processes of the suites in parallel: one per core of a 16-core runner.
PROCESSES=16

# The commit of the final line is the one checked out in the folder that is verified, never a value of the environment:
# another job on the same machine, or a folder left by an earlier one, cannot pass for this commit. GITHUB_SHA (a
# continuous integration job) and CC_COMMIT_ID (a deployed Task) must name that same commit, or everything stops before
# the installation. In a continuous integration job, CC_COMMIT_ID is the commit of the runner: only GITHUB_SHA counts.
commit="$(git -C "$ROOT" rev-parse HEAD 2> /dev/null || echo unknown)"
case "$commit" in *[!0-9a-f]*|'') commit=unknown ;; esac
work=""
job_tmp=""
started=$(date +%s)
# the tier of verify.sh; an unknown value stops everything before the installation, without being printed
level="${PLATFORM_VERIFY_LEVEL:-full}"
case "$level" in quick|full) ;; *) level=unknown ;; esac
nonce="${PLATFORM_VERIFY_NONCE:-}"
[[ "$nonce" =~ ^[0-9a-f]{32}$ ]] || nonce=none
# the group of verify.sh; a malformed value stops everything before the installation, without being printed
group="${PLATFORM_VERIFY_GROUP:-}"
case "$group" in [!a-z]*|*[!a-z-]*) group=unknown ;; esac
group_scope="${group:+, group $group}"
# the selection of steps passed to verify.sh, and its form in the final line (filled from the settings)
selection=()
scope=""

# The final line, written whatever happens, even on an installation error: without it, the caller waits for its timeout.
final() {
  local code=$?
  trap - EXIT
  if [ -n "$work" ]; then /bin/rm -rf "$work"; fi
  if [ -n "$job_tmp" ]; then /bin/rm -rf "$job_tmp"; fi
  echo "verify_on_platform: finished in $(( $(date +%s) - started )) s"
  # verify.sh returns 3 for a reduced verification that passed; 0 under a reduction counts the same
  if [ -n "$scope" ] && { [ "$code" = 0 ] || [ "$code" = 3 ]; }; then
    code=3
    echo "VERIFY PARTIAL (level $level$group_scope$scope, code 3, commit $commit, nonce $nonce)"
  elif [ "$code" != 0 ]; then
    echo "VERIFY FAILED (level $level$group_scope$scope, code $code, commit $commit, nonce $nonce)"
  else
    echo "VERIFY PASSED (level $level$group_scope, code 0, commit $commit, nonce $nonce)"
  fi
  exit "$code"
}
trap final EXIT
trap 'echo "verify_on_platform: interrupted" >&2; exit 130' INT
trap 'echo "verify_on_platform: stopped" >&2; exit 143' TERM

fail() {
  echo "verify_on_platform: $*" >&2
  exit 1
}
phase() {
  echo "verify_on_platform: $* ($(( $(date +%s) - started )) s)"
}

# --- settings ---------------------------------------------------------------------------------------------------------
[ "$level" != unknown ] || fail "PLATFORM_VERIFY_LEVEL must be quick or full"
[ "$group" != unknown ] || fail "PLATFORM_VERIFY_GROUP must be a group name of verify.sh (lower-case letters and hyphens, starting with a letter)"
# The settings of this script are the five below: any other name under its prefix (a misspelt PLATFORM_VERIFY_GRUOP)
# would be ignored, and the whole tier would run in its place. It stops everything, with its name, never its value.
while IFS= read -r name; do
  case "$name" in
    PLATFORM_VERIFY_LEVEL|PLATFORM_VERIFY_GROUP|PLATFORM_VERIFY_STEP|PLATFORM_VERIFY_FROM|PLATFORM_VERIFY_NONCE) ;;
    *) fail "$name: setting unknown to this script (typo?). Its settings: PLATFORM_VERIFY_LEVEL, PLATFORM_VERIFY_GROUP, PLATFORM_VERIFY_STEP, PLATFORM_VERIFY_FROM, PLATFORM_VERIFY_NONCE" ;;
  esac
done < <(compgen -e | grep -E '^PLATFORM_VERIFY_' || true)
announced_by=GITHUB_SHA
if [ "${FORGEJO_ACTIONS:-}" = true ] || [ "${GITHUB_ACTIONS:-}" = true ]; then
  [ -n "${GITHUB_SHA:-}" ] || fail "GITHUB_SHA is missing: a continuous integration job verifies the commit of its event"
elif [ -z "${GITHUB_SHA:-}" ] && [ -n "${CC_COMMIT_ID:-}" ]; then
  announced_by=CC_COMMIT_ID
fi
if [ -n "${!announced_by:-}" ] && [ "${!announced_by}" != "$commit" ]; then
  fail "$announced_by is not the commit checked out in $ROOT ($commit): this folder does not belong to the job. Check out the commit in a folder of this job alone, or unset CC_COMMIT_ID when the machine deploys another repository"
fi
if [ -n "${PLATFORM_VERIFY_NONCE:-}" ] && [ "$nonce" = none ]; then
  fail "PLATFORM_VERIFY_NONCE must be 32 hexadecimal digits, drawn at random by whoever starts the verification"
fi
processes="${VERIFY_PROCESSES:-$PROCESSES}"
# In continuous integration (Forgejo Actions sets FORGEJO_ACTIONS, and GITHUB_ACTIONS for compatibility), the job
# runs its whole tier: PLATFORM_VERIFY_STEP would make it green after one step, PLATFORM_VERIFY_LEVEL=quick after the
# quick tier on develop. Both are refused. Only .forgejo/workflows/ci.yml sets the environment of the job: Forgejo
# passes no repository variable to it on its own, and the workflow takes no input when a run starts.
if [ "${FORGEJO_ACTIONS:-}" = true ] || [ "${GITHUB_ACTIONS:-}" = true ]; then
  for setting in PLATFORM_VERIFY_STEP PLATFORM_VERIFY_FROM; do
    [ -z "${!setting:-}" ] || fail "$setting is refused in continuous integration: the job runs the whole tier. Remove it from the workflow"
  done
  if [ "${GITHUB_EVENT_NAME:-}" = pull_request ] || [ "${GITHUB_REF:-}" = refs/heads/develop ] || [ "${GITHUB_REF:-}" = refs/heads/main ]; then
    [ "$level" = full ] || fail "tier $level in a run that requires the full tier (.forgejo/workflows/ci.yml): set PLATFORM_VERIFY_LEVEL as the workflow does"
  fi
  # Each job carries its group in its id, verify-<group>: both must name the same group, so that one group set
  # in the wrong place cannot pass for the eight.
  [ -n "$group" ] || fail "PLATFORM_VERIFY_GROUP is missing: each continuous integration job passes a group (.forgejo/workflows/ci.yml)"
  [ "${GITHUB_JOB:-}" = "verify-$group" ] \
    || fail "group $group is not the one the job id names (verify-<group>): fix PLATFORM_VERIFY_GROUP in .forgejo/workflows/ci.yml"
fi
for setting in PLATFORM_VERIFY_STEP PLATFORM_VERIFY_FROM; do
  value="${!setting:-}"
  [ -n "$value" ] || continue
  # a step name starts with a letter: never an option of verify.sh (--accept-partial)
  case "$value" in
    [!a-z]*|*[!a-z-]*) fail "$setting must be a step name of verify.sh (lower-case letters and hyphens, starting with a letter)" ;;
  esac
  if [ "$setting" = PLATFORM_VERIFY_STEP ]; then selection+=(--step "$value"); scope="$scope, step $value"
  else selection+=(--from "$value"); scope="$scope, from $value"; fi
done
if [ -n "$group" ]; then
  [ -z "$scope" ] || fail "PLATFORM_VERIFY_GROUP cannot be combined with PLATFORM_VERIFY_STEP or PLATFORM_VERIFY_FROM: a group runs whole"
  # the groups are defined in verify.sh alone: it gives those that have steps at the tier
  known="$("$BASH" "$ROOT/scripts/verify.sh" "$level" --groups < /dev/null | cut -d ' ' -f 1)" \
    || fail "verify.sh $level --groups failed: the groups of the tier cannot be read"
  if ! printf '%s\n' "$known" | grep -qx -- "$group"; then
    fail "PLATFORM_VERIFY_GROUP: unknown group '$group' at the $level tier. Groups of the tier: $(echo $known)"
  fi
  selection+=(--group "$group")
fi

# --- the machine ------------------------------------------------------------------------------------------------------
# The archives installed here are those for Linux x86_64, like the service machines.
[ "$(uname -s) $(uname -m)" = "Linux x86_64" ] || fail "this script installs the Linux x86_64 tools, the machine is $(uname -s) $(uname -m)"
missing=""
for tool in git curl tar unzip cc sha256sum; do
  command -v "$tool" > /dev/null || missing="$missing $tool"
done
[ -z "$missing" ] || fail "system commands not found:$missing (PATH: $PATH)"
git -C "$ROOT" rev-parse --is-inside-work-tree > /dev/null 2>&1 || fail "$ROOT is not a git repository: the guard and the conformance reports need one"
# a modified tracked file, or an untracked file outside .gitignore, would not be what the commit says
if [ -n "$(git -C "$ROOT" status --porcelain)" ]; then
  git -C "$ROOT" status --porcelain >&2
  fail "the deployed folder does not match its commit (above)"
fi
# The verification tools look for their settings in each parent folder of the folder they run in: a new HOME,
# RUSTUP_HOME and CARGO_HOME change nothing there. cargo reads .cargo/config.toml (or .cargo/config); the rustup
# proxy (cargo, rustc) reads rust-toolchain.toml (or rust-toolchain), which chooses the toolchain; rustfmt reads
# rustfmt.toml (or .rustfmt.toml) and clippy reads clippy.toml (or .clippy.toml), which change the format and clippy
# steps (disable_all_formatting would pass any file); uv reads uv.toml (package
# index, mirror and checksums of the Pythons), pyproject.toml (a project) and .python-version; pytest reads pytest.toml,
# pytest.ini, pyproject.toml, tox.ini or setup.cfg (the tests chosen), and conftest.py (code run at each step).
# Such a file above the repository, left by a previous job on the same machine (in the HOME of the machine, if
# the builds folder is below it), would silently distort the verification: refused before the installation. A single
# list, for all the tools: a flag per tool (uv --no-config, pytest -c) would cover neither rustup nor the
# conftest.py, and --no-config would also remove the [tool.uv] of the pyproject.toml files of the repository.
ABOVE_REPOSITORY=(.cargo/config.toml .cargo/config rust-toolchain.toml rust-toolchain rustfmt.toml .rustfmt.toml
                  clippy.toml .clippy.toml uv.toml pyproject.toml
                  .python-version .python-versions pytest.toml .pytest.toml pytest.ini .pytest.ini tox.ini setup.cfg
                  conftest.py)
dir="$(dirname "$ROOT")"
while :; do
  for name in "${ABOVE_REPOSITORY[@]}"; do
    if [ -e "$dir/$name" ] || [ -L "$dir/$name" ]; then
      fail "${dir%/}/$name is above the repository: a verification tool would read it. Remove it, or deploy the repository elsewhere"
    fi
  done
  [ "$dir" != / ] || break
  dir="$(dirname "$dir")"
done
phase "commit $commit, $(getconf _NPROCESSORS_ONLN) cores, $(awk '/^MemTotal/ { printf "%d GiB of memory", $2 / 1048576 }' /proc/meminfo 2> /dev/null || true), $(df -Pk "$ROOT" | awk 'NR == 2 { printf "%d GiB free", $4 / 1048576 }')"

work="$(mktemp -d "${TMPDIR:-/tmp}/platform-verify.XXXXXXXX")"

# download URL FILE CHECKSUM: the downloaded file, refused if its SHA-256 checksum is not the expected one
download() {
  local have
  # -q: curl does not read ~/.curlrc. --max-time: a stalled download fails the job instead of holding it to its timeout.
  curl -q -fsSL --retry 3 --connect-timeout 30 --max-time 600 -o "$2" "$1"
  have="$(sha256sum "$2" | cut -d ' ' -f 1)"
  [ "$have" = "$3" ] || fail "$1: checksum $have, expected $3. File refused, nothing is installed."
}

# --- the tools --------------------------------------------------------------------------------------------------------
# The environment of the installations and of the verification: emptied, then rebuilt from what is needed. The variables
# of the platform do not reach the tests: PORT=8080, for example, would change the port of a test server. Nothing is
# added for GreyCat: the bridge refuses any GREYCAT_ setting it does not know (GREYCAT_WORKERS would stop the
# conformance suite). HOME is new, empty, in the work folder: uv (~/.config/uv/uv.toml), cargo
# ($CARGO_HOME/config.toml), curl and git read there no setting left by a previous job on the same machine. RUSTUP_HOME
# and CARGO_HOME are new too, and no RUSTUP_ or CARGO_ variable of the machine goes through: rustup-init runs there, and
# takes the toolchain from the official server, over https (RUSTUP_DIST_SERVER and RUSTUP_UPDATE_ROOT set here). With
# the environment of the machine, a RUSTUP_DIST_SERVER over http would choose the manifest and its checksums.
mkdir "$work/home" "$work/bin"
rustup_home="$work/rustup" cargo_home="$work/cargo"
clean=(env -i "HOME=$work/home" "USER=${USER:-$(id -un)}" "LOGNAME=${LOGNAME:-$(id -un)}" "LANG=C.UTF-8" "LC_ALL=C.UTF-8"
       "PATH=$cargo_home/bin:$work/bin:$PATH" "RUSTUP_HOME=$rustup_home" "CARGO_HOME=$cargo_home"
       "RUSTUP_DIST_SERVER=https://static.rust-lang.org" "RUSTUP_UPDATE_ROOT=https://static.rust-lang.org/rustup"
       "TMPDIR=${TMPDIR:-/tmp}")

phase "installing Rust $RUST_VERSION"
download "https://static.rust-lang.org/rustup/archive/$RUSTUP_VERSION/x86_64-unknown-linux-gnu/rustup-init" "$work/rustup-init" "$RUSTUP_SHA256"
chmod 755 "$work/rustup-init"
# rustup itself checks each component of the toolchain against the checksum of its manifest, taken from the official
# server. rustfmt and clippy serve the format and clippy steps of the bridge (verify.sh, group bridge).
"${clean[@]}" "$work/rustup-init" -y -q --no-modify-path --profile minimal --component rustfmt,clippy --default-toolchain "$RUST_VERSION"

phase "installing uv $UV_VERSION, gitleaks $GITLEAKS_VERSION and cargo-nextest $NEXTEST_VERSION"
download "https://github.com/astral-sh/uv/releases/download/$UV_VERSION/uv-x86_64-unknown-linux-gnu.tar.gz" "$work/uv.tar.gz" "$UV_SHA256"
download "https://github.com/gitleaks/gitleaks/releases/download/v$GITLEAKS_VERSION/gitleaks_${GITLEAKS_VERSION}_linux_x64.tar.gz" "$work/gitleaks.tar.gz" "$GITLEAKS_SHA256"
tar -xzf "$work/uv.tar.gz" -C "$work/bin" --strip-components 1 uv-x86_64-unknown-linux-gnu/uv uv-x86_64-unknown-linux-gnu/uvx
tar -xzf "$work/gitleaks.tar.gz" -C "$work/bin" gitleaks
download "https://github.com/nextest-rs/nextest/releases/download/cargo-nextest-$NEXTEST_VERSION/cargo-nextest-$NEXTEST_VERSION-x86_64-unknown-linux-gnu.tar.gz" "$work/nextest.tar.gz" "$NEXTEST_SHA256"
tar -xzf "$work/nextest.tar.gz" -C "$work/bin" cargo-nextest

"${clean[@]}" rustc --version
"${clean[@]}" uv --version
"${clean[@]}" gitleaks version
"${clean[@]}" cargo-nextest --version

phase "installing OpenTofu $TOFU_VERSION"
download "https://github.com/opentofu/opentofu/releases/download/v$TOFU_VERSION/tofu_${TOFU_VERSION}_linux_amd64.zip" "$work/tofu.zip" "$TOFU_SHA256"
unzip -q -o "$work/tofu.zip" tofu -d "$work/bin"
"${clean[@]}" tofu version

# The launcher of deploy/launcher, linked into each program (its scripts/, ignored by git), installs GreyCat there at
# the versions of its project.gcl.
phase "installing GreyCat"
for program in extensions/sparql/server examples/hello examples/metrics; do
  "${clean[@]}" "$BASH" "$ROOT/scripts/link_launcher.sh" "$ROOT/$program"
  "${clean[@]}" "$BASH" "$ROOT/$program/scripts/install_greycat.sh"
done

# the W3C conformance suite is in the full tier only
if [ "$level" = full ]; then
  phase "W3C suites"
  # at the revision that fetch_suites.sh pins, which it checks
  "${clean[@]}" "$BASH" "$ROOT/extensions/sparql/w3c-conformance/fetch_suites.sh"
fi

# --- the verification -------------------------------------------------------------------------------------------------
# The temporary files of the tests of the verification scripts (VERIFY_BASETEMP_DIR of verify.sh): beside the
# repository, on the disk of the job (the folder of the job, in continuous integration), not under /tmp. On the
# runners, /tmp is a memory file system much smaller than that disk, and these tests, which copy a fake repository
# each, would fill it ("No space left on device"). The other suites keep /tmp: their test GreyCat servers write their
# storage there, and run faster on it than on the disk of the job.
# Removed at the end.
beside="$(dirname "$ROOT")"
job_tmp="$(mktemp -d "$beside/verify-tmp.XXXXXXXX")"
phase "verification, level $level, $processes processes${selection[*]:+, ${selection[*]}}, temporary files of the verification scripts on a disk with $(df -Pk "$job_tmp" | awk 'NR == 2 { printf "%d GiB free", $4 / 1048576 }')"
code=0
"${clean[@]}" "VERIFY_BASETEMP_DIR=$job_tmp" "VERIFY_PROCESSES=$processes" "VERIFY_LOGS_DIR=$work/logs" \
  "$BASH" "$ROOT/scripts/verify.sh" "$level" ${selection[@]+"${selection[@]}"} < /dev/null || code=$?
exit "$code"
