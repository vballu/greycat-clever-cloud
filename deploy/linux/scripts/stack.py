#!/usr/bin/env python3
"""Installation steps run by OpenTofu, on the machine that runs it.

    stack.py source-commit    prints the commit of the git checkout that holds the module folder, once a branch or a
                              tag of the repository is found to point to it (OpenTofu external data source; query:
                              module, repository, optional authentication as <account>:<password> or
                              <account>:<token>).
    stack.py signed-tag       checks the signed tag of this repository before anything is deployed (OpenTofu external
                              data source; query: repository, version, commit, signers, optional authentication).
                              The tag is an annotated tag named version, signed with an SSH key of signers, and it
                              points to commit. Anything else stops the plan.
    stack.py single-instance  turns zero-downtime deployment off: the old instance stops before the new one starts.
                              Environment: CLEVER_TOKEN, CLEVER_SECRET, ORGANISATION, APP_ID, optional CLEVER_API.
    stack.py empty-bucket     deletes every object, every version included, from the Cellar bucket BUCKET, only when
                              FORCE_DESTROY is true: Cellar refuses to delete a bucket that holds data. Environment:
                              CELLAR_HOST, CELLAR_KEY_ID, CELLAR_KEY_SECRET, BUCKET, FORCE_DESTROY.

Clever Cloud requests go through curl, with the OAuth signature in its configuration on stdin, never on a command line.
git runs without the system and user configuration, without credential helper and without following redirects:
credentials only go to the given address, from the environment of git, never from a command line.
Errors name what failed, never a secret.
"""

import base64
import hashlib
import json
import os
import re
import subprocess  # nosec B404
import sys
import tempfile
import time
import urllib.parse
import xml.etree.ElementTree as ElementTree  # nosec B405
from xml.sax.saxutils import escape

SIGV4 = "aws:amz:us-east-1:s3"
S3_NS = "{http://s3.amazonaws.com/doc/2006-03-01/}"


class StackError(Exception):
    pass


GIT_SECONDS = 300  # longest time of one git command: a fetch that hangs stops the plan instead of waiting
REPOSITORY = re.compile(r"(file|https)://[^\s]+")
COMMIT = re.compile(r"[0-9a-f]{40}")
# A tag name: letters, digits, dots, hyphens, underscores and slashes, never "..", never a leading "-" or "/".
VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,127}")
# One line of an allowed signers file (ssh-keygen ALLOWED SIGNERS): principals, optional options, key type, key.
SIGNER = re.compile(r'[^\s#][^\s]*( [a-z-]+(="[^"\n]*")?(,[a-z-]+(="[^"\n]*")?)*)? (ssh-ed25519|ecdsa-sha2-nistp(256|384|521)'
                    r'|sk-ssh-ed25519@openssh\.com|sk-ecdsa-sha2-nistp256@openssh\.com|ssh-rsa|rsa-sha2-(256|512)) '
                    r'[A-Za-z0-9+/]+={0,3}( [^\n]*)?')


# The OAuth consumer of Clever Tools, which issued the token and secret that `clever login` writes. Clever Tools
# publishes it in its source: it identifies the client, it is not a secret.
CLEVER_TOOLS_CONSUMER = ("T5nFjKeHH4AIlEveuGhB5S3xg8T19e", "MgVMqTr6fWlf2M0tkC2MXOnhfqBWDT")
CLEVER_API = "https://api.clever-cloud.com"
# Where the signed API requests may go: an https:// host, or the local machine over http:// for the tests alone. No
# path, no credentials: the OAuth header never travels in clear to another host.
API_ADDRESS = re.compile(r"https://[A-Za-z0-9.-]+(:[0-9]{1,5})?|http://(127\.0\.0\.1|localhost)(:[0-9]{1,5})?")


def api_base(env):
    """CLEVER_API, or the Clever Cloud API by default, once it is found to be an address the API calls may use."""
    base = env.get("CLEVER_API") or CLEVER_API
    if not API_ADDRESS.fullmatch(base):
        raise StackError("CLEVER_API is an https:// address with no path (http:// only for 127.0.0.1 or localhost, in "
                         "the tests)")
    return base


def oauth_header(token, secret, now=time.time):
    """The Authorization value of a Clever Cloud API request, signed with OAuth 1.0 PLAINTEXT from the token and secret
    of `clever login` (CLEVER_TOKEN, CLEVER_SECRET)."""
    consumer, consumer_secret = CLEVER_TOOLS_CONSUMER
    values = {"oauth_consumer_key": consumer, "oauth_token": token, "oauth_signature_method": "PLAINTEXT",
              "oauth_signature": f"{consumer_secret}&{secret}", "oauth_timestamp": str(int(now())),
              "oauth_nonce": os.urandom(16).hex(), "oauth_version": "1.0"}
    return "OAuth " + ", ".join(f'{name}="{urllib.parse.quote(value, safe="")}"' for name, value in values.items())


