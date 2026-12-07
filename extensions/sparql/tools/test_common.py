import pytest
import urllib.error
import gzip
import io
import os

import common


def test_text_lines_handles_chunks_crlf_and_missing_final_newline():
    data = "a\nbé\r\n\nlast".encode()
    for chunk in (1, 2, 3, 100):
        assert list(common.text_lines(io.BytesIO(data), chunk)) == ["a", "bé", "", "last"]
    assert list(common.text_lines(io.BytesIO(b""))) == []


class FakeS3:
    def __init__(self, objects):
        self.objects = objects

    def download_file(self, bucket, key, path):
        with open(path, "wb") as f:
            f.write(self.objects[key])


def test_local_copy_is_read_decompressed_then_removed():
    import bz2
    import os
    s3 = FakeS3({"d/a.nt": b"x\ny\n", "d/a.nt.gz": gzip.compress(b"x\ny\n"), "d/a.ttl.bz2": bz2.compress(b"x\ny\n")})
    for key in s3.objects:
        with common.local_copy(s3, key) as path:
            with common.open_local(path, key) as src:
                assert list(common.text_lines(src)) == ["x", "y"]
        assert not os.path.exists(path)


def test_results_prefix():
    assert common.results_prefix("greycat-x", "") == "results/greycat-x"
    assert common.results_prefix("greycat-x", "graph-model") == "results/greycat-x/graph-model"


class FakeGreyCat(common.GreyCat):
    """A fake GreyCat: `states` gives the successive states of the task."""

    def __init__(self, states, result):
        self.url, self.user, self.token = "http://gc", "automate", "t"
        self.states, self.result, self.polled = list(states), result, 0

    def call(self, fn, args=(), timeout=1800):
        assert fn == "load_api::task_states" and args == [[7]]
        self.polled += 1
        state = self.states.pop(0)
        return [None if state is None else {"task_id": 7, "status": state}]

    def get(self, path, timeout=60):
        assert path == "files/automate/tasks/7/result.gcb?json"
        return self.result


def start(monkeypatch, sent):
    def post(url, data, token=None, timeout=1800, extra=None):
        sent.append((url, extra))
        return {"task_id": 7, "status": "waiting"}

    monkeypatch.setattr(common, "post", post)


def test_call_task_waits_for_the_end_and_returns_the_result(monkeypatch):
    sent = []
    start(monkeypatch, sent)
    gc = FakeGreyCat(["waiting", "running", "committing", "ended"], {"added": 3})
    assert gc.call_task("load_api::ingest", ["g", []], "large", sleep=lambda s: None) == {"added": 3}
    assert sent == [("http://gc/load_api::ingest", {"task": "large"})] and gc.polled == 4


def test_call_task_raises_on_error_unknown_task_and_timeout(monkeypatch):
    start(monkeypatch, [])
    with pytest.raises(common.TaskError, match="boom"):
        FakeGreyCat(["running", "error"], {"message": "boom"}).call_task("f", sleep=lambda s: None)
    with pytest.raises(common.TaskError, match="unknown"):
        FakeGreyCat([None], {}).call_task("f", sleep=lambda s: None)
    with pytest.raises(TimeoutError):
        FakeGreyCat(["running"] * 5, {}).call_task("f", timeout=2, poll=1, sleep=lambda s: None)


def test_the_cellar_client_retries_by_itself(monkeypatch):
    """The Cellar sometimes answers 503 for a short while: the client retries by itself, with no code from the repository."""
    for name in ("CELLAR_ADDON_HOST", "CELLAR_ADDON_KEY_ID", "CELLAR_ADDON_KEY_SECRET"):
        monkeypatch.setenv(name, "x")
    retries = common.s3_client().meta.config.retries
    assert retries["mode"] == "adaptive" and retries["total_max_attempts"] == 11


