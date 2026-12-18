"""Tests of the continuous integration on Forgejo Actions: the workflows (.forgejo/workflows/ci.yml and
leak-scan-schedule.yml), read as YAML, the `secrets` job (scripts/ci/leak_scan.sh), run with fake curl and gitleaks and
with the real gitleaks, and the lookup of an open pull request (scripts/ci/open_pull_request.py), run against a fake
forge.

What is checked:
- the tiers: quick for a push to a branch, full for a push to develop or main and for a pull request into develop or
  main; a branch with an open pull request gets its verification from the pull request run only; a tag push runs the
  `secrets` job alone, and so does the daily scheduled run;
- one verification job per group of scripts/verify.sh, with its group fixed in the file: at each tier, the jobs that run
  are exactly the groups with steps (verify.sh --groups), and a full-tier run asks for the number of runners that
  ci.yml and docs/verification.md state; a pull request from a fork runs every job, like any other pull request;
- each job asks for its runner by a repository variable (SECRETS_RUNNER_TAG, CHECKS_RUNNER_TAG) that the files do not
  set, without a default; without them, Forgejo creates the run as failed, with a message that names both; no other
  variable, no Actions secret, no input when a run starts;
- each job runs on the host (no container), has a timeout (15 minutes for `secrets`, 60 for a group), and checks out
  the commit of the event the same way, with the token in the Authorization header only;
- gitleaks is at the version and checksum of verify_on_platform.sh, never with a list of exceptions; no job writes its
  commands or its variables to the log (set -x);
- the `secrets` job refuses an archive with another checksum; run with the real gitleaks on real repositories, it reads
  every commit of the run that develop and main of the remote do not have (on develop and main themselves, from the
  merge base of the pull request or the tip before the push, the whole history without a known base), the files marked
  export-ignore, and the messages of the commits and tags, with the commands of the pre-push hook; a push without a run
  ("[skip ci]") is read by the next one, and a tag is followed to the commit it points to;
- develop and main named in full in the range, the masks of gitleaks checked by the job, the scheduled run that reads
  the branches and tags of the remote and follows each chain of tags;
- the end-of-line mark of gitleaks checked on every added line, neither ~/.gitconfig nor ~/.curlrc read;
- the file of a marked line read only in the header of its block, and the whole phrase required everywhere;
- gitleaks without an allowlist: a .gitleaksignore is refused before gitleaks, on every run, and no option of gitleaks
  gives one.

The expressions of the workflows are evaluated here by a small reader of the only forms they use (context paths,
'strings', ==, !=, !, &&, ||, parentheses, format()): another form fails the test, so that the reader follows the files.
Its format() fails the way Forgejo's does: the refusal of a run without its runner tags relies on that failure.

Run from the root of the repository:
    uv run --with pytest --with pyyaml pytest -rfEs scripts/platform/test_continuous_integration.py
"""
import hashlib
import http.server
import io
import json
import os
import re
import secrets
import shutil
import string
import subprocess
import sys
import tarfile
import threading
from pathlib import Path

import pytest
import yaml

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
WORKFLOWS = ROOT / ".forgejo" / "workflows"
CI_PATH = WORKFLOWS / "ci.yml"
SCHEDULE_PATH = WORKFLOWS / "leak-scan-schedule.yml"
CI = yaml.safe_load(CI_PATH.read_text())
SCHEDULE = yaml.safe_load(SCHEDULE_PATH.read_text())
SECRETS_NAME = "scripts/ci/leak_scan.sh"
SECRETS_SCRIPT = (ROOT / SECRETS_NAME).read_text()
PULL_REQUEST_SCRIPT = ROOT / "scripts" / "ci" / "open_pull_request.py"
PLATFORM_NAME = "scripts/platform/verify_on_platform.sh"
PLATFORM = (ROOT / PLATFORM_NAME).read_text()
# The runners a full-tier run asks for at once, as ci.yml and docs/verification.md state it: the eight groups and
# `security checks`, which does not wait for `secrets`.
RUNNERS_OF_A_FULL_RUN = 9
# The two repository variables of the runner tags, set by each installation.
RUNNER_TAGS = {"SECRETS_RUNNER_TAG", "CHECKS_RUNNER_TAG"}
JOBS = CI["jobs"]
VERIFICATIONS = {name: job for name, job in JOBS.items() if name.startswith("verify-")}
ALL_JOBS = {("ci.yml", name): job for name, job in JOBS.items()} | {
    ("leak-scan-schedule.yml", name): job for name, job in SCHEDULE["jobs"].items()}


def triggers(workflow):
    """The `on` of a workflow. PyYAML reads the key `on` as the boolean true (YAML 1.1)."""
    assert ("on" in workflow) != (True in workflow), workflow.keys()
    return workflow.get("on", workflow.get(True))


def level_groups(level):
    """The groups of the tier that have steps, read from verify.sh, the only source of the groups."""
    done = subprocess.run(["bash", str(ROOT / "scripts" / "verify.sh"), level, "--groups"], capture_output=True,
                          text=True, check=True)
    return [line.split()[0] for line in done.stdout.splitlines()]


def step(job, name):
    found = [s for s in job["steps"] if s.get("name") == name]
    assert len(found) == 1, (name, [s.get("name") for s in job["steps"]])
    return found[0]


# --- a small reader of the expressions of the workflows -----------------------------------------------------------------

TOKEN = re.compile(r"\s*(?:(?P<string>'(?:[^']|'')*')|(?P<op>==|!=|&&|\|\||[()!,])|(?P<name>[A-Za-z_][\w.-]*))")


class ExpressionError(Exception):
    """An error of the evaluation, as Forgejo raises it: it fails the creation of a run when it comes from a matrix."""


def tokens(text):
    out, at = [], 0
    text = text.strip()
    while at < len(text):
        m = TOKEN.match(text, at)
        assert m and m.end() > at, f"form unknown to the test at {text[at:]!r}"
        kind = m.lastgroup
        value = m.group(kind)
        out.append((kind, value[1:-1].replace("''", "'") if kind == "string" else value))
        at = m.end()
        while at < len(text) and text[at].isspace():
            at += 1
    return out


def act_format(text, *args):
    """format() of the expressions of Forgejo (forgejo/runner, act/exprparser/functions.go), for what the workflows
    need: {N} is replaced, {{ and }} are escaped, any other text between braces is an error that quotes the text."""
    out, at = "", 0
    while at < len(text):
        c = text[at]
        if c == "{" and text[at + 1:at + 2] == "{":
            out, at = out + "{", at + 2
        elif c == "{":
            end = text.find("}", at)
            if end < 0:
                raise ExpressionError(f"Unclosed brackets. The following format string is invalid: '{text}'")
            index = text[at + 1:end]
            if not index.isdigit():
                raise ExpressionError(f"The following format string is invalid: '{text}'")
            if int(index) >= len(args):
                raise ExpressionError(f"The following format string references more arguments than were supplied: '{text}'")
            out, at = out + str(args[int(index)]), end + 1
        elif c == "}":
            # Forgejo panics on a lone } followed by another character: the workflows never write one
            assert text[at + 1:at + 2] == "}", f"lone closing brace in a format string: {text!r}"
            out, at = out + "}", at + 2
        else:
            out, at = out + c, at + 1
    return out


def truthy(value):
    return value not in (None, "", False, 0)


def lookup(path, contexts):
    value = contexts
    for part in path.split("."):
        value = value.get(part) if isinstance(value, dict) else None
    return value


def evaluate(text, contexts):
    """The value of an expression, with `${{ … }}` around it or not. Like Forgejo: && and || return one of their
    operands and stop early, a missing property is null, == and != compare strings without case, null as ''."""
    text = text.strip()
    if text.startswith("${{"):
        assert text.endswith("}}") and text.count("${{") == 1, f"one whole expression expected: {text!r}"
        text = text[3:-2]
    items = tokens(text)
    position = 0

    def peek():
        return items[position] if position < len(items) else (None, None)

    def take(expected=None):
        nonlocal position
        kind, value = peek()
        assert expected is None or value == expected, f"expected {expected!r}, got {value!r} in {text!r}"
        position += 1
        return kind, value

    def primary():
        kind, value = take()
        if kind == "string":
            return value
        if value == "(":
            result = either()
            take(")")
            return result
        if value == "!":
            return not truthy(primary())
        assert kind == "name", f"form unknown to the test: {value!r} in {text!r}"
        if peek()[1] == "(":
            assert value == "format", f"function unknown to the test: {value}"
            take("(")
            args = [either()]
            while peek()[1] == ",":
                take(",")
                args.append(either())
            take(")")
            return act_format(*args)
        return lookup(value, contexts)

    def comparison():
        left = primary()
        while peek()[1] in ("==", "!="):
            op = take()[1]
            right = primary()
            same = str("" if left is None else left).lower() == str("" if right is None else right).lower()
            left = same if op == "==" else not same
        return left

    def both():
        left = comparison()
        while peek()[1] == "&&":
            take()
            if not truthy(left):
                # stops early: the right side is not evaluated, as in Forgejo
                skip_operand(stop=(")", ",", "||", "&&"))
                continue
            left = comparison()
        return left

    def either():
        left = both()
        while peek()[1] == "||":
            take()
            if truthy(left):
                skip_operand(stop=(")", ","))
                continue
            left = both()
        return left

    def skip_operand(stop):
        nonlocal position
        depth = 0
        while position < len(items):
            value = items[position][1]
            if depth == 0 and items[position][0] == "op" and value in stop:
                return
            depth += value == "("
            depth -= value == ")"
            position += 1

    result = either()
    assert position == len(items), f"text left after the expression: {items[position:]} in {text!r}"
    return result


