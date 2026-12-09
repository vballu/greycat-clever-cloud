"""Settings and access shared by the triple store test tools: the target GreyCat and the Cellar (CELLAR_BUCKET).

The target GreyCat is described by the environment of the automation application:
- TARGET_NAME: the deployment name, for example my-triple-store;
- TARGET_URL: its address on the Network Group;
- GC_AUTOMATE_PASSWORD: the password of the automate account on that GreyCat.
The data to process is described by:
- SOURCE_KEY: an N-Triples file in the Cellar, gzip-compressed or not;
- TARGET_GRAPH: the GreyCat graph (a named store) that receives it.
The tools never read GreyCat's storage: they go through its API, with that account.
"""

import re
import hashlib
import sys
import contextlib
import gzip
import http.client
import io
import json
import math
import os
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ACCOUNT = "automate"


def required(name, env=None):
    """A required setting, specific to the installation: without a value, the tool stops and names it."""
    value = str((os.environ if env is None else env).get(name, "") or "").strip()
    if not value:
        raise SystemExit(f"{name} is required: it has no default value, as it is specific to each installation")
    return value


def __getattr__(name):
    """`common.BUCKET`: the Cellar bucket (CELLAR_BUCKET, required), read when a tool uses it."""
    if name == "BUCKET":
        return required("CELLAR_BUCKET")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def results_prefix(target=None, run=None):
    """The results folder of a deployment in the Cellar. RESULTS_SUBFOLDER adds a subfolder, to keep the logs of one test run
    apart (another data model, another setting)."""
    run = run if run is not None else os.environ.get("RESULTS_SUBFOLDER", "")
    base = f"results/{target or os.environ['TARGET_NAME']}"
    return f"{base}/{run}" if run else base


def number(env, name, default, low, high, whole=False):
    """A numeric setting read from the environment: a finite number between two bounds, an integer if `whole`.
    Anything else stops the tool and names the setting: `nan` is neither greater nor smaller than anything, and a
    threshold set to `nan` or `inf` never triggers."""
    raw = str(env.get(name, "") or "").strip()
    if not raw:
        return default
    try:
        if whole and not raw.isascii() or whole and not raw.isdigit():
            raise ValueError(raw)
        value = int(raw) if whole else float(raw)
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or not low <= value <= high:
        kind = "an integer" if whole else "a number"
        raise SystemExit(f"{name} must be {kind} between {low} and {high}, got {raw!r}")
    return value


def switch(env, name):
    """A switch read from the environment: `1` turns it on; empty, absent or `0` leaves it off. Any other value stops
    the tool and names the setting: read as "not requested", `RELOAD_WORDS=yes` would let the loader end on "matches"
    without having redone anything. Every switch of every tool goes through here."""
    raw = env.get(name)
    if raw is None or raw == "" or raw == "0":
        return False
    if raw == "1":
        return True
    raise SystemExit(f"{name} is a switch: 1 to turn it on, empty to leave it off. Got {raw!r}")


def choice(env, name, default, allowed):
    """A setting that takes one value from a list. Empty or absent: `default`. Any other value stops the tool, naming
    the setting and the list: TASK_CLASS=big is never passed on to GreyCat silently."""
    raw = str(env.get(name, "") or "").strip()
    if not raw:
        return default
    if raw not in allowed:
        listed = ", ".join(value for value in allowed if value)
        raise SystemExit(f"{name} takes one of these values: {listed}. Got {raw!r}")
    return raw


def file_name(graph):
    """The graph name as it goes into a file name, local or uploaded. A graph named by an address
    (`<http://example.org/g>`) would put slashes into it, hence folders that do not exist: the first slice, then the
    loader log, would fail on a file error. Every file name built on a graph name goes through here, in every tool.
    Anything that is not a letter, digit, dot, hyphen or underscore is replaced, and a hash of the whole name keeps
    two distinct graphs in two files. A simple name stays as it is: the files of graphs already loaded keep their
    name."""
    if re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", graph) and graph not in (".", ".."):
        return graph
    return re.sub(r"[^A-Za-z0-9_.-]", "_", graph)[:60] + "_" + hashlib.sha256(graph.encode()).hexdigest()[:12]