def test_the_cellar_bucket_is_a_required_setting(monkeypatch):
    monkeypatch.setenv("CELLAR_BUCKET", "my-bucket")
    assert common.BUCKET == "my-bucket"
    for missing in ("", "  "):
        monkeypatch.setenv("CELLAR_BUCKET", missing)
        with pytest.raises(SystemExit, match="CELLAR_BUCKET is required"):
            common.BUCKET
    monkeypatch.delenv("CELLAR_BUCKET")
    with pytest.raises(SystemExit, match="CELLAR_BUCKET is required"):
        common.BUCKET
    with pytest.raises(SystemExit, match="CELLAR_BUCKET is required"):
        with common.local_copy(FakeS3({"a": b""}), "a"):
            pass


def test_an_endless_line_is_rejected_without_being_held_in_memory():
    """An endless line in a compressed file is not copied again at every block read (quadratic time, 3.3 GB for
    256 KB compressed). It is rejected at the ceiling, and the following lines are read."""
    import resource
    import time
    bomb = io.BytesIO()
    with gzip.GzipFile(fileobj=bomb, mode="wb", compresslevel=9) as f:
        f.write(b"before\n")
        block = b"a" * (1 << 20)
        for _ in range(64):
            f.write(block)
        f.write(b"\nafter\n")
    assert len(bomb.getvalue()) < 100_000
    bomb.seek(0)
    rejects = common.Rejects()
    before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    t = time.time()
    with gzip.GzipFile(fileobj=bomb, mode="rb") as src:
        lines = list(common.text_lines(src, longest=16 << 20, rejects=rejects))
    assert lines == ["before", "after"]
    assert (rejects.too_long, rejects.misencoded) == (1, 0)
    assert time.time() - t < 10
    # the rejected line was never held whole: less than 64 MiB more at the peak (ru_maxrss is in bytes on macOS and
    # in kibibytes on Linux: the bound holds for both)
    assert resource.getrusage(resource.RUSAGE_SELF).ru_maxrss - before < 64 << 20


def test_a_line_that_is_not_utf8_is_rejected_alone():
    """An invalid byte does not stop the loader: only its line is rejected, and counted."""
    data = b"<e:a> <e:p> \"1\" .\n<e:b> <e:p> \"\xff\" .\r\n<e:c> <e:p> \"3\" ."
    for chunk in (1, 3, 1 << 20):
        rejects = common.Rejects()
        assert list(common.text_lines(io.BytesIO(data), chunk, rejects=rejects)) == ['<e:a> <e:p> "1" .', '<e:c> <e:p> "3" .']
        assert (rejects.too_long, rejects.misencoded) == (0, 1)
        assert "1 line(s) that are not UTF-8" in str(rejects)


def test_the_ceiling_holds_whatever_the_block_size():
    data = b"short\n" + b"x" * 50 + b"\nend\n" + b"y" * 11
    for chunk in (1, 2, 7, 10, 1000):
        rejects = common.Rejects()
        assert list(common.text_lines(io.BytesIO(data), chunk, longest=10, rejects=rejects)) == ["short", "end"]
        assert rejects.too_long == 2
    # a line exactly at the ceiling passes
    assert list(common.text_lines(io.BytesIO(b"x" * 10 + b"\n"), 3, longest=10)) == ["x" * 10]


def test_the_ceiling_is_a_setting_with_a_large_default():
    assert common.LINE_MAX == 16 << 20


# Fail fast: a setting with a list of values, and a Cellar log that is missing or cannot be read.

def test_a_setting_with_a_list_of_values_stops_on_an_unknown_one():
    """An unknown TASK_CLASS (here "big") stops the tool, naming the class: GreyCat would otherwise receive it as it is,
    and the loader would start without saying that the class does not exist."""
    allowed = ("small", "medium", "large")
    assert common.choice({}, "TASK_CLASS", "large", allowed) == "large"
    assert common.choice({"TASK_CLASS": ""}, "TASK_CLASS", "", ("", *allowed)) == ""
    assert common.choice({"TASK_CLASS": " medium "}, "TASK_CLASS", "large", allowed) == "medium"
    for wrong in ("big", "Large", "large,small"):
        try:
            common.choice({"TASK_CLASS": wrong}, "TASK_CLASS", "large", allowed)
        except SystemExit as e:
            assert "TASK_CLASS" in str(e) and "small, medium, large" in str(e)
        else:
            raise AssertionError(f"TASK_CLASS={wrong} accepted")