def quote(value):
    """A value for a double-quoted string of a curl configuration."""
    return value.replace("\\", "\\\\").replace('"', '\\"')


def curl(method, url, config, body=None, content_type="application/json", extra=()):
    """(HTTP status, body) of one request. Status 0 when the host does not respond."""
    command = ["curl", "-q", "-sS", "-o", "-", "-w", "\n%{http_code}", "-K", "-", "-X", method, "--max-time", "60",
               *extra]
    with tempfile.NamedTemporaryFile("w", suffix=".body") as data:
        if body is not None:
            data.write(body)
            data.flush()
            command += ["--data-binary", f"@{data.name}", "-H", f"Content-Type: {content_type}"]
        run = subprocess.run([*command, url], input=config, capture_output=True, text=True)  # nosec B603
    content, _, status = run.stdout.rpartition("\n")
    return (int(status) if status.isdigit() else 0), content


def check_api_env(env):
    for name in ("CLEVER_TOKEN", "CLEVER_SECRET", "ORGANISATION", "APP_ID"):
        if not env.get(name):
            raise StackError(f"{name} is not set")
    for name in ("ORGANISATION", "APP_ID"):
        if not re.fullmatch(r"[A-Za-z0-9_-]+", env[name]):
            raise StackError(f"{name} has unexpected characters")


def single_instance(env):
    """The API calls the inverse of zero-downtime deployment "homogeneous": homogeneous = true turns it off
    (Clever Tools: clever config set zero-downtime false)."""
    check_api_env(env)
    base = api_base(env)
    url = f"{base}/v2/organisations/{env['ORGANISATION']}/applications/{env['APP_ID']}"
    status, _ = curl("PUT", url, f'header = "Authorization: {quote(oauth_header(env["CLEVER_TOKEN"], env["CLEVER_SECRET"]))}"\n',
                     body=json.dumps({"homogeneous": True}))
    if not 200 <= status < 300:
        raise StackError(f"Clever Cloud refused PUT / on {env['APP_ID']} (HTTP {status})")


def s3(method, url, key_id, key_secret, body=None):
    """One signed Cellar request, the keys in the curl configuration on stdin. A request body is XML, sent with its
    Content-MD5 header, which S3 requires on multi-object delete requests."""
    extra = ["--aws-sigv4", SIGV4]
    if body is not None:
        digest = hashlib.md5(body.encode(), usedforsecurity=False).digest()
        extra += ["-H", "Content-MD5: " + base64.b64encode(digest).decode()]
    config = f'user = "{quote(key_id)}:{quote(key_secret)}"\n'
    return curl(method, url, config, body=body, content_type="application/xml", extra=extra)


def cellar_env(env):
    """(host, key ID, key secret, bucket). The host and the bucket name go into URLs: they are checked first."""
    for name in ("CELLAR_HOST", "CELLAR_KEY_ID", "CELLAR_KEY_SECRET", "BUCKET"):
        if not env.get(name):
            raise StackError(f"{name} is not set")
    for name in ("CELLAR_HOST", "BUCKET"):
        if not re.fullmatch(r"[A-Za-z0-9.-]+", env[name]):
            raise StackError(f"{name} has unexpected characters")
    return env["CELLAR_HOST"], env["CELLAR_KEY_ID"], env["CELLAR_KEY_SECRET"], env["BUCKET"]


def object_versions(host, bucket, key_id, key_secret):
    """Every (key, version ID) pair in the bucket, delete markers included, page by page."""
    marker = {}
    while True:
        query = "versions" + "".join(f"&{k}={urllib.parse.quote(v, safe='')}" for k, v in marker.items())
        status, body = s3("GET", f"https://{host}/{bucket}?{query}", key_id, key_secret)
        if status == 404:
            return
        if status != 200:
            raise StackError(f"Cellar refused to list {bucket} (HTTP {status})")
        try:
            # The listing comes from Cellar over HTTPS. Python 3.13 resolves no external entity and its expat bounds
            # entity expansion: a hostile document can neither read files nor exhaust memory.
            root = ElementTree.fromstring(body)  # nosec B314
        except ElementTree.ParseError:
            raise StackError(f"the listing of {bucket} is unreadable") from None
        for kind in ("Version", "DeleteMarker"):
            for item in root.iter(f"{S3_NS}{kind}"):
                yield item.findtext(f"{S3_NS}Key"), item.findtext(f"{S3_NS}VersionId") or "null"
        if root.findtext(f"{S3_NS}IsTruncated") != "true":
            return
        marker = {"key-marker": root.findtext(f"{S3_NS}NextKeyMarker") or "",
                  "version-id-marker": root.findtext(f"{S3_NS}NextVersionIdMarker") or ""}