# What GreyCat answers when two overlapping transactions have written to the same graph: it rejects the one that ends
# second, whole, at its end. The refusal comes from the storage engine, after the function has returned: the server
# code can neither catch it nor translate it. Two forms: "incompatible fusion, field=graph::Graph::guard,..." (or
# "incompatible fusion, pending_count") and "fusion error, concurrent modification of the same key". Only these two
# are recognised, not the word "fusion" alone: a refusal that quotes a client's value or a graph name holding it
# ("graph <urn:fusion> does not exist") is no conflict, and replaying it would only delay the real error. They are
# looked for anywhere in the text, not only at its start as the bridge does: the tools see them after a prefix (the
# function called, the number of a background task).
CONFLICT_FORMS = ("incompatible fusion", "fusion error")
CONFLICTING_TEXT = "conflicting write with another write to the same graph: nothing was written, replay the same write"


def conflicting(text):
    """True if `text` is the refusal of a write that conflicts with another one, in one of GreyCat's two forms."""
    return any(form in text for form in CONFLICT_FORMS)


def plain(text):
    """GreyCat's refusal, preceded by its explanation when it is a conflicting write."""
    return f"{CONFLICTING_TEXT} (GreyCat: {text})" if conflicting(text) else text


class TaskError(Exception):
    """A GreyCat background task ended in error or was cancelled. `said`: GreyCat's message, whole and on its own,
    when the task carries one; the text of the error itself is cut and carries the task number."""

    def __init__(self, text="", said=None):
        super().__init__(text)
        self.said = said


class TaskLost(TaskError):
    """GreyCat lost the task rather than rejecting it: it restarted while the task was running. Nothing the task did
    is written (one task, one transaction). The caller can read where GreyCat stands again and run it again."""


class TaskLate(TimeoutError):
    """The task is still running in GreyCat once the allowed time has passed."""


class Signed(list):
    """The arguments of a call made under the hold of a graph, signed with the mark of the run that holds it. The
    client sends them to GreyCat's signed function (`signed`), which rejects the call when the graph is not held under
    that mark. The mark travels with the arguments: whatever sits between the loader and the client (the test
    doubles) sees the usual name and arguments."""

    def __init__(self, args, mark):
        super().__init__(args)
        self.mark = mark


# The bulk_api functions that a loader calls on a held graph, and the signed function that runs each of them. The
# reads (bulk_progress, load_api::stats) change nothing and are not signed. The hold, the heartbeat and the release
# already carry the mark (bulk_hold, bulk_beat, bulk_release).
HELD_SLICES = ("bulk_terms", "bulk_dictionary", "bulk_values", "bulk_links", "bulk_incoming", "bulk_predicates", "bulk_value_keys",
               "bulk_words", "bulk_objects", "bulk_adopt_terms", "bulk_adopt_values", "bulk_adopt_links", "bulk_adopt_incoming")
HELD_STEPS = ("bulk_stamp", "bulk_reset_words", "bulk_reset_value_keys", "bulk_reset_objects", "bulk_finish", "bulk_words_finish",
              "bulk_objects_finish")
HELD_OTHERS = {"bulk_expect": "bulk_held_expect", "bulk_adopt": "bulk_held_adopt"}
# The head of GreyCat's refusal of a signed call whose run does not hold the graph (bulk_api.gcl, `Bulk::LOST`).
LOST_HEAD = "hold-lost: "


def signable(fn):
    """True for a function that has a signed version in GreyCat."""
    module, _, name = fn.partition("::")
    return module == "bulk_api" and (name in HELD_SLICES or name in HELD_STEPS or name in HELD_OTHERS)


def signed(fn, args):
    """The function and the arguments as they are sent to GreyCat. Signed arguments (`Signed`) go to the signed
    function, with the mark last; the arguments of a function that has no signed version go as they are. A function
    that has one is refused without a mark: GreyCat exposes it only through its signed version."""
    if not signable(fn):
        return fn, list(args)
    mark = getattr(args, "mark", None)
    if mark is None:
        raise ValueError(f"{fn} runs on a held graph: its arguments carry the mark of the launch (common.Signed)")
    name = fn.partition("::")[2]
    if name in HELD_SLICES:
        return "bulk_api::bulk_held_slice", [name, *args, mark]
    if name in HELD_STEPS:
        return "bulk_api::bulk_held_step", [name, *args, mark]
    return f"bulk_api::{HELD_OTHERS[name]}", [*args, mark]