def test_the_expression_reader_follows_forgejo():
    """null and '' are false; && and || return an operand and stop early; == ignores case; format() quotes the text
    of an invalid format string, like Forgejo."""
    assert evaluate("vars.A && 'yes' || 'no'", {"vars": {}}) == "no"
    assert evaluate("vars.A && 'yes' || 'no'", {"vars": {"A": ""}}) == "no"
    assert evaluate("vars.A && 'yes' || 'no'", {"vars": {"A": "x"}}) == "yes"
    assert evaluate("x.y != 'true'", {}) is True and evaluate("x.y == 'TRUE'", {"x": {"y": "true"}}) is True
    assert evaluate("!(a == 'b') && c", {"a": "b", "c": "z"}) is False
    assert evaluate("'set' || format('{oops}')", {}) == "set"
    assert evaluate("format('a {0} {{b}}', 'c')", {}) == "a c {b}"
    with pytest.raises(ExpressionError, match=r"The following format string is invalid: '\{oops\}'"):
        evaluate("'' || format('{oops}')", {})
    with pytest.raises(AssertionError, match="form unknown"):
        evaluate("a < b", {})


REPOSITORY = "owner/repository"


def context(event, ref, open_pull_request=None, head_ref="", payload=None, variables=None, secrets_result="success"):
    """The contexts of a run for an event: github (the event), needs (the result and the outputs of `secrets`), vars."""
    ref_type = "tag" if ref.startswith("refs/tags/") else "branch" if ref.startswith("refs/heads/") else ""
    ref_name = ref.split("/", 2)[2] if ref_type else ref.removeprefix("refs/")
    outputs = {} if open_pull_request is None else {"open_pull_request": open_pull_request}
    return {"github": {"event_name": event, "ref": ref, "ref_type": ref_type, "ref_name": ref_name,
                       "head_ref": head_ref, "sha": "ab12" * 10, "event": payload or {}, "repository": REPOSITORY},
            "needs": {"secrets": {"result": secrets_result, "outputs": outputs}},
            "vars": {"SECRETS_RUNNER_TAG": "light-runner", "CHECKS_RUNNER_TAG": "sixteen-cores"} if variables is None else variables}


def running_verifications(contexts):
    """The verification jobs that run for these contexts, with the tier their step receives."""
    out = {}
    for name, job in VERIFICATIONS.items():
        if truthy(evaluate(job["if"], contexts)):
            out[name] = evaluate(step(job, "Verify")["env"]["PLATFORM_VERIFY_LEVEL"], contexts)
    return out


PULL_REQUEST = {"pull_request": {"merge_base": "cd34" * 10, "head": {"repo": {"full_name": REPOSITORY}}}}
CASES = {
    "push to a branch": (context("push", "refs/heads/feature/x", "false"), "quick"),
    "push to a branch, lookup skipped": (context("push", "refs/heads/feature/x"), "quick"),
    "push to develop": (context("push", "refs/heads/develop", "false"), "full"),
    "push to main": (context("push", "refs/heads/main", "false"), "full"),
    "pull request": (context("pull_request", "refs/pull/3/head", head_ref="feature/x", payload=PULL_REQUEST), "full"),
    "pull request from develop": (context("pull_request", "refs/pull/4/head", head_ref="develop", payload=PULL_REQUEST),
                                  "full"),
}


@pytest.mark.parametrize("case", CASES)
def test_each_run_has_its_tier(case):
    """At each tier, one job per group with steps, no more, no less, all at that tier: the tier passes only when each
    of them does."""
    contexts, tier = CASES[case]
    running = running_verifications(contexts)
    assert sorted(running) == sorted(f"verify-{group}" for group in level_groups(tier))
    assert set(running.values()) == {tier}


@pytest.mark.parametrize("result", ["failure", "cancelled", "skipped", ""])
@pytest.mark.parametrize("case", CASES)
def test_no_verification_starts_unless_the_secret_scan_passed(case, result):
    """On Forgejo 17, a job whose `needs` did not succeed still starts when its own `if` is true (for a skipped need,
    docs/verification.md; a failed need goes through the same evaluation). Each verification job therefore opens its
    `if` with the result of `secrets`: a commit that carries a secret takes no runner. After a failed `secrets`, its
    outputs are empty, so the test empties them too."""
    contexts, _ = CASES[case]
    contexts = {**contexts, "needs": {"secrets": {"result": result, "outputs": {}}}}
    assert running_verifications(contexts) == {}
    for name, job in VERIFICATIONS.items():
        assert job["if"].startswith("needs.secrets.result == 'success' && ("), name


def test_the_runners_of_forks_are_a_written_requirement():
    """The jobs run on the host of the runner: the approved code of a fork can read its registration file. ci.yml and
    docs/verification.md make one machine per job, destroyed after it, a requirement for runners that serve forks, say
    that a distinct job user is not enough, and write how a fork's own ci.yml can make a check `skipped`. Forgejo 17
    documents no `permissions` key: the file sets none, rather than a key that would only look like a limit."""
    header = CI_PATH.read_text().split("\nname:", 1)[0]
    document = (ROOT / "docs" / "verification.md").read_text()
    for text in (header, document):
        flat = " ".join(text.replace("#", " ").split())
        assert "one machine per job, destroyed after it" in flat
        assert "or a job user" not in flat
        assert "`if: false`" in text
    assert "A job user distinct from the user of the runner is not enough on its own" in document
    assert "| Runners that serve forks |" in document
    assert "registration file of the runner (`.runner`)" in document
    assert "permissions" not in CI and all("permissions" not in job for job in ALL_JOBS.values())


def test_each_verification_job_has_its_group_fixed_in_the_file():
    """The group is a literal of the step, named after the job; nothing changes it. The jobs are the groups of the full
    tier, which holds every group."""
    for name, job in VERIFICATIONS.items():
        assert step(job, "Verify")["env"]["PLATFORM_VERIFY_GROUP"] == name.removeprefix("verify-"), name
        assert "env" not in job, name
    assert sorted(VERIFICATIONS) == sorted(f"verify-{group}" for group in level_groups("full"))
    assert set(level_groups("quick")) < set(level_groups("full"))


def test_a_full_run_asks_for_the_runners_the_documents_state():
    """An installation sizes its runners from the number the documents give: the groups of the full tier, which start
    after `secrets`, and `security checks`, which does not wait for it."""
    assert len(level_groups("full")) + 1 == RUNNERS_OF_A_FULL_RUN
    assert "nine runners at once are the eight groups and\n# `security checks`" in CI_PATH.read_text()
    assert "nine runners at once are the eight groups and `security checks`" in (
        ROOT / "docs" / "verification.md").read_text()


@pytest.mark.parametrize("ref", ["refs/heads/feature/x", "refs/heads/develop"])
def test_a_branch_with_an_open_pull_request_gets_only_the_pull_request_verification(ref):
    """A push to a branch with an open pull request into develop or main also starts a pull request run, at the full
    tier: the push run starts no verification job, and takes no second set of runners."""
    assert running_verifications(context("push", ref, "true")) == {}
    lookup_step = step(JOBS["secrets"], "Look for an open pull request of the branch")
    assert lookup_step["id"] == "pull_requests"
    assert JOBS["secrets"]["outputs"] == {"open_pull_request": "${{ steps.pull_requests.outputs.open }}"}
    assert evaluate(lookup_step["if"], context("push", ref)) is True
    for event, other in (("push", "refs/tags/v1.0.0"), ("pull_request", "refs/pull/3/head")):
        assert evaluate(lookup_step["if"], context(event, other)) is False
    assert 'python3 -I scripts/ci/open_pull_request.py' in lookup_step["run"]
    assert 'open="$(python3' in lookup_step["run"], "a failed lookup must fail the step"


def test_a_tag_runs_only_the_secrets_job():
    """A tag push starts a run: without it, a commit carried by a tag alone would be read by none. It runs `secrets`
    alone."""
    assert running_verifications(context("push", "refs/tags/v1.0.0", "false")) == {}
    assert "if" not in JOBS["secrets"]
    assert "if" not in SCHEDULE["jobs"]["secrets"]


@pytest.mark.parametrize("head", [{"repo": {"full_name": "someone/repository"}}, {"repo": None}, {}],
                         ids=["fork", "deleted fork", "no head"])
def test_a_pull_request_from_a_fork_runs_every_job(head):
    """A pull request from another repository runs every job, like one from this repository: its checks never stay
    `skipped`, since a required check that is `skipped` lets a merge through on Forgejo 17 (Forgejo 17.0.2). The forge
    holds its run until a maintainer approves it, and gives it a
    read-only token and no secret: no job reads a secret, and no condition names the origin of the head."""
    payload = {"pull_request": {"merge_base": "cd34" * 10, "head": head}}
    same = context("pull_request", "refs/pull/3/head", head_ref="feature/x", payload=PULL_REQUEST)
    for open_pull_request in (None, "true", "false"):
        fork = context("pull_request", "refs/pull/3/head", open_pull_request, head_ref="feature/x", payload=payload)
        assert running_verifications(fork) == running_verifications(same), open_pull_request
    assert set(running_verifications(same)) == set(VERIFICATIONS)
    assert "if" not in JOBS["secrets"]
    for name, job in VERIFICATIONS.items():
        assert "head.repo" not in job["if"], name
    assert not re.search(r"(?<![\w.])secrets\.", CI_PATH.read_text()), "no job reads an Actions secret"