DELETE_BATCH = 1000  # the S3 limit of one multi-object delete request
EMPTY_PASSES = 20
EMPTY_PAUSE_SECONDS = 5


def delete_request(batch):
    objects = "".join(f"<Object><Key>{escape(key)}</Key><VersionId>{escape(version)}</VersionId></Object>"
                      for key, version in batch)
    return f'<Delete xmlns="http://s3.amazonaws.com/doc/2006-03-01/"><Quiet>true</Quiet>{objects}</Delete>'


def empty_bucket(env, sleep=time.sleep):
    """Number of object versions deleted, or None when FORCE_DESTROY is not true (nothing is deleted).
    Each pass lists the bucket and deletes what it found, then pauses, so that a last write in progress ends first.
    A bucket still written to after EMPTY_PASSES passes is reported instead of being emptied forever."""
    if env.get("FORCE_DESTROY") != "true":
        return None
    host, key_id, key_secret, bucket = cellar_env(env)
    deleted = 0
    for _ in range(EMPTY_PASSES):
        found = list(object_versions(host, bucket, key_id, key_secret))
        if not found:
            return deleted
        for start in range(0, len(found), DELETE_BATCH):
            batch = found[start:start + DELETE_BATCH]
            status, answer = s3("POST", f"https://{host}/{bucket}?delete", key_id, key_secret,
                                body=delete_request(batch))
            if status != 200 or "<Error>" in answer:
                raise StackError(f"Cellar refused to delete objects from {bucket} (HTTP {status})")
            deleted += len(batch)
        sleep(EMPTY_PAUSE_SECONDS)
    raise StackError(f"{bucket} still holds objects after {EMPTY_PASSES} passes: the bucket is still written to")


def git_env(authentication):
    """The environment of git: no system or user configuration, no prompt, credentials as an extra header."""
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_CONFIG_COUNT"):
        env.pop(name, None)
    if authentication:
        credentials = base64.b64encode(authentication.encode()).decode()
        env.update({"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.extraHeader",
                    "GIT_CONFIG_VALUE_0": f"Authorization: Basic {credentials}"})
    return env


def git(args, env, cwd=None):
    """One git command, bounded in time. Returns the completed process."""
    try:
        return subprocess.run(["git", "-c", "credential.helper=", "-c", "http.followRedirects=false", *args],  # nosec
                              capture_output=True, text=True, env=env, cwd=cwd, timeout=GIT_SECONDS)
    except subprocess.TimeoutExpired:
        raise StackError(f"git {args[0]} did not finish in {GIT_SECONDS} s") from None


def module_commit(module):
    """The commit checked out in the git checkout that holds the module folder, at any depth: OpenTofu keeps the .git
    folder of a git:: module source (deploy/linux below it), and a local module source lies in a clone. The whole
    checkout must hold that commit and nothing else: OpenTofu runs the files on disk while the applications deploy the
    commit, with the launcher and the program, so a changed, staged or untracked file (ignored files aside) anywhere in
    it would make the two differ."""
    if not module or not os.path.isdir(module):
        raise StackError("module is the folder of the module code")
    env = git_env(None)
    top = git(["rev-parse", "--show-toplevel"], env, cwd=module)
    if top.returncode != 0 or not top.stdout.strip():
        raise StackError("the module folder is not in a git checkout: take the module from a git:: source "
                         "or from a local clone of this repository")
    top = top.stdout.strip()
    commit = git(["rev-parse", "HEAD"], env, cwd=top).stdout.strip()
    if not COMMIT.fullmatch(commit):
        raise StackError("the commit of the checkout of the module cannot be read")
    status = git(["status", "--porcelain", "--untracked-files=all"], env, cwd=top)
    if status.returncode != 0:
        raise StackError("the state of the checkout of the module cannot be read (git status)")
    if status.stdout.strip():
        changed = ", ".join(line[3:] for line in status.stdout.splitlines()[:5])
        raise StackError(f"the checkout of the module holds changes that are not committed ({changed}): OpenTofu "
                         "would run them while the applications deploy the commit. Commit, remove or ignore them")
    return commit


def source_commit(query):
    """{"commit": hash}: the commit of the checkout of the module, once a branch or a tag of the repository is found
    to point to it. The module source and code.repository then name the same code."""
    repository = query.get("repository") or ""
    if not REPOSITORY.fullmatch(repository):
        raise StackError("repository is a file:// or https:// address")
    commit = module_commit(query.get("module") or "")
    run = git(["ls-remote", repository], git_env(query.get("authentication")))
    if run.returncode != 0:
        raise StackError("the branches and tags of the source repository cannot be read: it must be a git repository, "
                         "reachable with code.authentication when it needs credentials")
    # A tag line carries the tag object; its "^{}" line carries the commit it points to.
    if commit not in {line.split("\t", 1)[0] for line in run.stdout.splitlines()}:
        raise StackError(f"no branch or tag of code.repository points to {commit}, the commit of the module code: "
                         "take the module and code.repository from the same repository, at a pushed branch or tag")
    return {"commit": commit}