# GreyCat is reached over the Network Group or on the machine itself, over http: never through a proxy. urllib follows
# `http_proxy` and `ALL_PROXY` even towards 127.0.0.1: the account password, then every session, would travel in plain
# text to the proxy of the workstation or the container. This client reads no proxy variable.
DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def urlopen(request, timeout):
    """`urllib.request.urlopen` without a proxy: the only path for calls to GreyCat."""
    return DIRECT.open(request, timeout=timeout)


# GreyCat's refusal as it goes into the text of an error: 2,000 characters at most. The body read from an error
# response is bounded too (1 MiB): a GreyCat refusal fits in a few lines.
SHOWN = 2000
BODY_MAX = 1 << 20
HIDDEN = "[hidden]"
# An authorisation header copied into a response body (`Authorization: …`, `"authorization": "…"`): its value is
# hidden, with its scheme if it has one, whatever it is (Bearer, Basic, Token, Digest, AWS4-HMAC-SHA256…), and the
# whole parameter list that follows (`username="x", response="…"`, `Credential=…, SignedHeaders=a;b, Signature=…`).
# Quotes may be escaped: the mask runs over the whole JSON body, where copied text carries \".
_CREDENTIAL = r"""(?:[\w-]+=(?:\\*"[^"\\]*\\*"|[^\s"',}\\]*)|[^\s"',;}\\]+)"""
AUTHORIZATION = re.compile(r"""(?i)(\b(?:proxy-)?authorization\b(?:\\*["'])?\s*[:=]\s*(?:\\*["'])?)"""
                           rf"""(?:[a-z][\w.-]*\s+)?{_CREDENTIAL}(?:\s*,\s*{_CREDENTIAL})*""")


def _written(secret):
    """The secret as it is, and written as JSON once or twice: text copied into the message of a JSON body."""
    forms, written = [], secret
    for _ in range(3):
        if written:
            forms.append(written)
        written = json.dumps(written)[1:-1] if written else written
    return forms


def hidden(text, secrets=()):
    """`text` without the secrets of the call (the session token, the account password) nor the value of an
    authorisation header. Any text from a GreyCat response goes through here before it goes into an error."""
    for secret in secrets:
        for written in _written(secret):
            text = text.replace(written, HIDDEN)
    return AUTHORIZATION.sub(lambda match: match.group(1) + HIDDEN, text)


def without_cut_secret(text, secrets=()):
    """`text`, a body cut at BODY_MAX, without the start of a secret that the cut would have left at its end: that
    fragment is hidden. The character split in two by the bound (read as U+FFFD) is removed before comparing."""
    text = text.rstrip("�")
    for secret in secrets:
        for written in _written(secret):
            for size in range(len(written) - 1, 0, -1):
                if text.endswith(written[:size]):
                    return text[:-size] + HIDDEN
    return text


def said(error):
    """What GreyCat says in an error response (`HTTPError`), whole and without the server stack: the `message` field
    of its JSON body, or the body as it is. Read once: a response body cannot be read twice, so the text is kept on
    the error (`error.said`) for whoever asks for it later. A response without a body gives the text of the error."""
    known = getattr(error, "said", None)
    if isinstance(known, str):
        return known
    body = _body(error)
    error.said = str(error) if body is None else _message(body)
    return error.said


def _read(error):
    """The body of an error response, read once and bounded to BODY_MAX bytes, and True if it was cut; None for a
    response without a body."""
    try:
        data = error.read(BODY_MAX + 1)
    except Exception:  # noqa: BLE001, a response without a body
        return None, False
    return data[:BODY_MAX].decode("utf-8", "replace"), len(data) > BODY_MAX


def _body(error):
    """The body of an error response, read once and bounded to BODY_MAX bytes; None for a response without a body."""
    return _read(error)[0]


def _message(body):
    """The `message` field of a GreyCat JSON body, or the body as it is."""
    try:
        return str(json.loads(body).get("message") or body)
    except (ValueError, AttributeError):
        return body


