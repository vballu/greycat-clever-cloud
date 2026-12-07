#!/usr/bin/env bash
# The `secrets` job of the continuous integration (.forgejo/workflows/ci.yml and leak-scan-schedule.yml): gitleaks, at a
# pinned version checked against its SHA-256 checksum, over every commit of the run that develop and main do not have
# yet, and over their messages, with the two commands of the pre-push hook (scripts/hooks/pre-push).
#
#   scripts/ci/leak_scan.sh    run from the root of a full clone whose remote `origin` is the forge
#
# The workflow sets these variables from the event; nothing else sets them:
#   EVENT_NAME    push, pull_request or schedule;
#   EVENT_SHA     the commit of the run;
#   EVENT_TAG     the tag of a tag push, empty otherwise;
#   EVENT_BRANCH  the pushed branch, or the head branch of a pull request, empty otherwise;
#   EVENT_BASE    the merge base of a pull request, or the tip before a push, empty otherwise.
#
# What is read:
#   - a branch other than develop and main, its pull request, or a tag: every commit of the tip that develop and main of
#     the remote do not have. A push without a run ("[skip ci]") is therefore read by the next run of the branch;
#   - develop and main themselves: from the merge base of the pull request, or from the tip before the push. Without a
#     known base (new branch, base missing from the clone after a forced push), the whole history of the tip. An old
#     leak then keeps the job red until it is removed from the history: this is intended;
#   - the scheduled run (leak-scan-schedule.yml, daily): every commit of the branches and tags of the remote that
#     develop and main do not have, so that a push without a run that nothing followed is still read;
#   - a tag is followed to the end of its chain: the message of every tag of the chain is read, and a chain that does
#     not end on a commit fails the job. The scheduled run follows the chain of every tag of the remote.
# Found values are never written to the job log (--redact). The script never runs `set -x`.
set -euo pipefail
# Every git call to the forge gives up once it has moved less than 1 KiB per second for 60 s: a forge that stops
# answering fails the job at once, not at its timeout.
export GIT_HTTP_LOW_SPEED_LIMIT=1024 GIT_HTTP_LOW_SPEED_TIME=60

# the same as scripts/platform/verify_on_platform.sh (checked by scripts/platform/test_continuous_integration.py)
GITLEAKS_VERSION=8.30.1
GITLEAKS_SHA256=551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb

fail() {
  echo "secrets: $*" >&2
  exit 1
}

event="${EVENT_NAME:-}"
case "$event" in push|pull_request|schedule) ;; *) fail "EVENT_NAME must be push, pull_request or schedule: the workflow sets it" ;; esac
tip="${EVENT_SHA:-}"
[[ "$tip" =~ ^[0-9a-f]{40}$ ]] || fail "EVENT_SHA must be the commit of the run: the workflow sets it"
tag="${EVENT_TAG:-}"
branch="${EVENT_BRANCH:-}"
base="${EVENT_BASE:-}"

# git reads no setting of the user of the machine (~/.gitconfig: url.*.insteadOf would change the remote that is read);
# gitleaks runs git too
export GIT_CONFIG_GLOBAL=/dev/null
work="$(mktemp -d "${TMPDIR:-/tmp}/secrets.XXXXXXXX")"
# the work folder goes with the job, even on failure
trap '/bin/rm -rf "$work"' EXIT
# -q: curl does not read ~/.curlrc. --max-time: a stalled download fails the job instead of holding it to its timeout.
curl -q -fsSL --retry 3 --connect-timeout 30 --max-time 600 -o "$work/gitleaks.tar.gz" "https://github.com/gitleaks/gitleaks/releases/download/v$GITLEAKS_VERSION/gitleaks_${GITLEAKS_VERSION}_linux_x64.tar.gz"
echo "$GITLEAKS_SHA256  $work/gitleaks.tar.gz" | sha256sum -c -
tar -xzf "$work/gitleaks.tar.gz" -C "$work" gitleaks

# The commit at the end of the chain of a tag, in $obj. The message of every tag of the chain is kept for gitleaks
# stdin; a chain that does not end on a commit fails the job, as in the hook.
: > "$work/tags"
tag_target() {
  obj="$(git rev-parse "$1")"
  while [ "$(git cat-file -t "$obj")" = tag ]; do
    git cat-file -p "$obj" >> "$work/tags"
    obj="$(git cat-file -p "$obj" | sed -n '1s/^object //p')"
  done
  if [ "$(git cat-file -t "$obj" 2>/dev/null)" != commit ]; then
    fail "tag ${1#refs/tags/} does not point to a commit at the end of its chain"
  fi
}
if [ -n "$tag" ]; then
  git fetch -q origin "+refs/tags/$tag:refs/tags/$tag"
  tag_target "refs/tags/$tag"
  tip="$obj"
