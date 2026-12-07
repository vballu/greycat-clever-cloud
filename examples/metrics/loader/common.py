"""Settings and access shared by the tools of the loader application: the target GreyCat and the Cellar (CELLAR_BUCKET).

The target GreyCat is described by the environment of the application:
- TARGET_NAME: short name of the installation, such as metrics;
- TARGET_URL: its address, public or through the Network Group;
- GC_AUTOMATE_PASSWORD: the password of the automate account on that GreyCat.
The dataset is described by two required settings, specific to the installation:
- CELLAR_BUCKET: the bucket of the Cellar;
- SOURCE_PREFIX: the folder of the data to load in that bucket (such as series-metrics/24h-<end>/).
The tools never read the storage of GreyCat: they go through its API, with that account.
"""

import http.client
import json
import math
import os
import time
import urllib.error
import urllib.request

ACCOUNT = "automate"
# Required settings read when used, through `common.BUCKET` and `common.SOURCE_PREFIX`: attribute name, setting.
REQUIRED = {"BUCKET": "CELLAR_BUCKET", "SOURCE_PREFIX": "SOURCE_PREFIX"}


def required(name, env=None):
    """A required setting, specific to the installation: without a value, the tool stops and names it."""
    value = str((os.environ if env is None else env).get(name, "") or "").strip()
    if not value:
        raise SystemExit(f"{name} is required: it has no default value, it is specific to each installation")
    return value


def number(env, name, default, low, high, whole=False):
    """A numeric setting read from the environment: a finite number, between two bounds, whole if `whole`. Anything
    else stops the tool with the name of the setting. The same reader as the one of the triple store tools: int() and
    float() would let `nan`, `inf` and negative numbers through (FILES_PER_LOT=-1 would make no lot)."""
    raw = str(env.get(name, "") or "").strip()
    if not raw:
        return default
    try:
        if whole and not (raw.isascii() and raw.isdigit()):
            raise ValueError(raw)
        value = int(raw) if whole else float(raw)
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or not low <= value <= high:
        kind = "a whole number" if whole else "a number"
        raise SystemExit(f"{name} must be {kind} between {low} and {high}, got {raw!r}")
    return value


def choice(env, name, default, allowed):
    """A setting that takes one value of a list. Empty or absent: `default`. Any other value stops the tool with the
    name of the setting and the list."""
    raw = str(env.get(name, "") or "").strip()
    if not raw:
        return default
    if raw not in allowed:
        raise SystemExit(f"{name} takes one of these values: {', '.join(allowed)}. Got {raw!r}")
    return raw


def __getattr__(name):
    if name in REQUIRED:
        return required(REQUIRED[name])
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def results_prefix(target=None):
    """Folder of the results of an installation in the Cellar."""
    return f"results/{target or os.environ['TARGET_NAME']}"


class TaskError(Exception):
    """A GreyCat background task ended in error or was cancelled."""


# GreyCat is reached through the Network Group or on the machine itself, over http: never through a proxy. urllib
# follows `http_proxy` and `ALL_PROXY` even towards 127.0.0.1: the password of the account, then each session, would
# go in clear to the proxy of the workstation or of the container. This client reads no proxy variable.
DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def urlopen(request, timeout):
    """`urllib.request.urlopen` without a proxy: the only path of the calls to GreyCat."""
    return DIRECT.open(request, timeout=timeout)


def post(url, data, token=None, timeout=1800, extra=None):
    """POST of a JSON body already encoded; returns the decoded answer."""
    headers = {"Content-Type": "application/json", **(extra or {})}
    if token:
        headers["Authorization"] = token
    req = urllib.request.Request(url, data=data, method="POST", headers=headers)
    with urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read())