def told(error, secrets=()):
    """The HTTP error of a call to GreyCat, rebuilt to carry its refusal: same type, same status, and GreyCat's text
    in its message (cut at SHOWN characters), hence in any output that prints it. Without it, a failure would only say
    "HTTP Error 400". The response body stays readable as GreyCat wrote it (`read()`), and the whole refusal through
    `said`. The secrets of the call and any authorisation header are hidden everywhere."""
    # an error already rebuilt (`login` still hides the password) starts again from the original body and message
    body, cut = getattr(error, "body", None), False
    if body is None:
        body, cut = _read(error)
    body = hidden(body or "", secrets)
    if cut:
        # a secret straddling the bound: its first half does not stay readable
        body = without_cut_secret(body, secrets)
    text = _message(body)
    shown = text if len(text) <= SHOWN else text[:SHOWN] + f" [… {len(text) - SHOWN} characters cut]"
    bare = getattr(error, "bare", error.msg)
    again = urllib.error.HTTPError(error.filename, error.code, f"{bare}: {shown}" if shown else bare, error.hdrs,
                                   io.BytesIO(body.encode()))
    again.said, again.bare, again.body = text, bare, body
    return again


def post(url, data, token=None, timeout=1800, extra=None):
    """POST of an already encoded JSON body; returns the decoded response. A refusal raises an `HTTPError` that
    carries GreyCat's text (`told`), without the token."""
    headers = {"Content-Type": "application/json", **(extra or {})}
    if token:
        headers["Authorization"] = token
    req = urllib.request.Request(url, data=data, method="POST", headers=headers)
    try:
        with urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        raise told(e, (token,)) from None


def passing(error):
    """True for a failure that may clear by itself: GreyCat does not answer (outage, timeout, connection reset,
    truncated response), or whatever sits in front of it answers 5xx. A GreyCat refusal (4xx) is not one."""
    if isinstance(error, urllib.error.HTTPError):
        return error.code >= 500
    # network failures only: a local file error (disk full) is an OSError too, and is not one
    return isinstance(error, (urllib.error.URLError, ConnectionError, TimeoutError, http.client.HTTPException))


# How many seconds a failed read of a task state is retried before stopping.
PATIENCE = number(os.environ, "RETRY_PATIENCE_SECONDS", 900, 0, 86400)
# How many seconds the result of a task GreyCat reports finished is read again while it is not written: GreyCat can
# show the task in "error" a moment before it has written that result. The integration tests give it the same bound
# (`ended`, test_integration_out_of_order_runs.py).
RESULT_WAIT = 60.0


def patient(read, patience=PATIENCE, sleep=time.sleep, clock=time.monotonic, said=None):
    """Runs `read`, a read that changes nothing in GreyCat, and retries it as long as it fails on a failure that may
    clear (`passing`): after 1 s, then 2, 4, up to 60 s between two attempts. The time spent in failed attempts and in
    waits is bounded by `patience` seconds: beyond that, the last error is raised. `said(error, wait)` is called before
    each wait. Never used for a call that writes or starts a task."""
    wait, spent = 1.0, 0.0
    while True:
        began = clock()
        try:
            return read()
        except Exception as e:  # noqa: BLE001, sorted by `passing`
            spent += clock() - began
            if not passing(e) or spent >= patience:
                raise
            if said is not None:
                said(e, wait)
            sleep(wait)
            spent += wait
            wait = min(wait * 2, 60.0)