def test_the_triggers_take_no_input():
    """ci.yml: every push (branches and tags) and the pull requests into develop or main. leak-scan-schedule.yml: the
    daily schedule alone. No workflow_dispatch, no inputs: no variable is passed when a run starts."""
    assert triggers(CI) == {"push": {}, "pull_request": {"branches": ["develop", "main"]}}
    on = triggers(SCHEDULE)
    assert list(on) == ["schedule"] and len(on["schedule"]) == 1
    minute, hour, *rest = on["schedule"][0]["cron"].split()
    assert minute.isdigit() and hour.isdigit() and rest == ["*", "*", "*"], on
    for path in (CI_PATH, SCHEDULE_PATH):
        text = path.read_text()
        assert not re.search(r"^\s*(?:workflow_dispatch|workflow_call|inputs)\s*:", text, re.M), path.name
        assert not re.search(r"\binputs\.\w", text), path.name


def test_the_jobs_come_in_order():
    """The verification jobs wait for `secrets`, and run only when it passed."""
    assert set(JOBS) == {"secrets", *VERIFICATIONS}
    for name, job in VERIFICATIONS.items():
        assert job["needs"] == "secrets", name
        assert not re.search(r"\b(always|failure|cancelled)\(", job["if"]), name
    assert set(SCHEDULE["jobs"]) == {"secrets"}


def test_each_job_asks_for_its_runner_by_its_repository_variable_and_runs_on_the_host():
    for (workflow, name), job in ALL_JOBS.items():
        expected = "SECRETS_RUNNER_TAG" if name == "secrets" else "CHECKS_RUNNER_TAG"
        assert job["runs-on"] == f"${{{{ vars.{expected} }}}}", (workflow, name)
        assert not {"container", "services", "uses"} & set(job), (workflow, name)
        assert all("uses" not in s for s in job["steps"]), (workflow, name)


def test_the_files_set_no_runner_tag_and_read_no_other_setting():
    """The product sets no runner tag: each installation sets SECRETS_RUNNER_TAG and CHECKS_RUNNER_TAG as variables
    of its repository. The workflows read no other variable and no Actions secret, and never write these names."""
    for path in (CI_PATH, SCHEDULE_PATH):
        text = path.read_text()
        assert set(re.findall(r"\bvars\.(\w+)", text)) == RUNNER_TAGS, path.name
        # the secrets context of Forgejo (Actions secrets); needs.secrets is the job
        assert not re.search(r"(?<![\w./-])secrets\.(?!sh\b)", text), path.name
        assert not re.search(r"^\s*(SECRETS|CHECKS)_RUNNER_TAG\s*:", text, re.M), path.name
    for workflow in (CI, SCHEDULE):
        assert "env" not in workflow and "defaults" not in workflow
        for job in workflow["jobs"].values():
            assert "env" not in job and "defaults" not in job


MESSAGE = ("Set the repository variables SECRETS_RUNNER_TAG and CHECKS_RUNNER_TAG in Settings, Actions, Variables: the "
           "jobs choose their runners by these tags")


@pytest.mark.parametrize("workflow", ["ci.yml", "leak-scan-schedule.yml"])
def test_a_run_without_its_runner_tags_fails_when_forgejo_creates_it(workflow):
    """Fail fast: without SECRETS_RUNNER_TAG or CHECKS_RUNNER_TAG (unset or empty), the jobs would wait forever for a
    runner. Forgejo evaluates the matrix of `secrets` when it creates the run, and a failed evaluation creates the run
    as failed, with the error (forgejo/runner act/jobparser, "failure to evaluate strategy.matrix"). The error quotes
    the text of format(), which names both variables and where to set them. Both set, the matrix is a plain value."""
    job = ALL_JOBS[(workflow, "secrets")]
    assert job["name"] == "secret scan", "the job keeps its name: a matrix value would be added to it otherwise"
    matrix = job["strategy"]["matrix"]
    assert list(matrix) == ["runner_tags"] and len(matrix["runner_tags"]) == 1
    expression = matrix["runner_tags"][0]
    labels = {"SECRETS_RUNNER_TAG": "light-runner", "CHECKS_RUNNER_TAG": "sixteen-cores"}
    assert evaluate(expression, {"vars": labels}) == "set"
    for missing in RUNNER_TAGS:
        alone = {name: value for name, value in labels.items() if name != missing}
        for variables in (alone, {**alone, missing: ""}):
            with pytest.raises(ExpressionError) as refused:
                evaluate(expression, {"vars": variables})
            assert str(refused.value) == f"The following format string is invalid: '{{0}}: {{{MESSAGE}}}'"
    with pytest.raises(ExpressionError):
        evaluate(expression, {"vars": {}})
    # The text holds no other brace and no "}}", which would end the expression early. {0} is there for actionlint,
    # which requires each format string to use its arguments.
    assert expression.count("{") == 4 and expression.count("}") == 4
    assert "format('{0}: {" in expression and "}', 'Missing runner tags')" in expression


def test_both_workflows_refuse_a_run_without_its_tags_the_same_way():
    assert ALL_JOBS[("ci.yml", "secrets")]["strategy"] == ALL_JOBS[("leak-scan-schedule.yml", "secrets")]["strategy"]


def test_each_job_has_its_timeout():
    for key, job in ALL_JOBS.items():
        assert isinstance(job["timeout-minutes"], int), key
    for key in (("ci.yml", "secrets"), ("leak-scan-schedule.yml", "secrets")):
        assert ALL_JOBS[key]["timeout-minutes"] == 15
    # a group, 2 to 5 minutes with the installation on GreyCat 8.4.666 and a 16-core Linux x86_64 runner, fits in its
    # timeout of 60 minutes
    for job in VERIFICATIONS.values():
        assert job["timeout-minutes"] == 60


def test_gitleaks_is_the_one_of_the_platform_script():
    for name in ("GITLEAKS_VERSION", "GITLEAKS_SHA256"):
        pattern = rf"^{name}=(\S+)$"
        assert re.search(pattern, SECRETS_SCRIPT, re.M).group(1) == re.search(pattern, PLATFORM, re.M).group(1), name


def test_gitleaks_runs_without_any_list_of_exceptions():
    """No configuration, baseline or ignore file is given to gitleaks, and the mark is never ignored wholesale."""
    calls = [line for line in SECRETS_SCRIPT.splitlines() if '"$work/gitleaks"' in line and not line.lstrip().startswith("#")]
    assert len(calls) == 2, calls
    for line in calls:
        for option in ("--config", "-c ", "--baseline-path", "--gitleaks-ignore-path", "-i ", "--ignore-gitleaks-allow",
                       "--enable-rule", "--max-target-megabytes"):
            assert option not in line.split('"$work/gitleaks"', 1)[1], (option, line)
        assert "--redact" in line
    assert "unset GITLEAKS_CONFIG GITLEAKS_CONFIG_TOML" in SECRETS_SCRIPT


def run_blocks():
    """Every `run` block of both workflows, with its place."""
    for (workflow, name), job in ALL_JOBS.items():
        for s in job["steps"]:
            yield (workflow, name, s["name"]), s["run"]


def test_no_job_writes_its_commands_or_its_variables_to_the_log():
    texts = dict(run_blocks())
    texts[SECRETS_NAME] = SECRETS_SCRIPT
    for place, text in texts.items():
        for line in text.splitlines():
            if line.lstrip().startswith("#"):
                continue
            assert not re.search(r"set\s+-\w*x|bash\s+-\w*x|\benv\b\s*$|printenv|set\s+-o\s+xtrace", line), (place, line)
    # the checkout prints the commit, never its message (a message is read by gitleaks, redacted)
    for place, text in texts.items():
        assert "%s" not in text and "log -1" not in text, place


CHECKOUT = "Check out the commit"


def test_every_job_checks_out_the_commit_of_the_event_the_same_way():
    """One checkout, the same in every job: the whole history (gitleaks reads ranges, the guard reads git), the ref of
    the event fetched, then the commit of the event checked out, or the job fails. The token goes in the Authorization
    header through the environment of git only (GIT_CONFIG_VALUE_0): never on a command line, which any process of the
    machine can read, never in the remote address nor on the disk; ~/.gitconfig is not read.
    The checkout goes into a new folder of the job alone (mktemp -d), never a fixed folder that another job of the
    same runner would remove or check out another commit into; the other steps find it through CI_WORK."""
    first = None
    for (workflow, name), job in ALL_JOBS.items():
        checkout = job["steps"][0]
        assert checkout["name"] == CHECKOUT, (workflow, name)
        first = first or checkout
        assert checkout == first, (workflow, name)
    run = first["run"]
    assert first["env"] == {"SERVER_URL": "${{ github.server_url }}",
                            "REPOSITORY": "${{ github.repository }}", "EVENT_REF": "${{ github.ref }}",
                            "EVENT_SHA": "${{ github.sha }}", "GIT_CONFIG_COUNT": "1",
                            "GIT_CONFIG_KEY_0": "http.extraHeader",
                            "GIT_CONFIG_VALUE_0": "Authorization: token ${{ github.token }}",
                            "GIT_HTTP_LOW_SPEED_LIMIT": "1024", "GIT_HTTP_LOW_SPEED_TIME": "60"}
    assert "--depth" not in run and "--single-branch" not in run and "--filter" not in run
    assert run.startswith("export GIT_CONFIG_GLOBAL=/dev/null\n")
    assert "TOKEN" not in run and " -c " not in run and "extraHeader" not in run
    assert 'work="$(mktemp -d "$HOME/ci-job.XXXXXXXX")"\necho "CI_WORK=$work" >> "$GITHUB_ENV"\n' in run
    assert 'checkout="$work/repository"' in run and "rm " not in run and "$HOME/ci/" not in run
    assert 'checkout --quiet --detach "$EVENT_SHA"' in run
    assert "config " not in run and "credential" not in run


