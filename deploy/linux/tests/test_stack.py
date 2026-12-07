"""Tests of scripts/stack.py: the single-instance call against a fake curl, the source commit and the signed tag check
against local git repositories, with tags signed by throwaway SSH keys made for each test.

Every token and key here is a fake test value, not a secret.
"""

import importlib.util
import json
import os
import stat
import subprocess
import sys
import urllib.parse
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "stack.py"
spec = importlib.util.spec_from_file_location("stack", SCRIPT)
stack = importlib.util.module_from_spec(spec)
spec.loader.exec_module(stack)

OAUTH_TOKEN = "test-oauth-token"  # fake test value
OAUTH_SECRET = "test-oauth-secret"  # fake test value

FAKE_CURL = r'''#!/usr/bin/env python3
import json, os, sys
log = os.environ["FAKE_CURL_LOG"]
answer = json.load(open(os.environ["FAKE_CURL_ANSWER"]))
args = sys.argv[1:]
data = None
if "--data-binary" in args:
    data = open(args[args.index("--data-binary") + 1][1:]).read()
with open(log, "a") as f:
    f.write(json.dumps({"argv": args, "stdin": sys.stdin.read(), "data": data}) + "\n")
sys.stdout.write(answer["body"] + "\n" + str(answer["status"]))
'''