class GreyCat:
    """A session on a GreyCat, opened with an account and its password."""

    def __init__(self, url, user=ACCOUNT, password=None, log=None):
        self.url = url.rstrip("/")
        self.user = user
        # the log of the replay after a 401 (`_session`): standard error, unless a log is given
        self.log = log or (lambda text: print(text, file=sys.stderr, flush=True))
        self._password = password if password is not None else os.environ["GC_AUTOMATE_PASSWORD"]
        self._door = threading.Lock()
        self.sessions = 0
        self.token = None
        self.login()

    def login(self, stale=None):
        """Opens a session. `stale`: the rejected session; if another one has been opened since (by the loader's
        heartbeat thread), that one is used as it is."""
        with self._door:
            if stale is None or self.token == stale:
                try:
                    self.token = post(f"{self.url}/runtime::Identity::login", json.dumps([self.user, self._password]).encode(), timeout=60)
                except urllib.error.HTTPError as e:
                    # a rejected login never copies the password, as it is or written as JSON
                    raise told(e, (self._password,)) from None
                self.sessions += 1
            return self.token

    def _session(self, send):
        """Runs `send(session)`. A GreyCat session lasts one day by default (GREYCAT_VALIDITY): a longer load would
        otherwise see all its calls rejected (401), the release of the graph included.
        On a 401, a new session is opened and the call is replayed once, and the log records it: GreyCat rejected the
        call at its door, so none of it was done. The replay is not replayed: a second 401 is raised as it is. A
        password that has become wrong stops the tool on the refusal of the new session."""
        token = self.token
        try:
            return send(token)
        except urllib.error.HTTPError as e:
            if e.code != 401:
                raise
        self.log(f"GreyCat rejected the session of account {self.user} (401, session expired): new session, the call is "
                 "replayed once")
        return send(self.login(stale=token))

    def call(self, fn, args=(), timeout=1800):
        """Calls module::function with its arguments; fn includes the module. Signed arguments (`Signed`) go to the
        signed function."""
        fn, args = signed(fn, args)
        body = json.dumps(args).encode()
        return self._session(lambda token: post(f"{self.url}/{fn}", body, token, timeout))

    def _open(self, request, timeout, decode=True):
        def send(token):
            request.add_header("Authorization", token)
            if hasattr(request.data, "seek"):
                request.data.seek(0)  # a streamed file starts again from its beginning when the call is replayed
            try:
                with urlopen(request, timeout=timeout) as resp:
                    return json.loads(resp.read()) if decode else resp.read()
            except urllib.error.HTTPError as e:
                raise told(e, (token,)) from None
        return self._session(send)

    def get(self, path, timeout=60):
        return self._open(urllib.request.Request(f"{self.url}/{path}"), timeout)

    def put_file(self, path, data, timeout=1800, size=None):
        """Uploads a file into the account's folder on GreyCat (PUT /files/<account>/<path>).
        `data` is a byte string, or a file opened in binary mode with its size `size`:
        it is then streamed, without being held in memory.
        Returns its path relative to files/, the one load_api::import_file expects."""
        target = f"{self.user}/{path}"
        headers = {}
        if size is not None:
            headers["Content-Length"] = str(size)
        self._open(urllib.request.Request(f"{self.url}/files/{target}", data=data, method="PUT", headers=headers), timeout, decode=False)
        return target

    def get_file(self, path, timeout=600):
        """The content of a GreyCat file, as bytes. `path` is relative to files/, as put_file returns it."""
        return self._open(urllib.request.Request(f"{self.url}/files/{path}"), timeout, decode=False)

    def delete_file(self, path, timeout=60):
        self._open(urllib.request.Request(f"{self.url}/files/{self.user}/{path}", method="DELETE"), timeout, decode=False)

    def call_task(self, fn, args=(), task_class="large", timeout=7200, poll=5.0, sleep=time.sleep, patience=PATIENCE,
                  clock=time.monotonic):
        """Calls module::function as a background task, on a worker of the requested class, and waits for its result.
        A direct call runs on a worker of the small class, which has the smallest cache.
        Raises TaskError if the task ends in error or is cancelled, TaskLate (a TimeoutError) if it takes too long.
        The task state is read again every `poll` seconds: each read is a call, visible in the task history of the
        Explorer.
        A failed read is retried (`patient`), for `patience` seconds at most: a brief outage does not stop a reload of
        several hours while the task is still running. The task itself is never started again here: its start is sent
        only once.
        Raises TaskLost if GreyCat has lost the task: it no longer knows it, or it ends in error after GreyCat stopped
        answering while it was running (it restarted), or a task in error or cancelled still has no result RESULT_WAIT
        seconds after its end. An ended task whose result is still not written raises the error of its last read
        (`_result`).
        The allowed time is measured on the `clock`, from the start of the task. Counted in reads, `poll` seconds
        each, it would be wrong against a GreyCat that takes 55 s to answer each read: "still running after 7200 s"
        would be reported after a whole day. The waits between two reads still count: the longer of the two is used.
        The task state is read through `load_api::task_states` (permission `load`), not through
        `runtime::Task::tasks`, which requires `api`: `api` would let the automate account give itself a ten-year
        session and a short password. The `automate` role does not have `api`."""
        fn, args = signed(fn, args)
        body = json.dumps(args).encode()
        began = clock()
        task = self._session(lambda token: post(f"{self.url}/{fn}", body, token, 300, {"task": task_class}))
        task_id, waited, missed = task["task_id"], 0.0, []
        while True:
            state = patient(lambda: self.call("load_api::task_states", [[task_id]], 60), patience, sleep,
                            said=lambda e, wait: missed.append(e))[0]
            status = state["status"] if state else "unknown"
            if status in ("ended", "error", "cancelled", "unknown"):
                break
            if max(waited, clock() - began) >= timeout:
                raise TaskLate(f"task {task_id} still {status} after {timeout} s")
            sleep(poll)
            waited += poll
        if status == "unknown":
            raise TaskLost(f"task {task_id} unknown to the server: GreyCat restarted while it was running")
        # once GreyCat went silent while the task ran, a task that did not end is lost whatever its result says: the
        # result is read once, with no wait for it
        result = self._result(task_id, status, 0.0 if missed and status != "ended" else RESULT_WAIT, patience, sleep, clock)
        if status != "ended":
            text = f"task {task_id} {status}: {json.dumps(result, ensure_ascii=False)[:300]}"
            said = result.get("message") if isinstance(result, dict) else None
            if missed or result is None or interrupted(result):
                raise TaskLost(f"{text} (GreyCat stopped answering or restarted while it was running)", said)
            raise TaskError(text, said)
        return result

    def _result(self, task_id, status, bound, patience, sleep, clock):
        """The result of a task GreyCat reports finished (`status`), or None for a task that did not end and has none.
        GreyCat can report a task in "error" before it has written `result.gcb`. A result not written yet is read
        again: a read that answers 404, a body that is not JSON yet (empty), or null for a task that did not end. The
        reads come after 0.1 s, then 0.2, 0.4, up to 5 s between two reads, each wait in the log, for `bound` seconds at
        most (waits counted, or the `clock` if it says more). Beyond that, a task that did not end has no result (cut
        short before it wrote one), and an ended task raises the error of its last read. The null result of an ended
        task is its result: a function that returns nothing."""
        began, waited, wait = clock(), 0.0, 0.1
        while True:
            error = None
            try:
                result = patient(lambda: self.get(f"files/{self.user}/tasks/{task_id}/result.gcb?json"), patience, sleep)
            except urllib.error.HTTPError as e:
                if e.code != 404:
                    raise
                error, missing = e, "404"
            except ValueError as e:
                error, missing = e, "not JSON"
            if error is None:
                if result is not None or status == "ended":
                    return result
                missing = "null"
            if max(waited, clock() - began) >= bound:
                if error is not None and status == "ended":
                    raise error
                return None
            self.log(f"task {task_id} {status}, its result not written yet ({missing}): read again in {wait:g} s")
            sleep(wait)
            waited += wait
            wait = min(wait * 2, 5.0)


