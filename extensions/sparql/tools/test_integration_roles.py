"""The rights of each GreyCat role of the project, on a real GreyCat started by `run.sh`.

The bridge's `writer` role lacks `api`, the default permission of any function exposed without `@permission`. With
it, a stolen session could block GreyCat for two minutes (`diagnostic::wait`), change its own password, drop a held
graph, or create a graph with an inexact key. Revoking a token is reserved for administration, and the refusal says
how to obtain the right.

The `automate` role lacks `api` too: it therefore has neither `runtime::Identity::token` on itself (a ten-year session
that survives a password change and a restart) nor `set_password` (a one-character password). Its tools go through the
project's functions. The bridge accounts cannot upload without limit into `files/`: an upload outside
`files/automate/` is deleted.

Every exposed function of the project is called by every role, with wrong arguments: GreyCat refuses a role without
the permission (403) before reading the arguments; a role that has the permission gets the arguments refused (400),
and nothing runs. Functions without arguments are called for real: they only read, or compact.

Requirements: GreyCat in ../server/bin, on a free port; otherwise these tests are skipped.

Role, account and permission names (`reader`, `writer`, `automate`, `viewer`, `full_admin`, `load`,
`revoke`, `maintenance`) and the GCL functions `diagnostic::wait` and `diagnostic::compact` keep the names the
project gives them.
"""
import base64
import contextlib
import json
import pathlib
import re
import subprocess
import time
import urllib.error
import urllib.request

import pytest

import common
from test_integration_loading import SERVER, running_greycat

# the automate password is the one `running_greycat` gives every test server
PASSWORD = {role: f"{role}-local-test-password-over-32-chars" for role in ("reader", "writer", "admin")} | {"automate": "local-test-password-over-32-chars"}
ADMINISTRATOR, ADMINISTRATOR_PASSWORD = "test-administrator", "administrator-local-longer-than-32-chars"


def exposed():
    """Every exposed function of the project and its declared permission: {module::name: (permission, argument count)}."""
    found = {}
    for path in sorted((SERVER / "src").rglob("*.gcl")):
        if path.name.endswith("_test.gcl"):
            continue
        lines = path.read_text().splitlines()
        for at, line in enumerate(lines):
            if line.strip() != "@expose":
                continue
            permission = "api"
            for following in lines[at + 1:]:
                declared = re.match(r'\s*@permission\("([^"]+)"\)', following)
                if declared:
                    permission = declared.group(1)
                head = re.match(r"\s*(?:static )?fn (\w+)\(([^)]*)\)", following)
                if head:
                    found[f"{path.stem}::{head.group(1)}"] = (permission, len([a for a in head.group(2).split(",") if a.strip()]))
                    break
    return found


def roles():
    text = (SERVER / "project.gcl").read_text()
    return {name: set(re.findall(r'"([^"]+)"', rest)) for name, rest in re.findall(r'@role\("([^"]+)",([^)]*)\)', text)}


# each test server's folder, by port: `as_root` reads the root token of `gcdata` there
HOMES = {}