CLEANUP = "Remove the folder of the job"


def test_every_job_removes_its_own_folder_whatever_happens():
    for (workflow, name), job in ALL_JOBS.items():
        last = job["steps"][-1]
        assert last == {"name": CLEANUP, "if": "always()", "run": '[ -z "${CI_WORK:-}" ] || rm -rf "$CI_WORK"\n'}, (workflow, name)
        for s in job["steps"][1:-1]:
            assert s["run"].startswith('cd "$CI_WORK/repository"\n'), (workflow, name, s["name"])


def test_the_token_reaches_only_the_steps_that_talk_to_the_forge():
    """The verification step, which runs the tests, never receives the token; it receives its group and tier only."""
    for (workflow, name), job in ALL_JOBS.items():
        for s in job["steps"]:
            env = s.get("env", {})
            if s["name"] == "Verify":
                assert env.keys() == {"PLATFORM_VERIFY_GROUP", "PLATFORM_VERIFY_LEVEL"}, (workflow, name)
                assert s["run"] == 'cd "$CI_WORK/repository"\nscripts/platform/verify_on_platform.sh\n'
            elif "github.token" in json.dumps(env):
                assert s["name"] in (CHECKOUT, "Look for an open pull request of the branch") or s["name"].startswith("Scan "), s["name"]


def test_the_verification_calls_the_platform_script():
    assert VERIFICATIONS
    for job in VERIFICATIONS.values():
        assert [s["name"] for s in job["steps"]] == [CHECKOUT, "Verify", CLEANUP]


SCAN = "Scan the new commits for secrets"


@pytest.mark.parametrize("contexts, expected", [
    (context("push", "refs/heads/feature/x", payload={"before": "1" * 40}),
     {"EVENT_NAME": "push", "EVENT_TAG": "", "EVENT_BRANCH": "feature/x", "EVENT_BASE": "1" * 40}),
    (context("push", "refs/heads/develop", payload={"before": "0" * 40}),
     {"EVENT_NAME": "push", "EVENT_TAG": "", "EVENT_BRANCH": "develop", "EVENT_BASE": "0" * 40}),
    (context("push", "refs/tags/v1.0.0", payload={"before": "0" * 40}),
     {"EVENT_NAME": "push", "EVENT_TAG": "v1.0.0", "EVENT_BRANCH": "", "EVENT_BASE": "0" * 40}),
    # the merge base of the pull request comes first, whatever the payload says of a tip before
    (context("pull_request", "refs/pull/3/head", head_ref="develop",
             payload={"pull_request": {"merge_base": "cd34" * 10}, "before": "1" * 40}),
     {"EVENT_NAME": "pull_request", "EVENT_TAG": "", "EVENT_BRANCH": "develop", "EVENT_BASE": "cd34" * 10}),
    (context("pull_request", "refs/pull/3/head", head_ref="feature/x"),
     {"EVENT_NAME": "pull_request", "EVENT_TAG": "", "EVENT_BRANCH": "feature/x", "EVENT_BASE": ""}),
], ids=["branch push", "develop push", "tag push", "pull request from develop", "pull request without a merge base"])
def test_the_scan_receives_the_event(contexts, expected):
    scan = step(JOBS["secrets"], SCAN)
    got = {name: evaluate(scan["env"][name], contexts) for name in expected}
    assert got == expected
    assert evaluate(scan["env"]["EVENT_SHA"], contexts) == "ab12" * 10
    assert scan["run"] == 'cd "$CI_WORK/repository"\nscripts/ci/leak_scan.sh\n'


def test_the_scheduled_scan_reads_the_remote():
    scan = step(SCHEDULE["jobs"]["secrets"], "Scan the commits that develop and main do not have")
    contexts = context("schedule", "refs/heads/develop")
    assert evaluate(scan["env"]["EVENT_NAME"], contexts) == "schedule"
    assert scan["env"]["EVENT_TAG"] == scan["env"]["EVENT_BRANCH"] == scan["env"]["EVENT_BASE"] == ""
    assert scan["run"] == step(JOBS["secrets"], SCAN)["run"]
    assert {k: v for k, v in scan["env"].items() if k.startswith("GIT_CONFIG")} == {
        k: v for k, v in step(JOBS["secrets"], SCAN)["env"].items() if k.startswith("GIT_CONFIG")} == {
        "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.extraHeader",
        "GIT_CONFIG_VALUE_0": "Authorization: token ${{ github.token }}"}


# --- the secrets job, run ------------------------------------------------------------------------------------------------

def fake_archive(code):
    """An archive shaped like the gitleaks one: a fake gitleaks that records its arguments, reads what it is given, and
    returns `code`."""
    script = ('#!/usr/bin/env bash\necho "$*" >> "$RECEIVED/arguments"\n[ "$1" != stdin ] || cat > /dev/null\n'
              f'exit {code}\n').encode()
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        info = tarfile.TarInfo("gitleaks")
        info.size = len(script)
        info.mode = 0o755
        archive.addfile(info, io.BytesIO(script))
    return buffer.getvalue()


GIT_ENV = {"GIT_AUTHOR_NAME": "test", "GIT_AUTHOR_EMAIL": "test@example.org", "GIT_COMMITTER_NAME": "test",
           "GIT_COMMITTER_EMAIL": "test@example.org"}


def git(repo, *args):
    """git without hooks or signature, in the test repository; returns the output."""
    return subprocess.run(["git", "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", "-c", "core.hooksPath=/dev/null",
                           *args], cwd=repo, check=True, env={**os.environ, **GIT_ENV}, capture_output=True,
                          text=True).stdout.strip()


def new_repo(tmp_path, branches=("develop", "main")):
    """A repository of one commit, and its remote `origin` (a bare repository) that carries `branches` (develop and main
    by default) on this commit. No .gitleaksignore, as in the repository."""
    repo = tmp_path / "repository"
    repo.mkdir()
    (repo / "tracked.txt").write_text("in the commit\n")
    git(repo, "init", "-q")
    commit(repo, "test")
    origin = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", str(origin))
    git(repo, "remote", "add", "origin", str(origin))
    if branches:
        git(repo, "push", "-q", "origin", *(f"HEAD:refs/heads/{name}" for name in branches))
    else:
        # a remote needs a branch: the first push of a repository may carry neither develop nor main
        git(repo, "push", "-q", "origin", "HEAD:refs/heads/feature/first")
    return repo


def commit(repo, message):
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--allow-empty", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def play_secrets(tmp_path, repo=None, archive_bytes=None, good_checksum=True, **event):
    """scripts/ci/leak_scan.sh, run in `repo` as the step runs it, with a fake curl that serves `archive_bytes` (by
    default a fake gitleaks that returns 0) and the event variables given (a push by default). The pinned checksum is
    replaced by the served archive's checksum, or by another."""
    repo = repo or new_repo(tmp_path)
    archive = tmp_path / "archive.tar.gz"
    archive.write_bytes(archive_bytes if archive_bytes is not None else fake_archive(0))
    tools = tmp_path / "tools"
    tools.mkdir(exist_ok=True)
    (tools / "curl").write_text(f'#!/usr/bin/env bash\nwhile [ $# -gt 1 ]; do [ "$1" = -o ] && dest="$2"; shift; done\n'
                                f'echo "$1" > "$RECEIVED/address"; cp {archive} "$dest"\n')
    (tools / "curl").chmod(0o755)
    out = tmp_path / "received"
    out.mkdir(exist_ok=True)
    pinned = hashlib.sha256(archive.read_bytes()).hexdigest() if good_checksum else "0" * 64
    script = tmp_path / "leak_scan.sh"
    text, count = re.subn(r"^GITLEAKS_SHA256=\S+$", f"GITLEAKS_SHA256={pinned}", SECRETS_SCRIPT, flags=re.M)
    assert count == 1
    script.write_text(text)
    event.setdefault("EVENT_NAME", "push")
    event.setdefault("EVENT_SHA", git(repo, "rev-parse", "HEAD"))
    # the temporary folders of the job in the folder of the test: what is left shows (next test)
    temporary = tmp_path / "tmp"
    temporary.mkdir(exist_ok=True)
    run_env = {key: value for key, value in os.environ.items() if not key.startswith(("EVENT_", "GIT_CONFIG"))}
    run_env.update({**event, "PATH": f"{tools}:{os.environ['PATH']}", "RECEIVED": str(out), "TMPDIR": str(temporary)})
    # as the runner does: bash --noprofile --norc -e -o pipefail
    done = subprocess.run(["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", str(script)], cwd=repo, env=run_env,
                          capture_output=True, text=True, timeout=120)
    # the job leaves no temporary folder, passed or failed: otherwise each run leaves its own, and they fill the disk
    assert list(temporary.iterdir()) == [], sorted(x.name for x in temporary.iterdir())
    return done, out