def interrupted(result):
    """True for the result of a task that GreyCat cut short itself while stopping, rather than rejected. GreyCat 8.4,
    stopped during a task, finds it in "error" when it comes back, with the stack of where it was and
    no message. A refusal by the code (`throw`) or a runtime error always carries a message."""
    return isinstance(result, dict) and "stack" in result and not result.get("message")


# How many seconds a tool waits for GreyCat: to be ready when a task starts (`wait_ready`), and to come back when it is
# lost during a load (bulk_load.py).
RECOVERY_WAIT = number(os.environ, "RECOVERY_WAIT_SECONDS", 1800, 0, 86400)


class NotReady(Exception):
    """GreyCat did not say it was ready (GET /ready) within the wait allowed."""


def not_ready(error):
    """True for an answer of GET /ready that says GreyCat is not ready yet: 404 (the launcher writes the file once the
    accounts are set up), 5xx, or no answer at all (GreyCat still building or starting)."""
    if isinstance(error, urllib.error.HTTPError):
        return error.code == 404 or error.code >= 500
    return passing(error)


def wait_ready(url, bound=None, sleep=time.sleep, clock=time.monotonic, said=None):
    """Returns once GET <url>/ready answers 2xx: the launcher (deploy/launcher/run.sh) answers so only once every
    account is set up. Before that, GreyCat may accept connections and refuse the login of an account not yet set up.
    A task that starts with GreyCat (the automation application, deployed with it) waits here: after 1 s, then 2, 4, up
    to 30 s between two attempts, `bound` seconds at most (RECOVERY_WAIT_SECONDS), then `NotReady`. `said(error)` is
    called on the first answer that is not ready. Another answer (401, 403) is raised at once."""
    bound = RECOVERY_WAIT if bound is None else bound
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
                raise NotReady(f"GreyCat is not ready after {bound:.0f} s (RECOVERY_WAIT_SECONDS): GET /ready last "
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
        f"GreyCat is not ready yet ({type(error).__name__}: {error}): waiting for GET /ready, {RECOVERY_WAIT:.0f} s at "
        "most (RECOVERY_WAIT_SECONDS)", flush=True))
    return GreyCat(url)