def as_root(port, fn, *args):
    """Calls a function with the root token, as run.sh does, from the test server's folder (`HOMES`, which holds its
    `gcdata`). Throwaway arguments, for a test GreyCat."""
    done = subprocess.run([str(SERVER / "bin" / "greycat"), "call", fn, *args], cwd=HOMES[port], env={"PATH": "/usr/bin:/bin", "GREYCAT_PORT": port},
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return done.stdout


def send(url, path, method, data=None, session=None):
    """The status of a request on /files."""
    request = urllib.request.Request(f"{url}/{path}", data=data, method=method, headers={"Authorization": session} if session else {})
    try:
        with urllib.request.urlopen(request, timeout=60) as answer:
            answer.read()
            return answer.status
    except urllib.error.HTTPError as refused:
        return refused.code


def post(url, fn, args, session=None, task=None):
    """(status, body) of a call to GreyCat; `task` runs the call as a background task of that class (`task` header)."""
    headers = {"Authorization": session} if session else {}
    if task:
        headers["task"] = task
    request = urllib.request.Request(f"{url}/{fn}", data=json.dumps(args).encode(), headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=60) as answer:
            return answer.status, answer.read().decode(errors="replace")
    except urllib.error.HTTPError as refused:
        return refused.code, refused.read().decode(errors="replace")


@pytest.fixture(scope="module")
def sessions(tmp_path_factory):
    """The module's GreyCat, with the run.sh accounts, and one session per project role."""
    extra = {"GC_AUTOMATE_PASSWORD": PASSWORD["automate"], "GC_READER_PASSWORD": PASSWORD["reader"],
             "GC_WRITER_PASSWORD": PASSWORD["writer"], "GC_ADMIN_PASSWORD": PASSWORD["admin"]}
    for greycat in running_greycat(tmp_path_factory, extra=extra):
        port = greycat.url.rsplit(":", 1)[1]
        HOMES[port] = greycat.home
        # the admin account has the viewer role (GC_ADMIN_ROLE default); the administrator is created separately
        as_root(port, "runtime::Identity::create", ADMINISTRATOR, "full_admin")
        as_root(port, "runtime::Identity::set_password", ADMINISTRATOR, ADMINISTRATOR_PASSWORD)
        accounts = {"automate": ("automate", PASSWORD["automate"]), "reader": ("reader", PASSWORD["reader"]),
                    "writer": ("writer", PASSWORD["writer"]), "viewer": ("admin", PASSWORD["admin"]),
                    "full_admin": (ADMINISTRATOR, ADMINISTRATOR_PASSWORD)}
        opened = {}
        for role, (user, password) in accounts.items():
            status, body = post(greycat.url, "runtime::Identity::login", [user, password])
            assert status == 200, (role, status, body)
            opened[role] = json.loads(body)
        yield greycat.url, opened, port


# ten years, in microseconds: the lifetime of a session extended by runtime::Identity::token
TEN_YEARS = 10 * 365 * 86400 * 10**6

# arguments no project function accepts: an object where each expects a string, a number or a list
WRONG = {"not": "an argument"}


@pytest.mark.parametrize("role", ["reader", "writer", "automate", "viewer", "full_admin"])
def test_each_role_calls_what_its_permissions_open_and_nothing_else(sessions, role):
    url, opened, _ = sessions
    held = roles()[role]
    functions = exposed()
    assert len(functions) > 50
    allowed, refused = [], []
    for fn, (permission, count) in sorted(functions.items()):
        args = [WRONG] * count
        status, body = post(url, fn, args, opened[role])
        if permission in held:
            assert status not in (401, 403), (role, fn, status, body)
            allowed.append(fn)
        else:
            assert status == 403, (role, fn, status, body)
            refused.append(fn)
    print(f"{role}: {len(allowed)} allowed, {len(refused)} refused")


def test_the_bridge_accounts_reach_only_what_their_job_needs(sessions):
    """The rights of each account, one by one, with the real arguments."""
    url, opened, _ = sessions
    writer, reader = opened["writer"], opened["reader"]
    # the write account writes and reads through counted writes: the embedded Oxigraph architecture's write returns
    # the bytes counted
    line = '<urn:s> <urn:p> "v" .'
    counted = len("<urn:s>") + len("<urn:p>") + len('"v"')
    status, body = post(url, "load_api::apply_within", [["add"], ["<urn:g:roles>"], [line], 0, counted], writer)
    assert status == 200 and json.loads(body)["written"] == counted, (status, body)
    # beyond the allowance, GreyCat refuses it as a whole, and nothing is written (GreyCat's write quota message)
    status, body = post(url, "load_api::apply_within", [["add"], ["<urn:g:roles>"], ['<urn:s> <urn:p> "over-quota" .'], 0, counted], writer)
    assert status >= 400 and "write quota exceeded" in body, (status, body)
    assert post(url, "sparql_api::update_counted", ['INSERT DATA { GRAPH <urn:g:roles> { <urn:s> <urn:p> "w" } }', False, "m", None, None, 1 << 20], writer)[0] == 200
    assert post(url, "sparql_api::update_within_counted", ['INSERT DATA { GRAPH <urn:g:roles> { <urn:s> <urn:p> "z" } }', False, "m", None, None,
                                                           None, None, None, None, None, 0, 0, False, 1 << 20], writer)[0] == 200
    assert "<urn:g:roles>" in post(url, "sparql_api::graphs", [], writer)[1]
    # writes that nothing counts are refused to it: otherwise it would write to GreyCat without a write quota
    uncounted = [("sparql_api::update", ['INSERT DATA { GRAPH <urn:g:roles> { <urn:s> <urn:p> "over-quota" } }', False, "m", None, None]),
                 ("sparql_api::update_within", ['INSERT DATA { GRAPH <urn:g:roles> { <urn:s> <urn:p> "over-quota" } }', False, "m", None, None,
                                                None, None, None, None, None, 0, 0, False]),
                 ("load_api::apply", [["add"], ["<urn:g:roles>"], ['<urn:s> <urn:p> "over-quota" .']])]
    for fn, args in uncounted:
        assert post(url, fn, args, writer)[0] == 403, fn
    assert "over-quota" not in post(url, "sparql_api::query", ['SELECT ?o { GRAPH <urn:g:roles> { ?s ?p ?o } }', False, None, None], writer)[1]
    # the loader keeps them
    for fn, args in uncounted:
        assert post(url, fn, args, opened["automate"])[0] == 200, fn
    # and nothing else: no waiting, no changing its own password, no dropping, creating or renaming a graph
    for fn, args in [("diagnostic::wait", [1]), ("runtime::Identity::set_password", ["writer", "chosen-by-the-intruder-longer-than-32-chars"]),
                     ("load_api::drop_graph", ["<urn:g:roles>"]), ("load_api::create_graph", ["<urn:g:loose>", 8, 64, "folded", None]),
                     ("load_api::rename_graph", ["<urn:g:roles>", "<urn:g:other>"]), ("runtime::Task::running", []),
                     ("bulk_api::bulk_open", ["<urn:g:roles>"]), ("diagnostic::compact", []),
                     ("revocation_api::take_back", ["cd" * 64])]:
        assert post(url, fn, args, writer)[0] == 403, fn
    # the read account reads, and does not write
    assert post(url, "sparql_api::graphs", [], reader)[0] == 200
    for fn, args in [("load_api::apply", [["add"], ["<urn:g:roles>"], ['<urn:s> <urn:p> "x" .']]),
                     ("load_api::apply_within", [["add"], ["<urn:g:roles>"], ['<urn:s> <urn:p> "x" .'], 0, 1 << 20]),
                     ("sparql_api::update", ['INSERT DATA { <urn:s> <urn:p> "x" }', False, "m", None, None]),
                     ("sparql_api::update_counted", ['INSERT DATA { <urn:s> <urn:p> "x" }', False, "m", None, None, 1 << 20]),
                     ("runtime::Identity::set_password", ["reader", "chosen-by-the-intruder-longer-than-32-chars"])]:
        assert post(url, fn, args, reader)[0] == 403, fn
    # the passwords are intact: both accounts still log in
    for user in ("writer", "reader"):
        assert post(url, "runtime::Identity::login", [user, PASSWORD[user]])[0] == 200


def test_a_refused_update_of_several_operations_writes_nothing_through_greycat(sessions):
    """The bridge's counted update, refused on its second operation: GreyCat runs the call as one transaction, and its
    refusal rolls back the first operation too. (A GCL test calls the function on its own thread, where the first
    operation stays: `written_bytes_quota_test.gcl`.) The refusal states the exact bytes needed, and with them both
    operations are written."""
    url, opened, _ = sessions
    writer = opened["writer"]
    graph = "<urn:g:quota-several>"
    text = (f'INSERT DATA {{ GRAPH {graph} {{ <urn:s> <urn:p> "first" }} }} ; '
            f'INSERT DATA {{ GRAPH {graph} {{ <urn:s> <urn:p> "{"x" * 3000}" }} }}')
    needed = len("<urn:s>") * 2 + len("<urn:p>") * 2 + len('"first"') + 3002
    status, body = post(url, "sparql_api::update_counted", [text, False, "m", None, None, 1000], writer)
    assert status >= 400 and f"write quota exceeded: this update needs {needed} bytes," in body, (status, body)
    assert graph not in post(url, "sparql_api::graphs", [], writer)[1]
    status, body = post(url, "sparql_api::update_counted", [text, False, "m", None, None, needed], writer)
    assert status == 200 and json.loads(body) == needed, (status, body)
    assert graph in post(url, "sparql_api::graphs", [], writer)[1]
    assert post(url, "load_api::count", [graph], opened["automate"]) == (200, "2")


def test_a_refused_token_update_with_a_pattern_writes_nothing_through_greycat(sessions):
    """The same rollback through the function a token update takes (`update_within_counted`), refused on an operation
    with a pattern, which copies what the first operation wrote: nothing of the first operation is kept, neither the
    graph nor any triple. With exactly the bytes it states, both operations are written."""
    url, opened, _ = sessions
    writer = opened["writer"]
    graph = "<urn:g:quota-pattern>"
    text = (f'INSERT DATA {{ GRAPH {graph} {{ <urn:s> <urn:p> "first" }} }} ; '
            f'INSERT {{ GRAPH {graph} {{ ?s <urn:q> ?o }} }} WHERE {{ GRAPH {graph} {{ ?s <urn:p> ?o }} }}')
    needed = 2 * (len("<urn:s>") + len("<urn:p>") + len('"first"'))
    # no restriction from the token: every graph readable and writable, 30 s, 100,000 rows, word search allowed
    def call(most):
        return [text, False, "m", None, None, None, None, None, None, None, 30, 100000, False, most]

    status, body = post(url, "sparql_api::update_within_counted", call(needed - 1), writer)
    assert status >= 400 and f"write quota exceeded: this update needs {needed} bytes" in body, (status, body)
    assert "other operations follow" not in body, body
    assert graph not in post(url, "sparql_api::graphs", [], writer)[1]
    assert post(url, "load_api::count", [graph], opened["automate"]) == (200, "0")
    status, body = post(url, "sparql_api::update_within_counted", call(needed), writer)
    assert status == 200 and json.loads(body) == needed, (status, body)
    assert post(url, "load_api::count", [graph], opened["automate"]) == (200, "2")


def test_only_the_administrator_revokes_a_token(sessions):
    """`take_back` and `give_back` sit under `revoke` itself, not under `api` with a check inside. GreyCat refuses any
    other role (403); docs/security.md says how to obtain the right."""
    url, opened, _ = sessions
    identifier = "ef" * 64
    for role in ("viewer", "automate", "reader", "writer"):
        for fn in ("revocation_api::take_back", "revocation_api::give_back"):
            assert post(url, fn, [identifier], opened[role])[0] == 403, (role, fn)
    # the administrator revokes and reinstates; the bridge reads the list
    assert post(url, "revocation_api::take_back", [identifier], opened["full_admin"]) == (200, "1")
    assert identifier in post(url, "revocation_api::taken_back", [], opened["reader"])[1]
    assert post(url, "revocation_api::give_back", [identifier], opened["full_admin"]) == (200, "true")


def test_the_loader_loads_and_compacts(sessions):
    url, opened, port = sessions
    loader = opened["automate"]
    assert post(url, "load_api::create_graph", ["<urn:g:load>", 8, 64, None, None], loader)[0] == 200
    assert post(url, "load_api::ingest", ["<urn:g:load>", ['<urn:a> <urn:p> "v" .']], loader)[0] == 200
    assert post(url, "load_api::rename_graph", ["<urn:g:load>", "<urn:g:load2>"], loader)[0] == 200
    assert post(url, "load_api::drop_graph", ["<urn:g:load2>"], loader)[0] == 200
    assert post(url, "diagnostic::compact", [], loader)[0] == 200
    assert post(url, "diagnostic::wait", [0], loader) == (200, "0")
    # the wait is bounded to one minute, even for the loader
    status, body = post(url, "diagnostic::wait", [61], loader)
    assert status == 400 and "between 0 and 60" in body, (status, body)
    # the explorer does not compact: GreyCat refuses it (`maintenance` is the gate, not `api`)
    assert post(url, "diagnostic::compact", [], opened["viewer"])[0] == 403
    # the root token compacts too, as the procedure says: the admin role is declared again with `maintenance`
    as_root(port, "diagnostic::compact")
    # the loader measures what a query reads (`maintenance`, and `read`); the explorer cannot, and neither can the root
    # token, which holds `maintenance` but not `read`: diagnostic::reads checks it, since it runs a query
    status, body = post(url, "diagnostic::reads", ["SELECT * { ?s ?p ?o } LIMIT 1", True], loader)
    assert status == 200 and "blocks" in body and "cache_bytes" in body, (status, body)
    assert post(url, "diagnostic::reads", ["ASK {}", True], opened["viewer"])[0] == 403
    done = subprocess.run([str(SERVER / "bin" / "greycat"), "call", "diagnostic::reads", "ASK {}", "true"], cwd=HOMES[port],
                          env={"PATH": "/usr/bin:/bin", "GREYCAT_PORT": port}, capture_output=True, text=True, timeout=60)
    assert "needs the permission read" in done.stdout + done.stderr, (done.returncode, done.stdout, done.stderr)


def test_the_loader_cannot_reach_a_long_session_or_a_short_password(sessions):
    """Without `api`, the automate account can give itself neither a ten-year session, nor a short password, nor
    rights on its folder; it cannot see GreyCat's running tasks. Its tools work without it."""
    url, opened, _ = sessions
    loader = opened["automate"]
    me = json.loads(base64_payload(loader))[0]
    for fn, args in [("runtime::Identity::token", [me, TEN_YEARS]), ("runtime::Identity::token", [me, None]),
                     ("runtime::Identity::set_password", ["automate", "short123"]),
                     ("runtime::Identity::set_grants", ["automate", []]), ("runtime::Identity::current", []),
                     ("runtime::Task::running", []), ("runtime::Task::tasks", [[1]]), ("runtime::Task::is_running", [1])]:
        assert post(url, fn, args, loader)[0] == 403, fn
    # the password is intact
    assert post(url, "runtime::Identity::login", ["automate", PASSWORD["automate"]])[0] == 200
    # what its tools call passes: the storage size (debug), the state of its tasks (load)
    assert post(url, "runtime::Runtime::info", [], loader)[0] == 200
    assert post(url, "load_api::task_states", [[1]], loader) == (200, "[null]")
    # the bridge accounts do not read task states
    for role in ("reader", "writer"):
        assert post(url, "load_api::task_states", [[1]], opened[role])[0] == 403


def base64_payload(session):
    """The readable part of a GreyCat session: `[identifier, expiry]` in base64, before the dot."""
    head = session.split(".")[0]
    return base64.urlsafe_b64decode(head + "=" * (-len(head) % 4)).decode()


def test_the_loader_loads_through_a_background_task(sessions):
    """A loader's whole path, without `api`: file upload, import as a background task followed by
    load_api::task_states, reading the result in files/automate/tasks/, compaction."""
    url, _, _ = sessions
    gc = common.GreyCat(url, "automate", PASSWORD["automate"])
    path = gc.put_file("task-test/batch.nt", b'<urn:a> <urn:p> "v" .\n<urn:b> <urn:p> <urn:a> .\n')
    gc.call("load_api::create_graph", ["<urn:g:task>", 8, 64, None, None])
    result = gc.call_task("load_api::import_file", ["<urn:g:task>", path], "large", poll=0.2)
    assert result["added"] == 2, result
    assert gc.call("load_api::stats", ["<urn:g:task>"])["triples"] == 2
    gc.call("diagnostic::compact")
    gc.delete_file("task-test/batch.nt")
    gc.call("load_api::drop_graph", ["<urn:g:task>"])


def test_the_explorer_keeps_its_access_and_a_stolen_session_dies_with_its_account(sessions):
    """A risk written in docs/security.md: the viewer role keeps `api` for the Explorer, hence
    `runtime::Identity::token` on itself. The procedure after a theft is proven here: `Identity::remove` of the account
    with the root token, then the account created again (run.sh, at restart): the extended session no longer works."""
    url, _, port = sessions
    password = "stolen-explorer-longer-than-thirty-two-chars"
    as_root(port, "runtime::Identity::create", "test-explorer", "viewer")
    as_root(port, "runtime::Identity::set_password", "test-explorer", password)
    stolen = json.loads(post(url, "runtime::Identity::login", ["test-explorer", password])[1])
    me = json.loads(base64_payload(stolen))[0]
    status, body = post(url, "runtime::Identity::token", [me, TEN_YEARS], stolen)
    assert status == 200, body
    extended = json.loads(body)
    assert json.loads(base64_payload(extended))[1] - time.time() > 9 * 365 * 86400
    assert post(url, "sparql_api::graphs", [], extended)[0] == 200
    # changing the password does not close the extended session
    as_root(port, "runtime::Identity::set_password", "test-explorer", password + "-new")
    assert post(url, "sparql_api::graphs", [], extended)[0] == 200
    # the procedure: remove the account, then create it again (run.sh does it at restart)
    as_root(port, "runtime::Identity::remove", "test-explorer")
    assert post(url, "sparql_api::graphs", [], extended)[0] == 401
    as_root(port, "runtime::Identity::create", "test-explorer", "viewer")
    as_root(port, "runtime::Identity::set_password", "test-explorer", password)
    assert post(url, "sparql_api::graphs", [], extended)[0] == 401
    assert post(url, "runtime::Identity::login", ["test-explorer", password])[0] == 200


def gone(url, path, session, within=20):
    """True if the file disappears within `within` seconds (deletion is a GreyCat background task)."""
    deadline = time.time() + within
    while time.time() < deadline:
        if send(url, path, "GET", session=session) == 404:
            return True
        time.sleep(0.2)
    return False


def test_a_file_uploaded_outside_the_loaders_folder_is_deleted(sessions):
    """The bridge accounts, exposed to the internet, can upload into files/<account>/. GreyCat cannot refuse an
    upload; the project deletes any file uploaded outside files/automate/. The loader uploads into its own folder."""
    url, opened, _ = sessions
    body = b"z" * (1 << 20)
    for role, user in (("reader", "reader"), ("writer", "writer"), ("viewer", "admin"), ("full_admin", ADMINISTRATOR)):
        path = f"files/{user}/upload-test.bin"
        assert send(url, path, "PUT", body, opened[role]) == 200, role
        assert gone(url, path, opened[role]), f"{role}: the uploaded file is still there"
    # another account's folder stays closed (short body: GreyCat refuses without reading the body and closes the connection)
    assert send(url, "files/automate/trap.nt", "PUT", b"<urn:a> <urn:p> <urn:b> .\n", opened["reader"]) == 403
    # the loader uploads into its own folder, and the file stays
    loader = opened["automate"]
    assert send(url, "files/automate/kept-test.nt", "PUT", b'<urn:a> <urn:p> "v" .\n', loader) == 200
    time.sleep(2)
    assert send(url, "files/automate/kept-test.nt", "GET", session=loader) == 200
    assert send(url, "files/automate/kept-test.nt", "DELETE", session=loader) == 200


def test_the_explorer_cannot_tie_up_greycat_threads(sessions):
    """The admin account (viewer role, default setting) has `debug` for the Explorer. Under `debug`, fourteen
    background tasks `wait(600)` would take every GreyCat thread (bridge, account logins, Explorer), and stopping
    GreyCat would wait for them to end. `diagnostic::wait` sits under `maintenance`: refused to the explorer, directly
    and as a background task, and to the bridge accounts."""
    url, opened, _ = sessions
    for role in ("viewer", "reader", "writer"):
        assert post(url, "diagnostic::wait", [1], opened[role])[0] == 403, role
        for task in ("small", "large", "true"):
            assert post(url, "diagnostic::wait", [600], opened[role], task)[0] == 403, (role, task)
    # meanwhile, the server answers the reader at once
    started = time.time()
    assert post(url, "sparql_api::graphs", [], opened["reader"])[0] == 200
    assert time.time() - started < 5
    # the administrator keeps the wait, bounded
    assert post(url, "diagnostic::wait", [0], opened["full_admin"]) == (200, "0")
    assert post(url, "diagnostic::wait", [600], opened["full_admin"])[0] == 400


def folder_size(path):
    """Bytes of the files under `path`, on the test server's disk."""
    return sum(f.stat().st_size for f in path.rglob("*") if f.is_file()) if path.exists() else 0


def task_state(port, task_id):
    """The state of a background task, read with the root token (`runtime::Task::tasks`): (status, state text)."""
    said = as_root(port, "runtime::Task::tasks", json.dumps([task_id]))
    status = re.search(r"\bstatus: TaskStatus::(\w+)", said)
    return (status.group(1) if status else None), said


def test_the_bridge_accounts_launch_no_background_task(sessions):
    """Countless background tasks, launched by the bridge accounts, would hold up the scheduler's sweep of `files/`
    behind them, while their results pile up without a pass. GreyCat only looks at the
    function's permission: each bridge function itself refuses a background task from a bridge account
    (`BridgeTasks::refuse`). The bridge never launches one. A direct call passes; the loader (`load`) and the
    explorer (`api`) still launch background tasks."""
    url, opened, port = sessions
    calls = [("sparql_api::query", ["SELECT * { VALUES ?a { 1 2 3 } }", False, None, None]), ("sparql_api::graphs", []),
             ("load_api::count", ["<urn:g:bg>"]), ("revocation_api::taken_back", [])]
    for role in ("reader", "writer"):
        writes = [("sparql_api::update_counted", ['INSERT DATA { GRAPH <urn:g:bg> { <urn:s> <urn:p> "t" } }', False, "m", None, None, 1 << 20])] if role == "writer" else []
        for fn, args in calls + writes:
            # GreyCat launches the task (the function's permission is enough), the function refuses it at once
            status, body = post(url, fn, args, opened[role], "small")
            assert status == 200, (role, fn, status, body)
            task_id = json.loads(body)["task_id"]
            deadline, state = time.time() + 20, (None, "")
            while time.time() < deadline:
                state = task_state(port, task_id)
                if state[0] in ("ended", "error", "cancelled"):
                    break
                time.sleep(0.2)
            assert state[0] == "error", (role, fn, state)
            # called directly, the same function passes
            assert post(url, fn, args, opened[role])[0] == 200, (role, fn)
    # a refused task leaves almost nothing under files/
    files = pathlib.Path(HOMES[port]) / "files"
    assert folder_size(files / "reader") + folder_size(files / "writer") < 1 << 20
    # nothing was written by the writer's refused task, everything by its direct call
    assert post(url, "load_api::count", ["<urn:g:bg>"], opened["reader"]) == (200, "1")
    # the loader and the explorer still launch background tasks
    gc = common.GreyCat(url, "automate", PASSWORD["automate"])
    assert gc.call_task("sparql_api::graphs", [], "small", poll=0.2) is not None
    status, body = post(url, "sparql_api::graphs", [], opened["viewer"], "small")
    assert status == 200, body
    task_id, deadline = json.loads(body)["task_id"], time.time() + 20
    while task_state(port, task_id)[0] not in ("ended", "error", "cancelled") and time.time() < deadline:
        time.sleep(0.2)
    assert task_state(port, task_id)[0] == "ended", task_state(port, task_id)


def test_task_results_and_cut_uploads_are_swept(sessions):
    """`on_file_put` only sees complete uploads. Without a sweep, background task results, kept for 24 hours, could put
    hundreds of MB on disk in a few seconds, and a cut upload would stay forever. The sweep of `files/` (every 10 s)
    removes cut uploads and results beyond 16 MiB per account; a small recent result stays, for whoever is waiting for
    it; `files/automate/` is not touched.
    The bridge accounts launch no background task: the results here come from the explorer (admin account), whose
    folder is swept in the same way."""
    import pathlib
    import socket
    url, opened, port = sessions
    files = pathlib.Path(HOMES[port]) / "files"
    reader, explorer = opened["reader"], opened["viewer"]
    # a result of more than 16 MiB: the product of two VALUES of 400 values
    values = " ".join(f'"{"v" * 20}{n}"' for n in range(400))
    big = f"SELECT * {{ VALUES ?a {{ {values} }} VALUES ?b {{ {values} }} }}"
    status, body = post(url, "sparql_api::query", [big, False, None, None], explorer, "large")
    assert status == 200, body
    big_task = json.loads(body)["task_id"]
    status, body = post(url, "sparql_api::graphs", [], explorer, "small")
    assert status == 200, body
    small_task = json.loads(body)["task_id"]
    # an upload cut halfway: 1 MiB announced, 256 KiB sent, connection closed
    host, number = url.rsplit("/", 1)[1].split(":")
    with socket.create_connection((host, int(number))) as cut:
        cut.sendall(f"PUT /files/reader/cut-upload.bin HTTP/1.1\r\nHost: x\r\nAuthorization: {reader}\r\nContent-Length: {1 << 20}\r\n\r\n".encode())
        cut.sendall(b"z" * (1 << 18))
        # the connection is only cut once the 256 KiB have reached the server's disk: otherwise the cut upload would
        # not exist, and its absence below would prove nothing
        partial = files / "reader" / "cut-upload.bin"

        def received():
            with contextlib.suppress(FileNotFoundError):
                return partial.stat().st_size >= 1 << 18
            return False
        deadline = time.time() + 20
        while time.time() < deadline and not received():
            time.sleep(0.01)
        assert received(), "the 256 KiB of the cut upload did not reach the server's disk within 20 s"
    # the loader keeps its files
    loader = opened["automate"]
    assert send(url, "files/automate/kept-sweep.nt", "PUT", b'<urn:a> <urn:p> "v" .\n', loader) == 200
    # the large result is indeed written (more than 16 MiB), before the sweep removes it
    largest, deadline = 0, time.time() + 15
    while time.time() < deadline and largest <= 16 << 20:
        largest = max(largest, folder_size(files / "admin" / "tasks" / str(big_task)))
        time.sleep(0.05)
    assert largest > 16 << 20, f"the result does not have the expected size: {largest} bytes"
    # at most two sweeps later (10 s each), the large result and the cut upload are gone
    deadline = time.time() + 30
    while time.time() < deadline:
        if not (files / "reader" / "cut-upload.bin").exists() and not (files / "admin" / "tasks" / str(big_task)).exists():
            break
        time.sleep(0.5)
    assert not (files / "reader" / "cut-upload.bin").exists(), "the cut upload is still there"
    assert not (files / "admin" / "tasks" / str(big_task)).exists(), f"the large result is still there: {folder_size(files / 'admin' / 'tasks' / str(big_task))} bytes"
    assert folder_size(files / "reader") < 16 << 20 and folder_size(files / "admin") < 16 << 20
    # the small recent result can still be read, and the loader's file stays
    assert send(url, f"files/admin/tasks/{small_task}/result.gcb", "GET", session=explorer) == 200
    assert send(url, "files/automate/kept-sweep.nt", "GET", session=loader) == 200
    assert send(url, "files/automate/kept-sweep.nt", "DELETE", session=loader) == 200


def test_the_loader_reads_and_writes_under_its_own_folder_only(sessions):
    """`automate` cannot read the GreyCat log (`files/root/`) through the samples of `import_file`, nor write `*.folded`
    into another account's folder through `bulk_fold`. Every path must name a file under `files/automate/`, without
    `..`, `.`, an empty segment, or a link on the way."""
    import os
    import pathlib
    url, opened, port = sessions
    files = pathlib.Path(HOMES[port]) / "files"
    loader = opened["automate"]
    outside = "path must name a file under files/automate/"
    for fn, args in [("load_api::import_file", ["<urn:g:dir>", "root/streams/log.ndjson"]),
                     ("load_api::import_document", ["<urn:g:dir>", "root/streams/log.ndjson", "d1"]),
                     ("load_api::import_file", ["<urn:g:dir>", "automate/../root/streams/log.ndjson"]),
                     ("load_api::import_file", ["<urn:g:dir>", "automate//x"]),
                     ("bulk_api::bulk_fold", ["root/streams/log.ndjson"]), ("bulk_api::bulk_forms", ["reader/x"])]:
        status, body = post(url, fn, args, loader)
        assert status == 400 and outside in body, (fn, args, status, body)
    # `.folded`: the suffix of the file bulk_fold writes in GreyCat
    assert not (files / "root" / "streams" / "log.ndjson.folded").exists()
    # a link under files/automate/ to root's folder, then to a file: refused
    (files / "automate").mkdir(exist_ok=True)
    os.symlink("../root", files / "automate" / "link-dir")
    os.symlink("../root/streams/log.ndjson", files / "automate" / "link-file")
    try:
        for path in ("automate/link-dir/streams/log.ndjson", "automate/link-file"):
            status, body = post(url, "load_api::import_file", ["<urn:g:dir>", path], loader)
            assert status == 400 and outside in body, (path, status, body)
    finally:
        (files / "automate" / "link-dir").unlink()
        (files / "automate" / "link-file").unlink()
    # under files/automate/, the loader still imports
    gc = common.GreyCat(url, "automate", PASSWORD["automate"])
    path = gc.put_file("folder-test/batch.nt", b'<urn:a> <urn:p> "v" .\n')
    assert path == "automate/folder-test/batch.nt"
    gc.call("load_api::create_graph", ["<urn:g:dir>", 8, 64, None, None])
    assert gc.call("load_api::import_file", ["<urn:g:dir>", path])["added"] == 1
    assert gc.call("bulk_api::bulk_fold", [path]) == "automate/folder-test/batch.nt.folded"
    gc.call("load_api::drop_graph", ["<urn:g:dir>"])
    gc.delete_file("folder-test/batch.nt")


def cut_call(url, fn, mib, arrived, session=None, prefix=b'["reader", "'):
    """A background call (`task` header) that announces 1 GiB of arguments, sends `mib` MiB, then closes its connection
    once `arrived()` says the arguments have reached GreyCat (20 s at most, otherwise a failure)."""
    import socket
    host, number = url.rsplit("/", 1)[1].split(":")
    head = f"POST /{fn} HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\nContent-Length: {1 << 30}\r\ntask: medium\r\n"
    if session:
        head += f"Authorization: {session}\r\n"
    with socket.create_connection((host, int(number))) as cut:
        cut.sendall(head.encode() + b"\r\n" + prefix)
        for _ in range(mib):
            cut.sendall(b"z" * (1 << 20))
        deadline = time.time() + 20
        while time.time() < deadline and not arrived():
            time.sleep(0.05)
        assert arrived(), f"the {mib} MiB of arguments of {fn} did not reach GreyCat within 20 s"


# the sweep deletes a gcdata/jobs folder one minute after its last write, runs every 10 s, and the test checks that a
# task waiting for more than a minute keeps its own: the minute is what the test is about
@pytest.mark.timeout(240)
def test_the_arguments_of_a_cut_task_are_swept(sessions):
    """A background call cut before the end of its arguments leaves `gcdata/jobs/<id>/arguments.json`, which GreyCat
    only removes at its restart, without an account (public function `runtime::Identity::login`) as with `reader`
    (the task never starts, `BridgeTasks::refuse` cannot help). The scheduler's sweep deletes a `gcdata/jobs/` folder
    without a live task one minute after its last write: under `greycat serve`, the program lists and deletes that
    folder."""
    url, opened, port = sessions
    jobs = pathlib.Path(HOMES[port]) / "gcdata" / "jobs"
    # a task waiting its turn stays in GreyCat, and so do its arguments: three 60 s waits in the `large` class, which
    # has a single thread; the third waits 120 s without writing anything (the sweep runs in `medium`)
    administrator = opened["full_admin"]
    waiting = []
    for _ in range(3):
        status, body = post(url, "diagnostic::wait", [60], administrator, "large")
        assert status == 200, body
        waiting.append(json.loads(body)["task_id"])
    assert (jobs / str(waiting[2])).is_dir(), sorted(p.name for p in jobs.iterdir())
    before = folder_size(jobs)
    cut_call(url, "runtime::Identity::login", 20, lambda: folder_size(jobs) >= before + (20 << 20))
    cut_call(url, "sparql_api::query", 20, lambda: folder_size(jobs) >= before + (40 << 20), opened["reader"],
             b'["SELECT * WHERE { ?s ?p ?o } # ')
    # the cut arguments arrive in gcdata/jobs: awaited for 20 s at most
    deadline = time.time() + 20
    while time.time() < deadline and folder_size(jobs) < before + (40 << 20):
        time.sleep(0.2)
    left = folder_size(jobs)
    assert left >= before + (40 << 20), f"the cut arguments are not in gcdata/jobs within 20 s: {left} bytes"
    # one minute without a write, then a pass of the sweep (every 10 s)
    deadline = time.time() + 90
    while time.time() < deadline and folder_size(jobs) > before:
        time.sleep(1)
    assert folder_size(jobs) <= before, f"arguments left in gcdata/jobs: {folder_size(jobs)} bytes"
    # more than a minute after its launch, the task still waiting keeps its folder
    try:
        assert task_state(port, waiting[2])[0] == "waiting", task_state(port, waiting[2])
        assert (jobs / str(waiting[2])).is_dir(), "the folder of a waiting task was deleted"
    finally:
        for task_id in waiting:
            as_root(port, "runtime::Task::cancel", str(task_id))


def test_no_result_is_kept_without_an_account(sessions):
    """A client without an account can launch background tasks on GreyCat's public functions. Each kept result
    (`files/public/tasks/<id>/`) would take a folder and a block, for 10 minutes, that the byte budget does not count.
    No result is kept under `files/public/`."""
    url, _, port = sessions
    files = pathlib.Path(HOMES[port]) / "files"
    launched = []
    for _ in range(50):
        status, body = post(url, "runtime::Identity::current_id", [], task="small")
        assert status == 200 and "task_id" in body, (status, body)
        launched.append(json.loads(body)["task_id"])
    # the fifty tasks finished: a kept result would be written, the sweep must remove it
    deadline = time.time() + 20
    while time.time() < deadline and any(task_state(port, task)[0] not in ("ended", "error", "cancelled") for task in launched):
        time.sleep(0.2)
    unfinished = [task for task in launched if task_state(port, task)[0] not in ("ended", "error", "cancelled")]
    assert not unfinished, f"tasks without an account not finished within 20 s: {unfinished[:5]}"
    # at most two sweeps later (10 s each), no result without an account remains
    deadline = time.time() + 25
    while time.time() < deadline and (files / "public").exists() and any((files / "public").iterdir()):
        time.sleep(0.5)
    assert not (files / "public").exists() or not any((files / "public").iterdir()), sorted(p.name for p in (files / "public" / "tasks").iterdir())


def test_greycat_answers_ready_without_an_account_once_the_accounts_are_set_up(sessions):
    """run.sh writes webroot/ready once every account is set up, after GreyCat has started: GreyCat 8.4.666 serves a
    file added to webroot/ after its start, provided the folder existed then. A platform health check on /ready
    (CC_HEALTH_CHECK_PATH) then fails a deployment whose accounts could not be set up. The answer says "ready" and
    nothing else; once the file is gone, GreyCat answers 404 again."""
    url, _, port = sessions
    ready = pathlib.Path(HOMES[port]) / "webroot" / "ready"
    # the fixture hands the server back once the accounts log in; run.sh writes the file right after the last one
    deadline = time.time() + 10
    while time.time() < deadline and send(url, "ready", "GET") != 200:
        time.sleep(0.2)
    with urllib.request.urlopen(f"{url}/ready", timeout=10) as answer:
        assert answer.status == 200
        assert answer.read() == b"ready\n"
    ready.unlink()
    try:
        assert send(url, "ready", "GET") == 404
    finally:
        ready.write_text("ready\n")