class _Refused(Exception):
    """A Cellar error as botocore gives it: a code in `response`."""

    def __init__(self, code):
        super().__init__(f"Cellar: {code}")
        self.response = {"Error": {"Code": code}}


def test_a_missing_cellar_object_is_none_and_any_other_error_stops():
    """Fail fast: only absence is tolerated. Any other Cellar read error stops the tool: taken for "file missing", a
    rejected key or an unreachable Cellar would make the loader start again from scratch without any warning."""
    def failing(error):
        def read():
            raise error
        return read
    assert common.if_present(lambda: "read") == "read"
    for code in ("404", "NoSuchKey", "NotFound"):
        assert common.if_present(failing(_Refused(code))) is None
    for error in (_Refused("AccessDenied"), _Refused("403"), ConnectionError("Cellar unreachable"), OSError("disk full")):
        with pytest.raises(type(error)):
            common.if_present(failing(error))


def test_an_uploaded_file_that_cannot_be_deleted_is_reported():
    """Fail fast: a failed deletion of a file uploaded to GreyCat is reported."""
    class Gc:
        def delete_file(self, remote):
            raise OSError("GreyCat unreachable")
    said = []
    common.forget_file(Gc(), "import/x.nt", said.append)
    assert said == ["WARNING: file uploaded to GreyCat not deleted: import/x.nt: OSError: GreyCat unreachable"]


def test_fields_requires_every_field_of_an_answer_with_its_type():
    """Fail fast: a GreyCat answer is checked before it is read, field by field, instead of a `.get` that returns 0
    for a missing field. The message names the field, the call, and what to check."""
    kinds = {"terms": int, "finished": bool, "counted": list}
    whole = {"terms": 3, "finished": False, "counted": ["values"], "more": "kept"}
    assert common.fields(whole, kinds, "bulk_api::bulk_progress") is whole
    with pytest.raises(common.Answer, match="field finished missing from the answer of bulk_api::bulk_progress: check that "
                                            "the deployed GreyCat and this tool are the same version"):
        common.fields({"terms": 3, "counted": []}, kinds, "bulk_api::bulk_progress")
    # a wrong type: a string, a null, a boolean for an integer (Python treats a boolean as an integer)
    for name, wrong in (("terms", "3"), ("terms", None), ("terms", True), ("finished", 0), ("counted", "values")):
        with pytest.raises(common.Answer, match=f"field {name} of the answer of bulk_api::bulk_progress: expected .*, got"):
            common.fields({**whole, name: wrong}, kinds, "bulk_api::bulk_progress")
    # not an object: a missing graph (null), an error returned instead
    for answer in (None, True, ["x"]):
        with pytest.raises(common.Answer, match="load_api::stats returned .* instead of its fields: check that the graph exists"):
            common.fields(answer, kinds, "load_api::stats")
    # the tool's exception, which knows how to print it on one line
    with pytest.raises(KeyError):
        common.fields({}, kinds, "f", KeyError)


TIDY = '[load_api::tidy] "incompatible fusion, field=graph::Graph::tidy_turn"'
# a session token the size of a real one: it is hidden wherever it would appear in a refusal
SESSION = "session-0123456789abcdef"


def refusing(monkeypatch, code, body, seen=None):
    """GreyCat answers `code` with `body` to every call. `seen` receives the headers of each request."""
    import urllib.error

    def urlopen(request, timeout):
        if seen is not None:
            seen.append(dict(request.header_items()))
        raise urllib.error.HTTPError(request.full_url, code, "Bad Request", {}, io.BytesIO(body.encode()))

    monkeypatch.setattr(common, "urlopen", urlopen)