elif [ "$event" = schedule ]; then
  git fetch -q origin "+refs/heads/*:refs/remotes/origin/*" "+refs/tags/*:refs/tags/*"
  for ref in $(git for-each-ref --format='%(refname)' refs/tags); do tag_target "$ref"; done
fi
# The reference branches: what develop and main of the remote carry is read by their own runs. A new forge may carry
# develop before main, or neither yet: a missing branch excludes nothing, so the range only grows. Without both, the
# whole history of the tip is read. A stale remote-tracking ref of a missing branch is removed: it would hide commits.
# Only "no such branch" (exit 2 of ls-remote) is skipped: a remote that cannot be read fails the job.
exclude=""
for name in develop main; do
  code=0
  git ls-remote --exit-code --heads origin "refs/heads/$name" > /dev/null || code=$?
  if [ "$code" = 0 ]; then
    git fetch -q origin "+refs/heads/$name:refs/remotes/origin/$name"
    exclude="$exclude refs/remotes/origin/$name"
  elif [ "$code" = 2 ]; then
    git update-ref -d "refs/remotes/origin/$name"
    echo "secrets: origin has no $name branch: its commits are not excluded from the scan" >&2
  else
    fail "could not read the branch $name of origin (git ls-remote exit $code)"
  fi
done

# The masks of gitleaks. gitleaks reads them in the folder it scans, and a tag run or the scheduled run has no guard
# (tests/test_guard.py). A .gitleaks.toml, which could allow a whole path or rule, is refused, and so are the variables
# that give one.
# An allowlist, .gitleaksignore, is refused too, file or link, even empty: the fingerprint of a real token, which
# gitleaks gives for a pushed commit, would hide it everywhere. gitleaks runs without any allowlist.
unset GITLEAKS_CONFIG GITLEAKS_CONFIG_TOML
if [ -e .gitleaks.toml ] || [ -L .gitleaks.toml ]; then
  fail ".gitleaks.toml is refused: it would change the rules of gitleaks. Remove it"
fi
if [ -e .gitleaksignore ] || [ -L .gitleaksignore ]; then
  fail ".gitleaksignore is refused: it would hide leaks from gitleaks. Remove it"
fi

# The commits to read. develop and main are named in full: otherwise a tag named origin/develop would come before the
# fetched branch, and empty the range.
if [ "$event" = schedule ]; then
  range="--remotes=origin --tags${exclude:+ --not$exclude}"
elif [ -z "$tag" ] && { [ "$branch" = develop ] || [ "$branch" = main ]; }; then
  range="$tip"
  if [ -n "$base" ] && [ "$base" != 0000000000000000000000000000000000000000 ] && git cat-file -e "$base^{commit}" 2>/dev/null; then
    range="$base..$tip"
  fi
else
  range="$tip${exclude:+ --not$exclude}"
fi

# The end-of-line mark of gitleaks makes it skip the line. Every added line of the range that carries it (merges
# included, even if removed later) carries the whole phrase of a fake test value, everywhere. The guard only checks it
# at the tip of a branch: a tag alone and the scheduled run would escape it.
# A file header ("+++ ") is read only right after its "diff --git" line, before the first "@@": an added line that
# starts with "++" is also written "+++", and would change the file that is read. The allowed places of the guard are
# not exempt: the whole phrase is required there too. Only the faulty files are written, never the line.
git log -p -m --text --no-textconv --no-ext-diff --src-prefix=a/ --dst-prefix=b/ --format= $range \
  | LC_ALL=C awk '
      BEGIN { m = "gitleaks" ":allow"; phrase = "fake local test value (" m ")" }
      /^diff --git / { head = 1; file = ""; next }
      head && /^\+\+\+ / { file = substr($0, 5); sub(/^b\//, "", file); next }
      head && /^@@/ { head = 0 }
      head { next }
      /^\+/ && index($0, m) && !index($0, phrase) { print "secrets: " file ": an added line carries the gitleaks mark without \"fake local test value (...)\"" > "/dev/stderr"; bad = 1 }
      END { exit bad }'

# The changes of every commit, merges included (-m), files marked binary or export-ignore included.
# --redact: a found value is never written to the job log
"$work/gitleaks" git . --log-opts="-m --text --no-textconv $range" --no-banner --redact --exit-code 1
# The messages of the same commits, those of the tag chains, and those of the tags of the clone: gitleaks git does not
# read them
{ git log --format=%B $range; cat "$work/tags"; git for-each-ref --format="%(contents)" refs/tags; } | "$work/gitleaks" stdin --no-banner --redact --exit-code 1