def forget_file(gc, remote, say=print):
    """Deletes a file uploaded to GreyCat, once read. A failure stops nothing (the work is done, and the next upload
    under that name overwrites it) but it is reported: a file left behind takes up space in GreyCat."""
    try:
        gc.delete_file(remote)
    except OSError as e:
        say(f"WARNING: file uploaded to GreyCat not deleted: {remote}: {type(e).__name__}: {e}")


def missing_in_cellar(error):
    """True if the error only says that the object requested from the Cellar does not exist (404, NoSuchKey)."""
    code = str(((getattr(error, "response", None) or {}).get("Error") or {}).get("Code", ""))
    return code in ("404", "NoSuchKey", "NotFound")


class Answer(Exception):
    """A GreyCat answer that lacks a field it always carries, or carries it with the wrong type."""


KINDS = {int: "an integer", bool: "a boolean", list: "a list", str: "a string"}
# The load_api::stats fields that the tools read (`GraphStats`, load_api.gcl: every answer carries them). A missing
# graph gives null, which `fields` rejects too.
GRAPH_STATS = {"resources": int, "triples": int, "values": int, "links": int, "pending": int, "tidied": int,
               "predicates_indexed": bool, "values_indexed": bool, "words_indexed": bool, "objects_indexed": bool, "edited": bool,
               "closed": int}


def fields(answer, kinds, call, fail=Answer):
    """Checks a GreyCat answer before anything reads it: an object that carries each field of `kinds` (name: int,
    bool, list or str), with that type. Returns the answer, which is then read with `answer[field]`.

    Fail fast, never `.get(field, 0)`. A missing field means an abnormal answer (a GreyCat of another version,
    something other than the expected result), and a 0 would hide it: a pass would start again from its first line, a
    counter would look right. `fail`: the tool's exception, which knows how to print it on one line."""
    if not isinstance(answer, dict):
        raise fail(f"{call} returned {answer!r:.200} instead of its fields: check that the graph exists, and that GreyCat "
                   "and this tool are the same version")
    for name, kind in kinds.items():
        if name not in answer:
            raise fail(f"field {name} missing from the answer of {call}: check that the deployed GreyCat and this tool are "
                       "the same version (every up-to-date version returns this field)")
        value = answer[name]
        # a boolean is also an integer to Python: it does not stand in for one
        if not isinstance(value, kind) or (kind is not bool and isinstance(value, bool)):
            raise fail(f"field {name} of the answer of {call}: expected {KINDS[kind]}, got {value!r:.100}: check that "
                       "the deployed GreyCat and this tool are the same version")
    return answer


def if_present(read):
    """Reads a Cellar object that may be missing (first run): returns what `read()` returns, or None if it is missing.

    Fail fast: an error mistaken for "file missing" (key rejected, Cellar unreachable, disk full) would make the
    loader start again from scratch without any warning, and the conversion would forget its manifest. Only absence is
    tolerated; any other error is raised."""
    try:
        return read()
    except Exception as e:  # noqa: BLE001, sorted by `missing_in_cellar`, the others are raised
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
        # the Cellar sometimes answers "503 Service Unavailable" for a short while: boto3 retries by itself
        config=Config(request_checksum_calculation="when_required",
                      response_checksum_validation="when_required",
                      retries={"max_attempts": 10, "mode": "adaptive"}))