def test_a_greycat_refusal_carries_its_text_in_the_error(monkeypatch):
    """Fail fast: an HTTP error from a call to GreyCat carries GreyCat's text, not only "HTTP Error 400: Bad Request".
    The text goes into the error, of the same type and status, without its stack; the whole refusal stays readable
    through `said`."""
    import json
    import urllib.error
    body = json.dumps({"message": TIDY, "stack": ["load_api.gcl:12"]}, separators=(",", ":"))
    refusing(monkeypatch, 400, body)
    with pytest.raises(urllib.error.HTTPError) as caught:
        common.post("http://gc/load_api::tidy", b"[]", SESSION)
    assert caught.value.code == 400
    assert str(caught.value) == f"HTTP Error 400: Bad Request: {TIDY}"
    assert common.said(caught.value) == TIDY and common.conflicting(common.said(caught.value))
    # GreyCat's two forms only, not the word alone in a quoted name or value
    assert common.conflicting("fusion error, concurrent modification of the same key in core::nodeIndex")
    assert common.conflicting("incompatible fusion, pending_count")
    assert not common.conflicting("graph <urn:fusion> does not exist")
    assert not common.conflicting('parse: unexpected "fusion" at 1:8')
    # the body stays readable as GreyCat wrote it, for a caller that reads it itself
    assert caught.value.read().decode() == body
    # the same through the other paths of the tools: a session call, a file read
    refusing(monkeypatch, 400, "not JSON")
    gc = FakeGreyCat([], None)
    gc.token = SESSION
    for send in (lambda: common.GreyCat.call(gc, "load_api::stats", ["g"]), lambda: gc.get_file("automate/x")):
        with pytest.raises(urllib.error.HTTPError, match="HTTP Error 400: Bad Request: not JSON$"):
            send()


def test_a_long_refusal_is_cut_in_the_error_and_whole_for_the_callers(monkeypatch):
    import urllib.error
    long = "x" * 5000 + " end"
    refusing(monkeypatch, 400, long)
    with pytest.raises(urllib.error.HTTPError) as caught:
        common.post("http://gc/f", b"[]", SESSION)
    text = str(caught.value)
    assert text.startswith("HTTP Error 400: Bad Request: " + "x" * common.SHOWN + " [… 3004 characters cut]")
    assert len(text) < common.SHOWN + 100 and "end" not in text
    assert common.said(caught.value) == long


def test_a_refusal_never_carries_a_token_a_password_or_an_authorisation_header(monkeypatch):
    """GreyCat's text goes into the test logs: the session token, the account password and any authorisation header
    it would copy are hidden in it, in the message as in the whole refusal."""
    import json
    import urllib.error
    token, password = "session-token-1234", 'pass"wo\\rd-5678'
    echoed = (f"request rejected, Authorization: Bearer {token} ; authorization={token}x ; "
              f'{{"Authorization": "Basic YWJjOmRlZg=="}} ; got {token} and {json.dumps(password)}')
    seen = []
    refusing(monkeypatch, 401, json.dumps({"message": echoed}), seen)
    with pytest.raises(urllib.error.HTTPError) as caught:
        common.post("http://gc/f", b"[]", token)
    assert seen[0]["Authorization"] == token  # the token did go out in the request
    with pytest.raises(urllib.error.HTTPError) as logged:
        common.GreyCat("http://gc", password=password)
    refusing(monkeypatch, 403, json.dumps({"message": echoed}))  # a 401 would open a new session
    gc = FakeGreyCat([], None)
    gc.token = token
    with pytest.raises(urllib.error.HTTPError) as read:
        gc.get_file("automate/x")
    # each call hides the secrets it sends: the session token, or the password for the login
    for error, sent in ((caught.value, token), (logged.value, "rd-5678"), (read.value, token)):
        for text in (str(error), common.said(error), error.read().decode()):
            for secret in (sent, "YWJjOmRlZg", "Bearer", "Basic"):
                assert secret not in text, text
    assert str(logged.value).endswith(f"got {token} and \"[hidden]\"")
    assert common.said(caught.value).startswith("request rejected, Authorization: [hidden] ; authorization=[hidden] ; ")
    assert common.hidden("no secret here", ("t0k3n",)) == "no secret here"