class GreyCat:
    """A session on a GreyCat, opened with an account and its password."""

    def __init__(self, url, user=ACCOUNT, password=None):
        self.url = url.rstrip("/")
        self.user = user
        password = password if password is not None else os.environ["GC_AUTOMATE_PASSWORD"]
        self.token = post(f"{self.url}/runtime::Identity::login", json.dumps([user, password]).encode(), timeout=60)

    def call(self, fn, args=(), timeout=1800):
        """Calls module::function with its arguments; fn holds the module."""
        return post(f"{self.url}/{fn}", json.dumps(list(args)).encode(), self.token, timeout)

    def get(self, path, timeout=60):
        req = urllib.request.Request(f"{self.url}/{path}", headers={"Authorization": self.token})
        with urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read())

    def put_file(self, path, data, timeout=1800, size=None):
        """Uploads a file into the folder of the account on GreyCat (PUT /files/<account>/<path>).
        `data` is a byte string, or a file opened in binary mode with its size `size`:
        it is then streamed. Returns its path relative to files/, the one metrics::import_file expects."""
        target = f"{self.user}/{path}"
        headers = {"Authorization": self.token}
        if size is not None:
            headers["Content-Length"] = str(size)
        req = urllib.request.Request(f"{self.url}/files/{target}", data=data, method="PUT", headers=headers)
        with urlopen(req, timeout=timeout) as resp:
            resp.read()
        return target

    def delete_file(self, path, timeout=60):
        req = urllib.request.Request(f"{self.url}/files/{self.user}/{path}", method="DELETE",
                                     headers={"Authorization": self.token})
        with urlopen(req, timeout=timeout) as resp:
            resp.read()

    def call_task(self, fn, args=(), task_class="large", timeout=7200, poll=5.0, sleep=time.sleep):
        """Calls module::function as a background task, on a worker of the requested class, and waits for its result.
        A direct call runs on a worker of the small class, which has the smallest cache.
        Raises TaskError if the task ends in error or cancelled, TimeoutError if it takes too long."""
        task = post(f"{self.url}/{fn}", json.dumps(list(args)).encode(), self.token, 300, {"task": task_class})
        task_id, waited = task["task_id"], 0.0
        while True:
            state = self.call("runtime::Task::tasks", [[task_id]], 60)[0]
            status = state["status"] if state else "unknown"
            if status in ("ended", "error", "cancelled", "unknown"):
                break
            if waited >= timeout:
                raise TimeoutError(f"task {task_id} still {status} after {timeout} s")
            sleep(poll)
            waited += poll
        if status == "unknown":
            raise TaskError(f"task {task_id} unknown to the server")
        result = self.get(f"files/{self.user}/tasks/{task_id}/result.gcb?json")
        if status != "ended":
            raise TaskError(f"task {task_id} {status}: {json.dumps(result, ensure_ascii=False)[:300]}")
        return result


# How long a tool waits for GreyCat to be ready, in seconds (READY_WAIT_SECONDS).
READY_WAIT = number(os.environ, "READY_WAIT_SECONDS", 1800, 0, 86400)


class NotReady(Exception):
    """GreyCat did not answer GET /ready with 2xx within READY_WAIT_SECONDS."""


def not_ready(error):
    """True for an answer of GET /ready that says GreyCat is not ready yet: 404 (the launcher writes the file once the
    accounts are set up), 5xx, or no answer at all (GreyCat still building or starting). The rule of
    extensions/sparql/tools/common.py."""
    if isinstance(error, urllib.error.HTTPError):
        return error.code == 404 or error.code >= 500
    return isinstance(error, (urllib.error.URLError, ConnectionError, TimeoutError, http.client.HTTPException))


def wait_ready(url, bound=None, sleep=time.sleep, clock=time.monotonic, said=None):
    """Returns once GET <url>/ready answers 2xx: the launcher answers so only once every account is set up. The loader
    application is deployed with GreyCat, and starts before it is ready: it waits here, after 1 s, then 2, 4, up to
    30 s between two attempts, `bound` seconds at most (READY_WAIT_SECONDS), then NotReady. `said(error)` is called on
    the first answer that is not ready. Another answer (401, 403) is raised at once. The rule of wait_ready of
    extensions/sparql/tools/common.py."""
    bound = READY_WAIT if bound is None else bound
    wait, spent, told_once = 1.0, 0.0, False
    while True:
        began = clock()
        try:
            with urlopen(urllib.request.Request(f"{url.rstrip('/')}/ready"), timeout=10):
                return
        except Exception as e:  # noqa: BLE001, sorted by `not_ready`
            spent += clock() - began
            if not not_ready(e):
                raise
            if spent >= bound:
                raise NotReady(f"GreyCat is not ready after {bound:.0f} s (READY_WAIT_SECONDS): GET /ready last "
                               f"answered {type(e).__name__}: {e}") from e
            if said is not None and not told_once:
                said(e)
                told_once = True
            pause = min(wait, bound - spent)
            sleep(pause)
            spent += pause
            wait = min(wait * 2, 30.0)