@pytest.fixture
def curl(tmp_path, monkeypatch):
    """Puts a fake curl first in PATH. answer(status, body) sets its answer; calls() reads its calls."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "curl"
    fake.write_text(FAKE_CURL)
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_CURL_LOG", str(tmp_path / "calls.jsonl"))
    monkeypatch.setenv("FAKE_CURL_ANSWER", str(tmp_path / "answer.json"))

    class Curl:
        def answer(self, status, body="{}"):
            (tmp_path / "answer.json").write_text(json.dumps({"status": status, "body": body}))

        def calls(self):
            path = tmp_path / "calls.jsonl"
            return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    return Curl()


def api_env(**changes):
    base = {"CLEVER_TOKEN": OAUTH_TOKEN, "CLEVER_SECRET": OAUTH_SECRET,
            "ORGANISATION": "orga_00000000-0000-0000-0000-000000000001",
            "APP_ID": "app_00000000-0000-0000-0000-000000000005", "CLEVER_API": "https://api.example.test"}
    return {**base, **changes}


GIT_ENV = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}


def git(*args, cwd, signing_key=None):
    sign = ["-c", "gpg.format=ssh", "-c", f"user.signingkey={signing_key}"] if signing_key else []
    return subprocess.run(["git", "-c", "user.name=test", "-c", "user.email=test@example.test",
                           "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", *sign, *args],
                          cwd=cwd, check=True, capture_output=True, text=True, env=GIT_ENV, timeout=20).stdout.strip()


def key(tmp_path, name):
    """A throwaway ed25519 key: (private key file, allowed signers line)."""
    path = tmp_path / f"{name}.key"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", name, "-f", str(path)], check=True,
                   timeout=20)
    public = Path(f"{path}.pub").read_text().split()
    return path, f'{name}@example.test namespaces="git" {public[0]} {public[1]}'


@pytest.fixture
def code(tmp_path):
    """A repository with two commits, a tag signed by a trusted key on the first one, and the query that
    checks it."""
    repo = tmp_path / "code"
    repo.mkdir()
    git("init", "-q", "-b", "main", cwd=repo)
    (repo / "file").write_text("one")
    git("add", "file", cwd=repo)
    git("commit", "-q", "-m", "one", cwd=repo)
    first = git("rev-parse", "HEAD", cwd=repo)
    (repo / "file").write_text("two")
    git("commit", "-q", "-am", "two", cwd=repo)
    trusted, allowed = key(tmp_path, "maintainer")
    git("tag", "-s", "-m", "release", "v1.0.0", first, cwd=repo, signing_key=trusted)

    class Code:
        path = repo
        commit = first
        signing_key = trusted

        def query(self, **changes):
            return {"repository": f"file://{repo}", "version": "v1.0.0", "commit": first,
                    "signers": allowed + "\n", **changes}

    return Code()


# --- single-instance --------------------------------------------------------------------------------------------------

def test_single_instance_turns_zero_downtime_off(curl):
    curl.answer(200)
    stack.single_instance(api_env())
    (call,) = curl.calls()
    assert call["argv"][call["argv"].index("-X") + 1] == "PUT"
    assert call["argv"][-1] == ("https://api.example.test/v2/organisations/orga_00000000-0000-0000-0000-000000000001"
                                "/applications/app_00000000-0000-0000-0000-000000000005")
    assert json.loads(call["data"]) == {"homogeneous": True}


def test_token_goes_through_stdin_never_the_command_line(curl):
    curl.answer(200)
    stack.single_instance(api_env())
    (call,) = curl.calls()
    assert call["stdin"].startswith('header = "Authorization: OAuth ')
    for secret in (OAUTH_TOKEN, OAUTH_SECRET):
        assert secret in call["stdin"] and not any(secret in arg for arg in call["argv"])
    assert call["argv"][0] == "-q"


def test_default_api_is_the_clever_cloud_api(curl):
    curl.answer(200)
    stack.single_instance(api_env(CLEVER_API=""))
    assert curl.calls()[0]["argv"][-1].startswith("https://api.clever-cloud.com/v2/organisations/")


@pytest.mark.parametrize("address", [
    "http://api.example.test", "http://api.clever-cloud.com", "ftp://api.example.test", "https://api.example.test/v2",
    "https://user:pass@api.example.test", "http://127.0.0.1.example.test", "http://localhost.example.test:80",
    "api.example.test", "https://api.example.test ",
])
def test_an_api_address_that_could_send_the_signature_elsewhere_or_in_clear_is_refused(curl, address):
    # The OAuth header carries the token and the secret of the account: never over plain HTTP to another machine.
    with pytest.raises(stack.StackError, match="CLEVER_API"):
        stack.single_instance(api_env(CLEVER_API=address))
    assert curl.calls() == []


@pytest.mark.parametrize("address", ["http://127.0.0.1:8080", "http://localhost:9", "http://127.0.0.1",
                                     "https://api.example.test:8443"])
def test_the_local_machine_over_http_and_any_https_host_are_accepted(curl, address):
    curl.answer(200)
    stack.single_instance(api_env(CLEVER_API=address))
    assert curl.calls()[0]["argv"][-1].startswith(f"{address}/v2/organisations/")


def test_curl_follows_no_redirect(curl):
    # A redirect would send the signed request, or the Cellar keys, to an address the checks never saw.
    curl.answer(200)
    stack.single_instance(api_env())
    argv = curl.calls()[0]["argv"]
    assert not {"-L", "--location", "--location-trusted"} & set(argv)
    source = SCRIPT.read_text()
    assert '"-L"' not in source and "--location" not in source


def test_api_refusal_reported_without_the_token(curl):
    curl.answer(401, "unauthorized")
    with pytest.raises(stack.StackError) as error:
        stack.single_instance(api_env())
    assert "HTTP 401" in str(error.value)
    assert OAUTH_TOKEN not in str(error.value) and OAUTH_SECRET not in str(error.value)


@pytest.mark.parametrize("name", ["CLEVER_TOKEN", "CLEVER_SECRET", "ORGANISATION", "APP_ID"])
def test_missing_api_setting_refused(curl, name):
    with pytest.raises(stack.StackError, match=name):
        stack.single_instance(api_env(**{name: ""}))
    assert curl.calls() == []


def oauth_fields(header):
    """The decoded fields of an OAuth Authorization value."""
    assert header.startswith("OAuth ")
    fields = dict(field.split("=", 1) for field in header[len("OAuth "):].split(", "))
    assert all(value.startswith('"') and value.endswith('"') for value in fields.values())
    return {name: urllib.parse.unquote(value[1:-1]) for name, value in fields.items()}


def test_oauth_header_signs_with_plaintext_and_encodes_every_value():
    token, secret = "tok en/+&=", 'sec"ret&/ +'  # fake test value
    header = stack.oauth_header(token, secret, now=lambda: 1700000000.9)
    fields = oauth_fields(header)
    consumer, consumer_secret = stack.CLEVER_TOOLS_CONSUMER
    assert fields["oauth_signature"] == f"{consumer_secret}&{secret}"
    assert fields["oauth_token"] == token and fields["oauth_consumer_key"] == consumer
    assert fields["oauth_signature_method"] == "PLAINTEXT" and fields["oauth_version"] == "1.0"
    assert fields["oauth_timestamp"] == "1700000000" and len(fields["oauth_nonce"]) == 32
    assert secret not in header and token not in header  # each value is percent-encoded, quotes and & included


def test_oauth_nonce_changes_from_one_request_to_the_next():
    first, second = (oauth_fields(stack.oauth_header("t", "s"))["oauth_nonce"] for _ in range(2))
    assert first != second


def test_app_id_with_a_path_refused(curl):
    with pytest.raises(stack.StackError, match="unexpected characters"):
        stack.single_instance(api_env(APP_ID="app_x/../../other"))
    assert curl.calls() == []


# --- source-commit ----------------------------------------------------------------------------------------------------

def module_clone(source, tmp_path, at=None):
    """A clone of the source repository, as OpenTofu fetches a git:: module source, checked out at a commit."""
    module = tmp_path / "module"
    git("clone", "-q", f"file://{source}", str(module), cwd=tmp_path)
    if at:
        git("checkout", "-q", "--detach", at, cwd=module)
    return module


def test_source_commit_is_the_commit_of_the_module_at_a_tag(code, tmp_path):
    module = module_clone(code.path, tmp_path, at="v1.0.0")
    run = subprocess.run([sys.executable, str(SCRIPT), "source-commit"], capture_output=True, text=True, timeout=30,
                         input=json.dumps({"module": str(module), "repository": f"file://{code.path}"}))
    assert run.returncode == 0 and json.loads(run.stdout) == {"commit": code.commit}


def test_source_commit_is_the_commit_of_the_module_at_a_branch(code, tmp_path):
    module = module_clone(code.path, tmp_path)
    head = git("rev-parse", "HEAD", cwd=code.path)
    assert stack.source_commit({"module": str(module), "repository": f"file://{code.path}"}) == {"commit": head}


def test_module_commit_missing_from_the_source_refused(code, tmp_path):
    module = module_clone(code.path, tmp_path)
    git("commit", "-q", "--allow-empty", "-m", "local only", cwd=module)
    with pytest.raises(stack.StackError, match="no branch or tag of code.repository points to"):
        stack.source_commit({"module": str(module), "repository": f"file://{code.path}"})


@pytest.mark.parametrize("change", ["modified", "staged", "untracked"])
def test_module_folder_with_changes_that_are_not_committed_refused(code, tmp_path, change):
    # OpenTofu would run the files on disk while the applications deploy the commit, which a branch points to.
    module = module_clone(code.path, tmp_path)
    if change == "untracked":
        (module / "extra.tf").write_text("# not committed\n")
    else:
        (module / "file").write_text("changed in place")
        if change == "staged":
            git("add", "file", cwd=module)
    with pytest.raises(stack.StackError, match="changes that are not committed"):
        stack.source_commit({"module": str(module), "repository": f"file://{code.path}"})


def test_ignored_files_of_the_module_folder_accepted(code, tmp_path):
    # The state, the provider cache and terraform.tfvars are ignored by .gitignore: they are not module code.
    module = module_clone(code.path, tmp_path)
    (module / ".git" / "info" / "exclude").write_text("terraform.tfvars\n")
    (module / "terraform.tfvars").write_text("name = \"test\"\n")
    head = git("rev-parse", "HEAD", cwd=code.path)
    assert stack.source_commit({"module": str(module), "repository": f"file://{code.path}"}) == {"commit": head}


def test_module_from_another_repository_refused(code, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    git("init", "-q", "-b", "main", cwd=other)
    git("commit", "-q", "--allow-empty", "-m", "other", cwd=other)
    with pytest.raises(stack.StackError, match="no branch or tag of code.repository points to"):
        stack.source_commit({"module": str(other), "repository": f"file://{code.path}"})


def test_module_folder_below_the_top_of_the_checkout_gives_the_commit_of_the_checkout(code, tmp_path):
    # deploy/linux of a clone of this repository: the commit of the clone.
    module = module_clone(code.path, tmp_path)
    (module / "deploy" / "linux").mkdir(parents=True)
    (module / "deploy" / "linux" / "main.tf").write_text("# module\n")
    git("add", ".", cwd=module)
    git("commit", "-q", "-m", "module", cwd=module)
    git("push", "-q", f"file://{code.path}", "HEAD:refs/heads/module", cwd=module)
    head = git("rev-parse", "HEAD", cwd=module)
    assert stack.source_commit({"module": str(module / "deploy" / "linux"), "repository": f"file://{code.path}"}) == {"commit": head}


def test_changes_anywhere_in_the_checkout_of_a_module_below_its_top_refused(code, tmp_path):
    # The applications deploy the whole checkout, the launcher and the program with the module.
    module = module_clone(code.path, tmp_path)
    (module / "nested").mkdir()
    (module / "file").write_text("changed beside the module folder")
    with pytest.raises(stack.StackError, match="changes that are not committed"):
        stack.source_commit({"module": str(module / "nested"), "repository": f"file://{code.path}"})


def test_module_folder_outside_git_refused(code, tmp_path):
    folder = tmp_path / "plain"
    folder.mkdir()
    with pytest.raises(stack.StackError, match="not in a git checkout"):
        stack.source_commit({"module": str(folder), "repository": f"file://{code.path}"})


def test_missing_module_folder_refused(code, tmp_path):
    with pytest.raises(stack.StackError, match="module is the folder"):
        stack.source_commit({"module": str(tmp_path / "missing"), "repository": f"file://{code.path}"})


def test_unreadable_source_repository_refused(code, tmp_path):
    module = module_clone(code.path, tmp_path)
    with pytest.raises(stack.StackError, match="branches and tags of the source repository cannot be read"):
        stack.source_commit({"module": str(module), "repository": f"file://{tmp_path}/missing"})


@pytest.mark.parametrize("repository", ["", "ssh://host/repo", "http://host/repo", "file:///a b"])
def test_source_address_refused(repository, tmp_path):
    with pytest.raises(stack.StackError, match="file:// or https://"):
        stack.source_commit({"module": str(tmp_path), "repository": repository})


def test_credentials_go_to_the_git_environment_only():
    env = stack.git_env("reader:test-read-token")
    assert env["GIT_CONFIG_KEY_0"] == "http.extraHeader"
    assert env["GIT_CONFIG_VALUE_0"] == "Authorization: Basic cmVhZGVyOnRlc3QtcmVhZC10b2tlbg=="
    assert env["GIT_CONFIG_GLOBAL"] == "/dev/null" and env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert "GIT_CONFIG_COUNT" not in stack.git_env("")


# --- signed-tag ------------------------------------------------------------------------------------------------------

def test_signed_tag_accepts_a_signed_tag_on_the_commit(code):
    run = subprocess.run([sys.executable, str(SCRIPT), "signed-tag"], capture_output=True, text=True, timeout=60,
                         input=json.dumps(code.query()))
    assert run.returncode == 0, run.stderr
    result = json.loads(run.stdout)
    assert result["commit"] == code.commit
    assert result["tag"] == git("rev-parse", "refs/tags/v1.0.0", cwd=code.path)


def test_signed_tag_on_another_commit_refused(code):
    other = git("rev-parse", "HEAD", cwd=code.path)
    with pytest.raises(stack.StackError, match="points to .*not to the commit"):
        stack.signed_tag(code.query(commit=other))


def test_signed_tag_signed_by_an_unknown_key_refused(code, tmp_path):
    stranger, _ = key(tmp_path, "stranger")
    git("tag", "-s", "-m", "release", "v2.0.0", code.commit, cwd=code.path, signing_key=stranger)
    with pytest.raises(stack.StackError, match="not valid for any key"):
        stack.signed_tag(code.query(version="v2.0.0"))


def test_signed_tag_trusted_key_of_another_signer_list_refused(code, tmp_path):
    _, other_signer = key(tmp_path, "other")
    with pytest.raises(stack.StackError, match="not valid for any key"):
        stack.signed_tag(code.query(signers=other_signer))


def test_unsigned_annotated_tag_refused(code):
    git("tag", "-a", "-m", "release", "v3.0.0", code.commit, cwd=code.path)
    with pytest.raises(stack.StackError, match="no SSH signature"):
        stack.signed_tag(code.query(version="v3.0.0"))


def test_lightweight_tag_refused(code):
    git("tag", "v4.0.0", code.commit, cwd=code.path)
    with pytest.raises(stack.StackError, match="lightweight"):
        stack.signed_tag(code.query(version="v4.0.0"))


def test_signed_tag_under_another_name_refused(code):
    tag = git("rev-parse", "refs/tags/v1.0.0", cwd=code.path)
    git("update-ref", "refs/tags/v9.0.0", tag, cwd=code.path)
    with pytest.raises(stack.StackError, match="carries another name"):
        stack.signed_tag(code.query(version="v9.0.0"))


def test_missing_tag_refused(code):
    with pytest.raises(stack.StackError, match="cannot be fetched"):
        stack.signed_tag(code.query(version="v5.0.0"))


@pytest.mark.parametrize("changes, message", [
    ({"repository": "ssh://host/repo"}, "file:// or https://"),
    ({"version": "../main"}, "name of a tag"),
    ({"version": "-v1"}, "name of a tag"),
    ({"version": "v1.lock"}, "name of a tag"),
    ({"commit": "main"}, "full commit hash"),
    ({"commit": "0123456"}, "full commit hash"),
    ({"signers": ""}, "allowed signers"),
    ({"signers": "not a key"}, "allowed signers"),
])
def test_bad_tag_query_refused(code, changes, message):
    with pytest.raises(stack.StackError, match=message):
        stack.signed_tag(code.query(**changes))


def test_error_exit_names_the_failure_only(code):
    run = subprocess.run([sys.executable, str(SCRIPT), "signed-tag"], capture_output=True, text=True, timeout=60,
                         input=json.dumps(code.query(version="v5.0.0", authentication="u:test-secret")))
    assert run.returncode == 1 and run.stderr.startswith("stack: ") and "test-secret" not in run.stderr


def test_unknown_command_shows_usage():
    run = subprocess.run([sys.executable, str(SCRIPT), "nothing"], capture_output=True, text=True, timeout=30)
    assert run.returncode == 2 and "signed-tag" in run.stderr


def test_older_python_refused(capsys):
    assert stack.main(["stack.py", "signed-tag"], version=(3, 12, 0)) == 1
    assert stack.main(["stack.py", "source-commit"], version=(3, 12, 0)) == 1
    assert "Python 3.13 or later is required" in capsys.readouterr().err


def test_readme_asks_for_the_python_that_stack_needs():
    assert "| Python | 3.13 or later |" in (ROOT / "README.md").read_text()


# --- empty-bucket -----------------------------------------------------------------------------------------------------

KEY_SECRET = "test-key-secret"  # fake test value


def bucket_env(**changes):
    return {"CELLAR_HOST": "cellar.example.test", "CELLAR_KEY_ID": "test-key-id", "CELLAR_KEY_SECRET": KEY_SECRET,
            "BUCKET": "greycat-backup-a1b2c3", **changes}


def listing(keys, truncated=False):
    versions = "".join(f"<Version><Key>{k}</Key><VersionId>null</VersionId></Version>" for k in keys)
    more = "<NextKeyMarker>m</NextKeyMarker><NextVersionIdMarker>v</NextVersionIdMarker>" if truncated else ""
    return (f'<ListVersionsResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">{versions}'
            f"<IsTruncated>{'true' if truncated else 'false'}</IsTruncated>{more}</ListVersionsResult>")


@pytest.fixture
def cellar(monkeypatch):
    """Replaces the signed requests: listings come from a queue, deletions are recorded."""
    state = {"listings": [], "deleted": [], "requests": []}

    def s3(method, url, key_id, key_secret, body=None):
        state["requests"].append((method, url))
        if method == "GET":
            return 200, state["listings"].pop(0)
        state["deleted"].append(body)
        return 200, "<DeleteResult/>"

    monkeypatch.setattr(stack, "s3", s3)
    return state


def no_sleep(_):
    pass


def test_empty_bucket_does_nothing_without_force(cellar):
    assert stack.empty_bucket(bucket_env()) is None
    assert stack.empty_bucket(bucket_env(FORCE_DESTROY="false")) is None
    assert cellar["requests"] == []


def test_empty_bucket_deletes_every_version_then_checks_again(cellar):
    cellar["listings"] = [listing(["restic/config", "restic/data/00/abc"]), listing([])]
    assert stack.empty_bucket(bucket_env(FORCE_DESTROY="true"), sleep=no_sleep) == 2
    (body,) = cellar["deleted"]
    assert "<Key>restic/config</Key>" in body and "<Key>restic/data/00/abc</Key>" in body


def test_empty_bucket_follows_the_pages(cellar):
    cellar["listings"] = [listing(["a"], truncated=True), listing(["b"]), listing([])]
    assert stack.empty_bucket(bucket_env(FORCE_DESTROY="true"), sleep=no_sleep) == 2
    assert "key-marker=m" in cellar["requests"][1][1]


def test_empty_bucket_still_written_to_is_reported(cellar):
    cellar["listings"] = [listing(["a"])] * stack.EMPTY_PASSES
    with pytest.raises(stack.StackError, match="still written to"):
        stack.empty_bucket(bucket_env(FORCE_DESTROY="true"), sleep=no_sleep)


@pytest.mark.parametrize("changes", [{"BUCKET": "a/../b"}, {"CELLAR_HOST": "host/path"}, {"CELLAR_KEY_ID": ""}])
def test_empty_bucket_refuses_bad_settings(cellar, changes):
    with pytest.raises(stack.StackError):
        stack.empty_bucket(bucket_env(FORCE_DESTROY="true", **changes), sleep=no_sleep)
    assert cellar["requests"] == []


def test_cellar_keys_go_through_stdin_never_the_command_line(curl):
    curl.answer(200, listing([]))
    assert stack.empty_bucket(bucket_env(FORCE_DESTROY="true"), sleep=no_sleep) == 0
    (call,) = curl.calls()
    assert KEY_SECRET in call["stdin"] and not any(KEY_SECRET in arg for arg in call["argv"])
    assert "--aws-sigv4" in call["argv"]