def test_the_secrets_job_downloads_the_pinned_version(tmp_path):
    done, out = play_secrets(tmp_path)
    assert done.returncode == 0, done.stderr
    version = re.search(r"^GITLEAKS_VERSION=(\S+)$", SECRETS_SCRIPT, re.M).group(1)
    assert (out / "address").read_text().strip() == (
        f"https://github.com/gitleaks/gitleaks/releases/download/v{version}/gitleaks_{version}_linux_x64.tar.gz")


def test_a_found_secret_fails_the_job(tmp_path):
    done, _ = play_secrets(tmp_path, archive_bytes=fake_archive(1))
    assert done.returncode == 1


def test_an_archive_with_another_checksum_is_refused(tmp_path):
    done, out = play_secrets(tmp_path, good_checksum=False)
    assert done.returncode != 0
    assert not (out / "arguments").exists()


@pytest.mark.parametrize("event", [{"EVENT_NAME": ""}, {"EVENT_NAME": "workflow_dispatch"}, {"EVENT_SHA": "HEAD"},
                                   {"EVENT_SHA": ""}], ids=["no event", "other event", "symbolic commit", "no commit"])
def test_the_job_refuses_an_event_it_does_not_know(tmp_path, event):
    done, out = play_secrets(tmp_path, **event)
    assert done.returncode == 1 and done.stderr.startswith("secrets: EVENT_"), done.stderr
    assert not (out / "address").exists()


# --- the secrets job reads the commits of the run and the messages -----------------------------------------------------

PRE_PUSH = (ROOT / "scripts" / "hooks" / "pre-push").read_text()
# a token that looks real, drawn at random for each test: it never appears in plain text in the repository
FAKE_KEY = "gh" + "p_" + "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(36))
ZERO = "0" * 40


@pytest.fixture(scope="module")
def real_archive(tmp_path_factory):
    """An archive that carries the real gitleaks of the workstation (a prerequisite of verify.sh), served by the fake
    curl."""
    found = shutil.which("gitleaks")
    assert found, "gitleaks is not found: install it (a prerequisite of scripts/verify.sh)"
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz", compresslevel=1) as archive:
        archive.add(os.path.realpath(found), arcname="gitleaks")
    return buffer.getvalue()


def test_the_secrets_job_uses_the_commands_of_the_pre_push_hook():
    """Reading the tree of the tip alone (a shallow clone, `git archive HEAD`, `gitleaks dir`) would let the commits in
    between pass. The job runs the two commands of the hook, with the same options."""
    assert "git archive" not in SECRETS_SCRIPT and " dir " not in SECRETS_SCRIPT
    log_opts = re.search(r'--log-opts="([^"$]*)\$range"', PRE_PUSH).group(1)
    assert log_opts == "-m --text --no-textconv "
    assert f'git . --log-opts="{log_opts}$range" --no-banner --redact --exit-code 1' in SECRETS_SCRIPT
    for text in ("git log --format=%B $range", "gitleaks stdin --no-banner --redact --exit-code 1"):
        assert text in PRE_PUSH and text in SECRETS_SCRIPT.replace('"$work/gitleaks"', "gitleaks"), text


def leak(repo, name="setting.py"):
    (repo / name).write_text(f'TOKEN = "{FAKE_KEY}"\n')


def assert_refused(done):
    assert done.returncode == 1, done.stdout + done.stderr
    assert "leaks found" in done.stdout + done.stderr
    assert FAKE_KEY not in done.stdout + done.stderr


def test_a_secret_added_then_removed_since_the_previous_push_fails_the_job(tmp_path, real_archive):
    repo = new_repo(tmp_path)
    before = git(repo, "rev-parse", "HEAD")
    leak(repo)
    commit(repo, "with the secret")
    (repo / "setting.py").unlink()
    commit(repo, "secret removed")
    assert_refused(play_secrets(tmp_path, repo, real_archive, EVENT_BRANCH="develop", EVENT_BASE=before)[0])


def test_a_file_marked_export_ignore_fails_the_job(tmp_path, real_archive):
    repo = new_repo(tmp_path)
    before = git(repo, "rev-parse", "HEAD")
    leak(repo)
    (repo / ".gitattributes").write_text("setting.py export-ignore\n")
    commit(repo, "file outside the archive")
    assert_refused(play_secrets(tmp_path, repo, real_archive, EVENT_BRANCH="develop", EVENT_BASE=before)[0])


def test_a_pull_request_from_develop_is_read_from_its_merge_base(tmp_path, real_archive):
    """A pull request from develop into main: from its merge base, the base the workflow passes first."""
    repo = new_repo(tmp_path)
    base = git(repo, "rev-parse", "HEAD")
    leak(repo)
    commit(repo, "with the secret")
    (repo / "setting.py").unlink()
    commit(repo, "secret removed")
    assert_refused(play_secrets(tmp_path, repo, real_archive, EVENT_NAME="pull_request", EVENT_BRANCH="develop",
                                EVENT_BASE=base)[0])


@pytest.mark.parametrize("before", [None, ZERO, "1" * 40], ids=["no base", "new branch", "base missing from the clone"])
def test_without_a_known_base_the_whole_history_is_read(tmp_path, real_archive, before):
    repo = new_repo(tmp_path)
    leak(repo)
    commit(repo, "with the secret")
    (repo / "setting.py").unlink()
    commit(repo, "secret removed")
    event = {"EVENT_BRANCH": "develop"} if before is None else {"EVENT_BRANCH": "develop", "EVENT_BASE": before}
    assert_refused(play_secrets(tmp_path, repo, real_archive, **event)[0])


def test_commits_before_the_base_are_not_read_again(tmp_path, real_archive):
    """On develop, a leak older than the base is not read again at each push: only the new commits are."""
    repo = new_repo(tmp_path)
    leak(repo)
    commit(repo, "old secret")
    (repo / "setting.py").unlink()
    before = commit(repo, "secret removed")
    (repo / "clean.txt").write_text("clean\n")
    commit(repo, "clean")
    done, _ = play_secrets(tmp_path, repo, real_archive, EVENT_BRANCH="develop", EVENT_BASE=before)
    assert done.returncode == 0, done.stdout + done.stderr


def test_a_secret_in_a_commit_message_fails_the_job(tmp_path, real_archive):
    repo = new_repo(tmp_path)
    before = git(repo, "rev-parse", "HEAD")
    (repo / "clean.txt").write_text("clean\n")
    commit(repo, f'setting\n\nTOKEN = "{FAKE_KEY}"')
    assert_refused(play_secrets(tmp_path, repo, real_archive, EVENT_BASE=before)[0])


def test_a_secret_in_a_tag_message_of_the_clone_fails_the_job(tmp_path, real_archive):
    repo = new_repo(tmp_path)
    before = git(repo, "rev-parse", "HEAD")
    (repo / "clean.txt").write_text("clean\n")
    commit(repo, "clean")
    git(repo, "tag", "-a", "v9", "-m", f'version\n\nTOKEN = "{FAKE_KEY}"')
    assert_refused(play_secrets(tmp_path, repo, real_archive, EVENT_BASE=before)[0])


def test_clean_new_commits_pass(tmp_path, real_archive):
    repo = new_repo(tmp_path)
    before = git(repo, "rev-parse", "HEAD")
    (repo / "clean.txt").write_text("clean\n")
    commit(repo, "clean")
    git(repo, "tag", "-a", "v9", "-m", "clean version")
    for event in ({"EVENT_BRANCH": "develop", "EVENT_BASE": before},
                  {"EVENT_BRANCH": "develop", "EVENT_BASE": ZERO},
                  {"EVENT_BRANCH": "feature/x", "EVENT_BASE": before},
                  {"EVENT_NAME": "pull_request", "EVENT_BRANCH": "feature/x", "EVENT_BASE": before}):
        done, _ = play_secrets(tmp_path, repo, real_archive, **event)
        assert done.returncode == 0, done.stdout + done.stderr


# --- pushes without a run, and tags --------------------------------------------------------------------------------------

def push_to_origin(repo, *refspecs):
    git(repo, "push", "-q", "origin", *refspecs)


def test_a_push_without_a_run_is_read_by_the_next_one(tmp_path, real_archive):
    """A "[skip ci]" push starts no run. Started from the tip of the skipped push (the `before` of the next push), the
    next run would not read its commits. It reads everything the branch carries that develop and main do not."""
    repo = new_repo(tmp_path)
    leak(repo)
    commit(repo, "with the secret")
    (repo / "setting.py").unlink()
    skipped = commit(repo, "secret removed [skip ci]")
    (repo / "clean.txt").write_text("clean\n")
    commit(repo, "clean")
    assert_refused(play_secrets(tmp_path, repo, real_archive, EVENT_BRANCH="feature/x", EVENT_BASE=skipped)[0])
    # the pull request of the same branch too, whatever its base
    assert_refused(play_secrets(tmp_path, repo, real_archive, EVENT_NAME="pull_request", EVENT_BRANCH="feature/x",
                                EVENT_BASE=skipped)[0])


def test_commits_that_develop_already_has_are_not_read_again(tmp_path, real_archive):
    """A branch started from develop does not read again what develop already carries (read by its own runs)."""
    repo = new_repo(tmp_path)
    leak(repo)
    commit(repo, "old secret")
    (repo / "setting.py").unlink()
    commit(repo, "secret removed")
    push_to_origin(repo, "HEAD:refs/heads/develop")
    (repo / "clean.txt").write_text("clean\n")
    commit(repo, "clean")
    done, _ = play_secrets(tmp_path, repo, real_archive, EVENT_BRANCH="feature/x")
    assert done.returncode == 0, done.stdout + done.stderr