def test_an_authorisation_header_of_any_scheme_is_hidden_whole():
    """An authorisation header of any scheme is hidden, not only Bearer and Basic: Token, Digest, AWS4-HMAC-SHA256 and
    the others. The whole value, parameters included, is hidden, in a JSON body too."""
    import json
    cases = ["Authorization: Token s3cr3t-value",
             'Authorization: Digest username="u", realm="r", nonce="n0nc3", response="s3cr3t-value"',
             "Authorization: AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/20260101/eu/s3/aws4_request, "
             "SignedHeaders=host;x-amz-date, Signature=s3cr3t-value",
             "Proxy-Authorization: Negotiate s3cr3t-value"]
    for text in cases:
        for form in (text, json.dumps({"message": text})):
            masked = common.hidden(form)
            assert "s3cr3t" not in masked and "AKIDEXAMPLE" not in masked and "n0nc3" not in masked, masked
            assert "[hidden]" in masked, masked
    # the text after the header stays readable
    assert common.hidden("Authorization: Token abc ; rest") == "Authorization: [hidden] ; rest"


def test_a_secret_cut_by_the_body_bound_is_not_left_half_readable(monkeypatch):
    """The body of a refusal is read up to BODY_MAX: a token straddling the bound would leave its first half in the
    refusal. The fragment left by the cut is hidden; a body that is not cut stays as it is."""
    import urllib.error
    token = "t" * 20 + "0123456789abcdef" * 4
    body = "x" * (common.BODY_MAX - 32) + token + " end"
    refusing(monkeypatch, 403, body)
    with pytest.raises(urllib.error.HTTPError) as caught:
        common.post("http://gc/f", b"[]", token)
    for text in (str(caught.value), common.said(caught.value), caught.value.read().decode()):
        assert token[:8] not in text, text[-80:]
    assert common.said(caught.value).endswith("x[hidden]")
    # an accented character split in two by the bound does not hide the fragment before it
    accented = "é" * 40
    assert common.without_cut_secret("start " + accented[:10] + "�", (accented,)) == "start [hidden]"
    # an ending that starts no secret stays; a single character that starts one is hidden (deliberate caution)
    assert common.without_cut_secret("start without secret.", ("t0k3n",)) == "start without secret."
    assert common.without_cut_secret("start without secret", ("t0k3n",)) == "start without secre[hidden]"


def test_the_bulk_loader_replays_a_conflicting_write_and_stops_on_any_other_refusal(monkeypatch):
    """The "incompatible fusion" refusal, returned by `post` with its text, is still recognised by
    `bulk_load.retry_on_conflict`, which replays the call. Any other refusal stops the loader, and its stop line carries
    GreyCat's text."""
    import bulk_load
    refusing(monkeypatch, 400, TIDY)
    calls = []

    def call():
        calls.append(1)
        if len(calls) == 1:
            return common.post("http://gc/load_api::tidy", b"[]", SESSION)
        return "done"

    assert bulk_load.retry_on_conflict(call, wait=lambda attempt: None) == "done" and len(calls) == 2
    refusing(monkeypatch, 400, '{"message": "unknown graph: g"}')
    with pytest.raises(bulk_load.Stop, match="GreyCat refused a call \\(status 400\\): unknown graph: g"):
        bulk_load.retry_on_conflict(lambda: common.post("http://gc/f", b"[]", SESSION), wait=lambda attempt: None)
    said = []
    assert bulk_load.cli(run=lambda: common.post("http://gc/f", b"[]", SESSION), out=said.append) == 1
    assert said == ["STOPPED: GreyCat refused a call (status 400): unknown graph: g"]


def test_the_working_folder_and_the_district_size_are_declared_once(tmp_path, monkeypatch):
    """WORK_DIR and its default (`work`), and DISTRICT_SIZE and its bounds, are declared once each, in common.py, and
    read by every tool."""
    monkeypatch.chdir(tmp_path)
    assert common.work_dir({}) == (tmp_path / "work").resolve()
    assert common.work_dir({"WORK_DIR": str(tmp_path / "elsewhere")}) == (tmp_path / "elsewhere").resolve()
    assert common.district_size({}) is None
    assert common.district_size({"DISTRICT_SIZE": "4096"}) == 4096
    for wrong in ("0", "1000000001", "1.5", "many"):
        with pytest.raises(SystemExit):
            common.district_size({"DISTRICT_SIZE": wrong})
    here = os.path.dirname(os.path.abspath(__file__))
    tools = {name: open(os.path.join(here, name)).read() for name in ("bulk_sort.py", "bulk_load.py", "load_triples.py")}
    for name, text in tools.items():
        assert '"WORK_DIR"' not in text and '"DISTRICT_SIZE"' not in text, name