def target(sleep=time.sleep, clock=time.monotonic):
    """A session on the target GreyCat (TARGET_URL), opened once GreyCat says it is ready (`wait_ready`)."""
    url = os.environ["TARGET_URL"]
    wait_ready(url, sleep=sleep, clock=clock, said=lambda error: print(
        f"GreyCat is not ready yet ({type(error).__name__}: {error}): waiting for GET /ready, {READY_WAIT:.0f} s at "
        "most (READY_WAIT_SECONDS)", flush=True))
    return GreyCat(url)


def forget_file(gc, remote, say=print):
    """Deletes a file uploaded to GreyCat, once read. A failure stops nothing (the next upload under that name
    overwrites it) but it is said: fail fast, never silent."""
    try:
        gc.delete_file(remote)
    except OSError as e:
        say(f"WARNING: file uploaded to GreyCat not deleted: {remote}: {type(e).__name__}: {e}")


def missing_in_cellar(error):
    """True if the error only says that the object asked of the Cellar does not exist (404, NoSuchKey)."""
    code = str(((getattr(error, "response", None) or {}).get("Error") or {}).get("Code", ""))
    return code in ("404", "NoSuchKey", "NotFound")


class Answer(Exception):
    """An answer of GreyCat that does not carry a field it always carries, or not with its type."""


KINDS = {int: "a whole number", bool: "a boolean", list: "a list", str: "a text"}


def fields(answer, kinds, call, fail=Answer):
    """Checks an answer of GreyCat before any read: an object that carries each field of `kinds` (name: int, bool,
    list or str), with that type. Returns the answer, which is then read by `answer[field]`.

    Fail fast: a field read by `.get(field, "")` would leave an empty cell in the journal, and the abnormal answer (a
    GreyCat of another version, something else than the expected result) would pass. `fail`: the exception of the
    tool."""
    if not isinstance(answer, dict):
        raise fail(f"{call} returned {answer!r:.200} instead of its fields: check that GreyCat and this tool are of the "
                   "same version")
    for name, kind in kinds.items():
        if name not in answer:
            raise fail(f"field {name} missing from the answer of {call}: check that the deployed GreyCat and this tool "
                       "are of the same version (any up-to-date version returns this field)")
        value = answer[name]
        # a boolean is a whole number too for Python: it does not stand for one
        if not isinstance(value, kind) or (kind is not bool and isinstance(value, bool)):
            raise fail(f"field {name} of the answer of {call}: {KINDS[kind]} expected, got {value!r:.100}: check that "
                       "the deployed GreyCat and this tool are of the same version")
    return answer


def if_present(read):
    """Reads an object of the Cellar that may be missing (first run): returns what `read()` returns, or None if it is
    missing. Fail fast: an error taken for "missing" would start the load again from zero without saying so. Only the
    absence is kept; any other error goes up."""
    try:
        return read()
    except Exception as e:  # noqa: BLE001, sorted by `missing_in_cellar`, the others go up
        if missing_in_cellar(e):
            return None
        raise


def s3_client():
    import boto3
    from botocore.config import Config
    return boto3.client(
        "s3", endpoint_url=f"https://{os.environ['CELLAR_ADDON_HOST']}",
        aws_access_key_id=os.environ["CELLAR_ADDON_KEY_ID"],
        aws_secret_access_key=os.environ["CELLAR_ADDON_KEY_SECRET"],
        # the Cellar sometimes answers "503 Service Unavailable" for a short while: boto3 retries by itself, 10
        # attempts at most, in adaptive mode (as extensions/sparql/tools/common.py)
        config=Config(request_checksum_calculation="when_required",
                      response_checksum_validation="when_required", retries={"max_attempts": 10, "mode": "adaptive"}))


def keys(s3, bucket=None, prefix=None):
    out = []
    bucket = bucket or required("CELLAR_BUCKET")
    prefix = prefix or required("SOURCE_PREFIX")
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        out += [o["Key"] for o in page.get("Contents", []) if o["Key"].endswith(".ndjson.gz")]
    return sorted(out)