def test_without_main_on_the_remote_the_commits_that_develop_does_not_have_are_read(tmp_path, real_archive):
    """A new forge may carry develop before main (otherwise: `couldn't find remote ref refs/heads/main`, and the job is
    red for no leak). Without main, the job reads every commit that develop does not have: develop
    is read by its own runs. A stale remote-tracking ref of main left in the clone hides nothing."""
    repo = new_repo(tmp_path, branches=("develop",))
    leak(repo)
    leaked = commit(repo, "with the secret")
    (repo / "setting.py").unlink()
    commit(repo, "secret removed")
    git(repo, "update-ref", "refs/remotes/origin/main", leaked)
    for event in ({"EVENT_BRANCH": "feature/x"}, {"EVENT_NAME": "pull_request", "EVENT_BRANCH": "feature/x"},
                  {"EVENT_NAME": "schedule"}):
        if event.get("EVENT_NAME") == "schedule":
            push_to_origin(repo, "HEAD:refs/heads/feature/x")
        done, _ = play_secrets(tmp_path, repo, real_archive, **event)
        assert_refused(done)
        assert "secrets: origin has no main branch" in done.stderr, done.stderr
    # what develop already carries is not read again
    push_to_origin(repo, "HEAD:refs/heads/develop")
    git(repo, "push", "-q", "origin", ":refs/heads/feature/x")
    (repo / "clean.txt").write_text("clean\n")
    commit(repo, "clean")
    done, _ = play_secrets(tmp_path, repo, real_archive, EVENT_BRANCH="feature/y")
    assert done.returncode == 0, done.stdout + done.stderr


def test_without_develop_nor_main_on_the_remote_the_whole_history_is_read(tmp_path, real_archive):
    """Without any reference branch, nothing tells which commits were already read: the job reads the whole history of
    the tip, commits already on the remote included."""
    repo = new_repo(tmp_path, branches=())
    leak(repo)
    commit(repo, "with the secret")
    (repo / "setting.py").unlink()
    commit(repo, "secret removed")
    push_to_origin(repo, "HEAD:refs/heads/feature/first")
    (repo / "clean.txt").write_text("clean\n")
    commit(repo, "clean")
    for event in ({"EVENT_BRANCH": "feature/first"}, {"EVENT_BRANCH": "develop", "EVENT_BASE": git(repo, "rev-parse", "HEAD~1")},
                  {"EVENT_NAME": "schedule"}):
        done, _ = play_secrets(tmp_path, repo, real_archive, **event)
        if event.get("EVENT_BRANCH") == "develop":
            # on develop itself, the base of the push still bounds the range, as always
            assert done.returncode == 0, done.stdout + done.stderr
            continue
        assert_refused(done)
        assert "secrets: origin has no develop branch" in done.stderr and "origin has no main branch" in done.stderr
    # a clean history passes
    (tmp_path / "clean").mkdir()
    clean = new_repo(tmp_path / "clean", branches=())
    done, _ = play_secrets(tmp_path / "clean", clean, real_archive, EVENT_BRANCH="feature/first")
    assert done.returncode == 0, done.stdout + done.stderr


def test_an_unreadable_remote_fails_the_job(tmp_path):
    """Only a branch the remote does not have is skipped: a remote that cannot be read fails the job."""
    repo = new_repo(tmp_path)
    git(repo, "remote", "set-url", "origin", str(tmp_path / "missing.git"))
    done, _ = play_secrets(tmp_path, repo)
    assert done.returncode == 1 and "secrets: could not read the branch develop of origin" in done.stderr, done.stderr


def tag_run(tmp_path, repo, archive, tag):
    """The run of a tag pushed to the remote: as on the runner, a clone whose tip is the commit it points to."""
    push_to_origin(repo, f"refs/tags/{tag}")
    target = git(repo, "rev-parse", f"refs/tags/{tag}^{{}}")
    return play_secrets(tmp_path, repo, archive, EVENT_TAG=tag, EVENT_SHA=target)[0]


def test_a_commit_carried_by_a_tag_alone_is_read(tmp_path, real_archive):
    """A commit carried by a tag alone, on no branch: no branch run reads it, the tag run does."""
    repo = new_repo(tmp_path)
    git(repo, "checkout", "-q", "--detach")
    leak(repo)
    commit(repo, "with the secret")
    (repo / "setting.py").unlink()
    commit(repo, "secret removed")
    git(repo, "tag", "-a", "v9", "-m", "clean version")
    assert_refused(tag_run(tmp_path, repo, real_archive, "v9"))


def test_the_message_of_an_inner_tag_is_read_by_the_job(tmp_path, real_archive):
    repo = new_repo(tmp_path)
    git(repo, "tag", "-a", "inner", "-m", f'version\n\nTOKEN = "{FAKE_KEY}"')
    git(repo, "tag", "-a", "outer", "inner", "-m", "clean version")
    git(repo, "tag", "-d", "inner")
    assert_refused(tag_run(tmp_path, repo, real_archive, "outer"))


def test_a_tag_that_does_not_end_on_a_commit_fails_the_job(tmp_path, real_archive):
    repo = new_repo(tmp_path)
    git(repo, "tag", "-a", "tree", "-m", "clean version", git(repo, "rev-parse", "HEAD^{tree}"))
    push_to_origin(repo, "refs/tags/tree")
    done, _ = play_secrets(tmp_path, repo, real_archive, EVENT_TAG="tree")
    assert done.returncode == 1 and "tag tree does not point to a commit" in done.stderr, done.stdout + done.stderr


def test_a_clean_tag_passes(tmp_path, real_archive):
    repo = new_repo(tmp_path)
    (repo / "clean.txt").write_text("clean\n")
    commit(repo, "clean")
    git(repo, "tag", "-a", "v9", "-m", "clean version")
    done = tag_run(tmp_path, repo, real_archive, "v9")
    assert done.returncode == 0, done.stdout + done.stderr


# --- ambiguous names, masks of gitleaks, scheduled run -------------------------------------------------------------------

def test_a_tag_named_origin_develop_does_not_empty_the_range(tmp_path, real_archive):
    """git reads `refs/tags/origin/develop` before `refs/remotes/origin/develop`: with short names, a tag of that name
    on the pushed commit would empty the range, 0 commits read, job green. develop and main are named in full."""
    repo = new_repo(tmp_path)
    git(repo, "checkout", "-q", "-b", "f2")
    leak(repo)
    commit(repo, "with the secret")
    for name in ("origin/develop", "origin/main"):
        git(repo, "tag", "-f", name)
    # the run of the branch, in a clone that carries the tags
    assert_refused(play_secrets(tmp_path, repo, real_archive, EVENT_BRANCH="f2")[0])
    # the pull request of the branch
    assert_refused(play_secrets(tmp_path, repo, real_archive, EVENT_NAME="pull_request", EVENT_BRANCH="f2")[0])
    # the run of the tag itself, on a commit that no branch of the remote carries
    assert_refused(tag_run(tmp_path, repo, real_archive, "origin/develop"))
    code = "\n".join(line for line in SECRETS_SCRIPT.splitlines() if not line.lstrip().startswith("#"))
    assert not re.search(r"(?<![/\w])origin/(?:develop|main)\b", code.replace("refs/remotes/origin/", "")), code


# A configuration that keeps the default rules and allows every path: read by gitleaks, it would hide everything.
PERMISSIVE = "[extend]\nuseDefault = true\n\n[allowlist]\npaths = ['''.*''']\n"


def test_a_gitleaks_toml_fails_the_job(tmp_path, real_archive):
    """gitleaks reads `.gitleaks.toml` in the folder it scans: a configuration that allows every path would make the job
    green, on a branch as on a tag. It is refused before gitleaks, and so are the variables that give one."""
    repo = new_repo(tmp_path)
    leak(repo)
    (repo / ".gitleaks.toml").write_text(PERMISSIVE)
    commit(repo, "with the secret and its configuration")
    done, out = play_secrets(tmp_path, repo, real_archive, EVENT_BRANCH="f3")
    assert done.returncode == 1 and ".gitleaks.toml is refused" in done.stderr, done.stdout + done.stderr
    (repo / ".gitleaks.toml").unlink()
    commit(repo, "configuration removed")
    config = tmp_path / "permissive.toml"
    config.write_text(PERMISSIVE)
    for setting in ({"GITLEAKS_CONFIG": str(config)}, {"GITLEAKS_CONFIG_TOML": PERMISSIVE}):
        assert_refused(play_secrets(tmp_path, repo, real_archive, EVENT_BRANCH="f3", **setting)[0])


def ignored_print(repo, name="tests/setting_test.py"):
    """The commit of a token in `name`, and the fingerprint gitleaks gives it (commit:file:rule:line)."""
    (repo / name).parent.mkdir(parents=True, exist_ok=True)
    (repo / name).write_text(f'TOKEN = "{FAKE_KEY}"\n')
    sha = commit(repo, "with the secret")
    report = repo.parent / "report.json"
    subprocess.run(["gitleaks", "git", ".", "--log-opts", f"-1 {sha}", "--no-banner", "--redact", "--report-format",
                    "json", "--report-path", str(report), "--exit-code", "0"], cwd=repo, check=True, capture_output=True)
    found = json.loads(report.read_text())
    assert len(found) == 1, found
    return sha, found[0]["Fingerprint"]


# --- gitleaks without an allowlist ------------------------------------------------------------------------------------

def test_the_repository_has_no_gitleaksignore():
    """The job refuses a .gitleaksignore: the repository has none, or its own run would be red."""
    assert not (ROOT / ".gitleaksignore").exists() and not (ROOT / ".gitleaksignore").is_symlink()