# --- the wait for GreyCat to be ready (GET /ready) -------------------------------------------------------------------

class Ready:
    """A local server whose GET /ready answers with the next status of `statuses`, then 200, and counts the calls.
    `start()` opens it later: before, its port refuses connections."""

    def __init__(self, statuses=()):
        import http.server
        import socket
        import threading
        self.statuses, self.calls = list(statuses), []
        owner = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                owner.calls.append(self.path)
                status = owner.statuses.pop(0) if owner.statuses else 200
                self.send_response(status)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.handler, self.server, self.thread, self.threading = Handler, None, None, threading

    def start(self):
        import http.server
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", self.port), self.handler)
        self.thread = self.threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def stop(self):
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()


class Clock:
    """A clock that moves only when the code sleeps; `on_sleep(n)` runs at the n-th sleep."""

    def __init__(self, on_sleep=None):
        self.now, self.slept, self.on_sleep = 0.0, [], on_sleep or (lambda n: None)

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds
        self.on_sleep(len(self.slept))


def test_the_wait_ends_once_ready_answers_after_refused_connections():
    """GreyCat still building: its port refuses connections. The wait goes on until GET /ready answers 200."""
    ready = Ready()
    time_ = Clock(on_sleep=lambda n: ready.start() if n == 3 else None)
    said = []
    try:
        common.wait_ready(ready.url, bound=60, sleep=time_.sleep, clock=time_.clock, said=said.append)
    finally:
        ready.stop()
    assert time_.slept == [1.0, 2.0, 4.0] and ready.calls == ["/ready"]
    assert len(said) == 1 and common.not_ready(said[0])


def test_the_wait_goes_on_while_ready_answers_404_then_ends_at_200():
    """GreyCat answers, but the launcher has not set up the accounts: 404 until it writes webroot/ready."""
    ready = Ready([404, 404, 503])
    ready.start()
    time_ = Clock()
    try:
        common.wait_ready(ready.url, bound=60, sleep=time_.sleep, clock=time_.clock)
    finally:
        ready.stop()
    assert ready.calls == ["/ready"] * 4 and time_.slept == [1.0, 2.0, 4.0]


def test_the_wait_is_bounded_and_says_why_it_stops():
    ready = Ready([404] * 100)
    ready.start()
    time_ = Clock()
    try:
        with pytest.raises(common.NotReady, match=r"not ready after 5 s \(RECOVERY_WAIT_SECONDS\).*404"):
            common.wait_ready(ready.url, bound=5, sleep=time_.sleep, clock=time_.clock)
    finally:
        ready.stop()
    # 1 + 2 + 2: the last wait is cut at the bound, never beyond it
    assert time_.slept == [1.0, 2.0, 2.0] and time_.now == 5.0


def test_another_answer_of_ready_stops_at_once():
    """A 403 is not a GreyCat that is starting: waiting would only delay the error."""
    ready = Ready([403])
    ready.start()
    time_ = Clock()
    try:
        with pytest.raises(urllib.error.HTTPError) as caught:
            common.wait_ready(ready.url, bound=60, sleep=time_.sleep, clock=time_.clock)
    finally:
        ready.stop()
    assert caught.value.code == 403 and time_.slept == []


def test_a_task_opens_its_session_only_once_greycat_is_ready(monkeypatch):
    """The automation application starts with GreyCat: its first login waits for GreyCat to say it is ready, not only
    to accept connections, otherwise it would be refused (400, login rejected) before the launcher sets up the accounts."""
    ready = Ready([404])
    ready.start()
    opened, time_ = [], Clock()
    monkeypatch.setenv("TARGET_URL", ready.url)
    monkeypatch.setattr(common, "GreyCat", lambda url: opened.append((url, list(ready.calls))) or "session")
    try:
        assert common.target(sleep=time_.sleep, clock=time_.clock) == "session"
    finally:
        ready.stop()
    assert opened == [(ready.url, ["/ready", "/ready"])]