def check_tag_query(query):
    repository = query.get("repository") or ""
    version = query.get("version") or ""
    commit = query.get("commit") or ""
    signers = query.get("signers") or ""
    if not REPOSITORY.fullmatch(repository):
        raise StackError("repository is a file:// or https:// address")
    if not VERSION.fullmatch(version) or ".." in version or version.endswith((".", "/", ".lock")):
        raise StackError("version is the name of a tag, such as v1.0.0")
    if not COMMIT.fullmatch(commit):
        raise StackError("commit is a full commit hash: 40 lower-case hexadecimal characters")
    lines = [line for line in signers.splitlines() if line.strip()]
    if not lines or not all(SIGNER.fullmatch(line) for line in lines):
        raise StackError("signers is an allowed signers file: one line per key, such as "
                         '<email> namespaces="git" ssh-ed25519 AAAA...')
    return repository, version, commit, "\n".join(lines) + "\n"


def signed_tag(query):
    """{"commit": hash, "tag": tag object hash} once the tag is checked. The tag is fetched alone into an empty
    repository, with every received object checked (transfer.fsckObjects)."""
    repository, version, commit, signers = check_tag_query(query)
    env = git_env(query.get("authentication"))
    with tempfile.TemporaryDirectory(prefix="signed-tag.") as work:
        repo = os.path.join(work, "repository.git")
        allowed = os.path.join(work, "allowed_signers")
        with open(allowed, "w") as handle:
            handle.write(signers)
        if git(["init", "-q", "--bare", repo], env).returncode != 0:
            raise StackError("git init failed in a temporary directory")
        fetch = git(["-c", "transfer.fsckObjects=true", "fetch", "-q", "--no-tags", "--depth", "1", repository,
                     f"refs/tags/{version}:refs/tags/{version}"], env, cwd=repo)
        if fetch.returncode != 0:
            raise StackError(f"the tag {version} cannot be fetched from the repository: it must exist there")
        kind = git(["cat-file", "-t", f"refs/tags/{version}"], env, cwd=repo).stdout.strip()
        if kind != "tag":
            raise StackError(f"{version} is a lightweight tag: the code is taken from an annotated, signed tag only")
        body = git(["cat-file", "tag", f"refs/tags/{version}"], env, cwd=repo).stdout
        header = body.split("\n\n", 1)[0].splitlines()
        if f"tag {version}" not in header:
            raise StackError(f"the tag object fetched as {version} carries another name")
        if "-----BEGIN SSH SIGNATURE-----" not in body:
            raise StackError(f"{version} has no SSH signature: the tags are signed with an SSH key")
        verify = git(["-c", f"gpg.ssh.allowedSignersFile={allowed}", "verify-tag", f"refs/tags/{version}"], env,
                     cwd=repo)
        if verify.returncode != 0:
            raise StackError(f"the signature of {version} is not valid for any key of signers")
        target = git(["rev-parse", f"refs/tags/{version}^{{commit}}"], env, cwd=repo).stdout.strip()
        if target != commit:
            raise StackError(f"{version} points to {target or 'nothing'}, not to the commit {commit}: "
                             "nothing is deployed")
        tag = git(["rev-parse", f"refs/tags/{version}"], env, cwd=repo).stdout.strip()
    return {"commit": commit, "tag": tag}


PYTHON_MIN = (3, 13)  # the parse of the Cellar listing counts on the XML defences of Python 3.13 (object_versions)


def main(argv, version=sys.version_info):
    if tuple(version[:2]) < PYTHON_MIN:
        print(f"stack: Python {PYTHON_MIN[0]}.{PYTHON_MIN[1]} or later is required, this is "
              f"{version[0]}.{version[1]}", file=sys.stderr)
        return 1
    try:
        if argv[1:] == ["source-commit"]:
            json.dump(source_commit(json.load(sys.stdin)), sys.stdout)
        elif argv[1:] == ["signed-tag"]:
            json.dump(signed_tag(json.load(sys.stdin)), sys.stdout)
        elif argv[1:] == ["single-instance"]:
            single_instance(os.environ)
            print("stack: zero-downtime deployment off")
        elif argv[1:] == ["empty-bucket"]:
            deleted = empty_bucket(os.environ)
            print("stack: bucket kept (force_destroy_data is false)" if deleted is None
                  else f"stack: {deleted} object versions deleted")
        else:
            print(__doc__, file=sys.stderr)
            return 2
    except StackError as error:
        print(f"stack: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