def test_no_option_of_gitleaks_gives_an_allowlist():
    """gitleaks takes an allowlist by option (path of a .gitleaksignore, baseline report) or a configuration: none is
    given, neither by the job nor by the hooks."""
    pre_commit = (ROOT / "scripts" / "hooks" / "pre-commit").read_text()
    calls = [line for text in (SECRETS_SCRIPT, PRE_PUSH, pre_commit) for line in text.splitlines()
             if re.search(r"gitleaks\"? (?:git|stdin)\b", line)]
    assert len(calls) >= 5, calls
    for line in calls:
        assert not re.search(r"--gitleaks-ignore-path|\s-i\b|--baseline-path|\s-b\b|--config\b|\s-c\b", line), line


def allowlist_refused(done):
    assert done.returncode == 1 and "secrets: .gitleaksignore is refused" in done.stderr, done.stdout + done.stderr


def test_the_fingerprint_of_a_commit_pushed_to_develop_does_not_hide_it(tmp_path, real_archive):
    """A token in a test file, then the fingerprint gitleaks gives it, written in a .gitleaksignore, pushed to develop:
    the allowlist would hide the token in every run. It is refused before gitleaks, on develop, main, a branch, the
    scheduled run and a tag."""
    repo = new_repo(tmp_path)
    before = git(repo, "rev-parse", "HEAD")
    _, fingerprint = ignored_print(repo)
    (repo / ".gitleaksignore").write_text(f"{fingerprint}\n")
    commit(repo, "false positive")
    push_to_origin(repo, "HEAD:refs/heads/develop", "HEAD:refs/heads/main")
    git(repo, "fetch", "-q", "origin")
    git(repo, "tag", "-a", "v-f5", "-m", "version")
    for done in (play_secrets(tmp_path, repo, real_archive, EVENT_BRANCH="develop", EVENT_BASE=before)[0],
                 play_secrets(tmp_path, repo, real_archive, EVENT_BRANCH="main", EVENT_BASE=before)[0],
                 play_secrets(tmp_path, repo, real_archive, EVENT_BRANCH="f5")[0],
                 play_secrets(tmp_path, repo, real_archive, EVENT_NAME="schedule")[0],
                 tag_run(tmp_path, repo, real_archive, "v-f5")):
        allowlist_refused(done)
    # without the allowlist, the same token fails gitleaks
    (repo / ".gitleaksignore").unlink()
    commit(repo, "allowlist removed")
    assert_refused(play_secrets(tmp_path, repo, real_archive, EVENT_BRANCH="develop", EVENT_BASE=before)[0])


@pytest.mark.parametrize("kind", ["empty", "comment", "link", "broken link"])
def test_any_gitleaksignore_is_refused_before_gitleaks(tmp_path, kind):
    """Even empty, or a link (broken included): refused, and gitleaks is not run."""
    repo = new_repo(tmp_path)
    path = repo / ".gitleaksignore"
    if kind == "empty":
        path.write_text("")
    elif kind == "comment":
        path.write_text("# no fingerprint\n")
    elif kind == "link":
        path.symlink_to(repo / "tracked.txt")
    else:
        path.symlink_to(tmp_path / "missing")
    commit(repo, kind)
    done, out = play_secrets(tmp_path, repo, EVENT_BRANCH="develop")
    allowlist_refused(done)
    assert not (out / "arguments").exists()


@pytest.mark.parametrize("kind", ["empty", "link", "broken link"])
def test_any_gitleaks_toml_is_refused_before_gitleaks(tmp_path, kind):
    """A .gitleaks.toml, even empty, or a link (broken included): refused, and gitleaks is not run."""
    repo = new_repo(tmp_path)
    path = repo / ".gitleaks.toml"
    if kind == "empty":
        path.write_text("")
    elif kind == "link":
        path.symlink_to(repo / "tracked.txt")
    else:
        path.symlink_to(tmp_path / "missing")
    commit(repo, kind)
    done, out = play_secrets(tmp_path, repo, EVENT_BRANCH="develop")
    assert done.returncode == 1 and ".gitleaks.toml is refused" in done.stderr, done.stdout + done.stderr
    assert not (out / "arguments").exists()


def test_the_scheduled_run_reads_a_skipped_push_that_nothing_followed(tmp_path, real_archive):
    """A "[skip ci]" push to a branch, or a tag pushed without a run, then left alone: no run read them. The scheduled
    run reads every commit of the branches and tags of the remote that develop and main do not have."""
    repo = new_repo(tmp_path)
    develop = git(repo, "rev-parse", "HEAD")
    for ref in ("refs/heads/f1", "refs/tags/v-alone"):
        git(repo, "checkout", "-q", "--detach", develop)
        leak(repo)
        commit(repo, "with the secret [skip ci]")
        (repo / "setting.py").unlink()
        commit(repo, "secret removed [skip ci]")
        push_to_origin(repo, f"HEAD:{ref}")
        # the clone of the run has neither the branch nor the tag: the job fetches them
        git(repo, "checkout", "-q", "--detach", develop)
        assert_refused(play_secrets(tmp_path, repo, real_archive, EVENT_NAME="schedule", EVENT_SHA=develop)[0])
        # removed from the remote and from the clone before the next case
        git(tmp_path / "remote.git", "update-ref", "-d", ref)
        git(repo, "update-ref", "-d", "refs/remotes/origin/f1" if ref.startswith("refs/heads/") else ref)
    # nothing outside develop and main: the job passes
    done, _ = play_secrets(tmp_path, repo, real_archive, EVENT_NAME="schedule", EVENT_SHA=develop)
    assert done.returncode == 0, done.stdout + done.stderr


def test_the_scheduled_run_follows_each_chain_of_tags(tmp_path, real_archive):
    """A tag on a blob or a tree, or the message of an inner tag of a chain, pushed without a run: reading only the
    commits and the message of the outer tag would let them pass. The scheduled run follows each chain like a tag
    run."""
    repo = new_repo(tmp_path)
    develop = git(repo, "rev-parse", "HEAD")
    blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=repo, input=f'TOKEN = "{FAKE_KEY}"\n',
                          capture_output=True, text=True, check=True).stdout.strip()
    for tag, target in (("blob", blob), ("tree", git(repo, "rev-parse", "HEAD^{tree}"))):
        git(repo, "tag", "-a", tag, "-m", "clean version", target)
        push_to_origin(repo, f"refs/tags/{tag}")
        git(repo, "tag", "-d", tag)
        done, _ = play_secrets(tmp_path, repo, real_archive, EVENT_NAME="schedule", EVENT_SHA=develop)
        assert done.returncode == 1 and f"tag {tag} does not point to a commit" in done.stderr, done.stdout + done.stderr
        git(tmp_path / "remote.git", "update-ref", "-d", f"refs/tags/{tag}")
        git(repo, "update-ref", "-d", f"refs/tags/{tag}")
    git(repo, "tag", "-a", "inner", "-m", f'version\n\nTOKEN = "{FAKE_KEY}"')
    git(repo, "tag", "-a", "outer", "inner", "-m", "clean version")
    git(repo, "tag", "-d", "inner")
    push_to_origin(repo, "refs/tags/outer")
    git(repo, "tag", "-d", "outer")
    assert_refused(play_secrets(tmp_path, repo, real_archive, EVENT_NAME="schedule", EVENT_SHA=develop)[0])


# --- the end-of-line mark of gitleaks, on every added line ---------------------------------------------------------------

MARK = "gitleaks" + ":allow"
PHRASE = f"fake local test value ({MARK})"


def marked(repo, name, comment):
    (repo / name).parent.mkdir(parents=True, exist_ok=True)
    (repo / name).write_text(f'TOKEN = "{FAKE_KEY}"  # {comment}\n')


def assert_mark_refused(done, name):
    assert done.returncode == 1 and f"secrets: {name}: an added line carries the gitleaks mark" in done.stderr, (
        done.stdout + done.stderr)
    assert FAKE_KEY not in done.stdout + done.stderr


@pytest.mark.parametrize("name", ["setting.py", "tests/setting_test.py"])
def test_a_bare_mark_is_refused_on_a_tag_alone(tmp_path, real_archive, name):
    """The mark at the end of a real token, on a commit that a tag alone carries: gitleaks skips the line, and no guard
    runs on a tag. The job refuses the bare mark, in a test file too."""
    repo = new_repo(tmp_path)
    git(repo, "checkout", "-q", "--detach")
    marked(repo, name, MARK)
    commit(repo, "bare mark")
    git(repo, "tag", "-a", "v-mark", "-m", "version")
    assert_mark_refused(tag_run(tmp_path, repo, real_archive, "v-mark"), name)


def test_a_bare_mark_is_refused_by_the_scheduled_run_even_removed(tmp_path, real_archive):
    """A "[skip ci]" push that nothing followed, whose mark is added then removed: the scheduled run reads it, and
    refuses the added line."""
    repo = new_repo(tmp_path)
    develop = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "--detach")
    marked(repo, "setting.py", MARK)
    commit(repo, "bare mark [skip ci]")
    (repo / "setting.py").unlink()
    commit(repo, "removed [skip ci]")
    push_to_origin(repo, "HEAD:refs/heads/f6")
    git(repo, "checkout", "-q", "--detach", develop)
    assert_mark_refused(play_secrets(tmp_path, repo, real_archive, EVENT_NAME="schedule", EVENT_SHA=develop)[0],
                        "setting.py")