@contextlib.contextmanager
def local_copy(s3, key, bucket=None):
    """Copies a Cellar file to the local disk of the automation application, for as long as it is read.
    A streamed read that lasts several minutes is cut by the Cellar (IncompleteReadError): the file is therefore
    downloaded first, with boto3's retries. The copy is deleted afterwards."""
    with tempfile.NamedTemporaryFile(suffix="-" + key.rsplit("/", 1)[-1]) as tmp:
        s3.download_file(bucket or required("CELLAR_BUCKET"), key, tmp.name)
        yield tmp.name


def open_local(path, key):
    """Opens the local copy as a binary stream, decompressed according to the name of the original file."""
    if key.endswith(".gz"):
        return gzip.open(path, "rb")
    if key.endswith(".bz2"):
        import bz2
        return bz2.open(path, "rb")
    return open(path, "rb")


def work_dir(env=None):
    """The tools' working folder, as an absolute path: WORK_DIR, otherwise `work` in the current folder. The one
    declaration of its default, for every tool."""
    env = os.environ if env is None else env
    return Path(env.get("WORK_DIR", "work")).resolve()


def district_size(env=None):
    """The number of resources per district of a graph to create (DISTRICT_SIZE), a whole number from 1 to a billion.
    None when it is not set: the engine's default then applies. The one declaration of its bounds, for every tool."""
    env = os.environ if env is None else env
    return number(env, "DISTRICT_SIZE", None, 1, 1_000_000_000, whole=True)


# The longest line read from a source file, in MiB (LINE_MAX_MIB, 16 by default): more than the largest literal that
# GreyCat stores. A longer line is rejected without being held in memory.
LINE_MAX = number(os.environ, "LINE_MAX_MIB", 16, 1, 4096, whole=True) << 20


class Rejects:
    """The lines that `text_lines` rejected: too long, or not UTF-8."""

    def __init__(self):
        self.too_long = 0
        self.misencoded = 0

    def __bool__(self):
        return bool(self.too_long or self.misencoded)

    def __str__(self):
        return f"{self.too_long} line(s) longer than {LINE_MAX >> 20} MiB (LINE_MAX_MIB), {self.misencoded} line(s) that are not UTF-8"


def _line(raw, longest, rejects):
    if len(raw) > longest:
        rejects.too_long += 1
        return None
    try:
        return raw.rstrip(b"\r").decode("utf-8")
    except UnicodeDecodeError:
        rejects.misencoded += 1
        return None


def text_lines(stream, chunk=1 << 20, longest=None, rejects=None):
    """Text lines of a binary stream (an object with read), without their line endings.

    An endless line, copied whole at every block read, would cost quadratic time (3.3 GB for a 256 KB gzip bomb). A
    line is therefore kept in pieces, and rejected as soon as it exceeds `longest` bytes (LINE_MAX by default): the
    rest is skipped up to the end of the line, without being kept. A badly encoded line is rejected on its own. The
    rejects are counted in `rejects`."""
    longest = LINE_MAX if longest is None else longest
    rejects = Rejects() if rejects is None else rejects
    pending, size, skipping = [], 0, False
    while True:
        data = stream.read(chunk)
        if not data:
            break
        parts = data.split(b"\n")
        last = parts.pop()
        for i, part in enumerate(parts):
            if i == 0 and skipping:
                # the end of a line already rejected
                skipping = False
                continue
            if i == 0 and pending:
                pending.append(part)
                part = b"".join(pending)
                pending, size = [], 0
            line = _line(part, longest, rejects)
            if line is not None:
                yield line
        if skipping:
            continue
        pending.append(last)
        size += len(last)
        if size > longest:
            rejects.too_long += 1
            pending, size, skipping = [], 0, True
    rest = b"".join(pending)
    if rest and not skipping:
        line = _line(rest, longest, rejects)
        if line is not None:
            yield line