def test_the_whole_phrase_passes(tmp_path, real_archive):
    """The whole phrase passes, in a test file and in the documentation that gives it."""
    repo = new_repo(tmp_path)
    git(repo, "checkout", "-q", "-b", "f7")
    marked(repo, "tests/setting_test.py", PHRASE)
    (repo / "docs").mkdir()
    (repo / "docs" / "verification.md").write_text(f"A test value is marked with `{PHRASE}` at the end of its line.\n")
    commit(repo, "fake test value")
    done, _ = play_secrets(tmp_path, repo, real_archive, EVENT_BRANCH="f7")
    assert done.returncode == 0, done.stdout + done.stderr


# --- the file of a marked line, and the allowed places -------------------------------------------------------------------

def test_a_marked_line_that_starts_with_two_plus_signs_is_read(tmp_path):
    """An added line that starts with "++" is written "+++ …" in git log -p: taken for the header of a file, neither it
    nor the next lines would be checked. The header is read only right after its "diff --git" line."""
    repo = new_repo(tmp_path)
    git(repo, "checkout", "-q", "--detach")
    (repo / "setting.py").write_text(f"++ TOKEN = value  # {MARK}\n")
    commit(repo, "line in ++")
    git(repo, "tag", "-a", "v-pp", "-m", "version")
    assert_mark_refused(tag_run(tmp_path, repo, fake_archive(0), "v-pp"), "setting.py")


def test_an_imitated_header_does_not_change_the_file(tmp_path):
    """An imitated header ("++ b/docs/verification.md") never makes the next marked line read as a line of that file:
    the line keeps its own file, and is refused."""
    repo = new_repo(tmp_path)
    git(repo, "checkout", "-q", "-b", "f9")
    (repo / "tests").mkdir()
    (repo / "tests" / "setting_test.py").write_text(f"++ b/docs/verification.md\nTOKEN = value  # {MARK}\n")
    commit(repo, "imitated header")
    assert_mark_refused(play_secrets(tmp_path, repo, EVENT_BRANCH="f9")[0], "tests/setting_test.py")


def test_a_mark_without_the_phrase_is_refused_in_a_gitleaksignore_too(tmp_path):
    """No line is exempt from the phrase, not even a comment of a .gitleaksignore that names the mark. Added then
    removed, the file missing at the tip, the added line is refused."""
    repo = new_repo(tmp_path)
    git(repo, "checkout", "-q", "-b", "f11")
    path = repo / ".gitleaksignore"
    path.write_text(f"# Fake test values, before their mark \"{MARK}\". TOKEN = value\n")
    commit(repo, "allowlist added")
    path.unlink()
    commit(repo, "allowlist removed")
    assert_mark_refused(play_secrets(tmp_path, repo, EVENT_BRANCH="f11")[0], ".gitleaksignore")


@pytest.mark.parametrize("name", ["extensions/sparql/bridge/src/federation.rs", "docs/verification.md",
                                  "scripts/hooks/pre-commit"])
def test_a_bare_mark_is_refused_in_the_allowed_places(tmp_path, name):
    """The allowed places of the guard are not exempt from the phrase: a mark without it, at the end of a real token, is
    refused there too, on a tag alone included."""
    repo = new_repo(tmp_path)
    git(repo, "checkout", "-q", "--detach")
    marked(repo, name, MARK)
    commit(repo, "bare mark in an allowed place")
    git(repo, "tag", "-a", "v-perm", "-m", "version")
    assert_mark_refused(tag_run(tmp_path, repo, fake_archive(0), "v-perm"), name)


# --- no setting of the user of the machine -------------------------------------------------------------------------------

def test_the_job_does_not_read_the_git_settings_of_the_machine(tmp_path, real_archive):
    """A ~/.gitconfig left on the machine (url.*.insteadOf) would make `git fetch` read another develop, one that
    already carries the token: the range would be empty, and the job green. The job reads no git setting of the
    machine."""
    repo = new_repo(tmp_path)
    origin = tmp_path / "remote.git"
    git(repo, "checkout", "-q", "-b", "f8")
    leak(repo)
    commit(repo, "with the secret")
    other = tmp_path / "other.git"
    git(tmp_path, "init", "-q", "--bare", str(other))
    git(repo, "push", "-q", str(other), "HEAD:refs/heads/develop", "HEAD:refs/heads/main")
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text(f'[url "{other}"]\n\tinsteadOf = {origin}\n')
    assert_refused(play_secrets(tmp_path, repo, real_archive, EVENT_BRANCH="f8", HOME=str(home))[0])


def test_every_curl_of_the_ci_and_the_platform_skips_curlrc():
    """curl reads ~/.curlrc without -q as its first argument: a proxy or options left by an earlier job."""
    texts = {SECRETS_NAME: SECRETS_SCRIPT, PLATFORM_NAME: PLATFORM}
    name = "deploy/launcher/install_greycat.sh"
    texts[name] = (ROOT / name).read_text()
    for name, text in texts.items():
        calls = [line for line in text.splitlines() if re.search(r"(?<![\w./-])curl\s+-", line) and not line.lstrip().startswith("#")]
        assert calls, name
        for line in calls:
            assert re.search(r"(?<![\w./-])curl -q ", line), (name, line)
            # a stalled download fails at once, instead of holding the job to its timeout
            assert "--max-time " in line and "--connect-timeout " in line, (name, line)
    for place, text in run_blocks():
        assert "curl" not in text, place


# --- the lookup of an open pull request, against a fake forge -------------------------------------------------------------

def pull(number, head, base="develop", head_repo=7, base_repo=7):
    return {"number": number, "head": {"ref": head, "repo_id": head_repo}, "base": {"ref": base, "repo_id": base_repo}}


@pytest.fixture
def forge():
    """A fake forge on the loopback address. `pages` maps a page number to its answer (a list, or an HTTP status); the
    requests are recorded with their Authorization header."""
    state = {"pages": {}, "requests": []}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            state["requests"].append((self.path, self.headers.get("Authorization")))
            page = int(re.search(r"[?&]page=(\d+)", self.path).group(1))
            answer = state["pages"].get(page, [])
            body = json.dumps(answer).encode() if not isinstance(answer, int) else b"{}"
            self.send_response(answer if isinstance(answer, int) else 200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    state["url"] = f"http://127.0.0.1:{server.server_address[1]}"
    yield state
    server.shutdown()
    thread.join(timeout=10)
    server.server_close()


FORGE_TOKEN = "".join(secrets.choice(string.ascii_lowercase + string.digits) for _ in range(40))


def lookup_pull_request(forge, branch="feature/x", **overrides):
    env = {"PATH": os.environ["PATH"], "SERVER_URL": forge["url"], "REPOSITORY": "owner/repository", "BRANCH": branch,
           "TOKEN": FORGE_TOKEN, **overrides}
    env = {name: value for name, value in env.items() if value is not None}
    return subprocess.run([sys.executable, "-I", str(PULL_REQUEST_SCRIPT)], env=env, capture_output=True, text=True,
                          timeout=60)


@pytest.mark.parametrize("pages, expected", [
    ({}, "false"),
    ({1: [pull(1, "feature/x")]}, "true"),
    ({1: [pull(1, "feature/x", base="main")]}, "true"),
    ({1: [pull(1, "feature/x", base="release")]}, "false"),
    ({1: [pull(1, "feature/x", head_repo=8)]}, "false"),
    ({1: [pull(1, "feature/xy"), pull(2, "other")]}, "false"),
    ({1: [pull(n, f"other-{n}") for n in range(50)], 2: [pull(51, "feature/x")]}, "true"),
], ids=["none", "into develop", "into main", "into another base", "from a fork", "other branches", "on page 2"])
def test_the_lookup_finds_an_open_pull_request_into_develop_or_main(forge, pages, expected):
    forge["pages"] = pages
    done = lookup_pull_request(forge)
    assert done.returncode == 0, done.stderr
    assert done.stdout == f"{expected}\n"
    path, authorization = forge["requests"][0]
    assert path == "/api/v1/repos/owner/repository/pulls?state=open&limit=50&page=1"
    assert authorization == f"token {FORGE_TOKEN}"


def test_a_failed_lookup_fails_the_job_without_the_token(forge):
    """An error of the forge is never taken as "no pull request": the step fails, and says why without the token."""
    forge["pages"] = {1: 500}
    done = lookup_pull_request(forge)
    assert done.returncode == 1 and done.stdout == ""
    assert "open_pull_request: the open pull requests could not be read (page 1)" in done.stderr
    assert FORGE_TOKEN not in done.stdout + done.stderr
    forge["pages"] = {1: {"message": "not a list"}}
    done = lookup_pull_request(forge)
    assert done.returncode == 1 and "did not answer a list" in done.stderr


def test_too_many_open_pull_requests_fail_the_lookup(forge):
    forge["pages"] = {page: [pull(page * 100 + n, "other") for n in range(50)] for page in range(1, 21)}
    done = lookup_pull_request(forge)
    assert done.returncode == 1 and "more than 1000 open pull requests" in done.stderr
    assert len(forge["requests"]) == 20


@pytest.mark.parametrize("missing", ["SERVER_URL", "REPOSITORY", "BRANCH", "TOKEN"])
def test_the_lookup_refuses_a_missing_setting(forge, missing):
    done = lookup_pull_request(forge, **{missing: None})
    assert done.returncode == 1 and f"open_pull_request: {missing} missing" in done.stderr
    assert forge["requests"] == []
