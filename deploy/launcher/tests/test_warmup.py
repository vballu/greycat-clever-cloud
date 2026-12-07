"""Tests of the warm-up script: it really runs, against a fake GreyCat that records what it receives."""
import json
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from conftest import project_text

SCRIPT = Path(__file__).resolve().parents[1] / "warmup.sh"
# a password with everything that breaks JSON or a shell written carelessly
NASTY = 'p"a\\ss}],[ $(id) `id` \'x\' é€\n2nd line\t%s'


@pytest.fixture
def greycat():
    """A fake GreyCat: it opens a session for the right password, and answers 400 to a query containing ERROR."""
    seen = {"logins": [], "queries": [], "tokens": [], "paths": []}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path == "/runtime::Identity::login":
                seen["logins"].append(body)
                answer, status = ('{"message":"login rejected"}', 401)
                if body[1] in ("good", NASTY):
                    answer, status = '"session-token"', 200
                elif body[1] == "message":
                    # a token containing the word that a refusal also carries
                    answer, status = '"token-message-1"', 200
                elif body[1] == "object":
                    # a 200 answer that is not a token
                    answer, status = '{"token":"x"}', 200
            else:
                seen["paths"].append(self.path)
                seen["queries"].append(body)
                seen["tokens"].append(self.headers.get("Authorization"))
                answer, status = ("{}", 400) if "ERROR" in body[0] else ('"{}"', 200)
            self.send_response(status)
            self.end_headers()
            self.wfile.write(answer.encode())

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}", seen
    server.shutdown()


def run(file, url, path="/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin", **env):
    """warmup.sh started on its own, next to the project.sh of the test program, in a folder beside `file`."""
    script = project_copy(file.parent, project_text(), "launcher")
    done = subprocess.run(["bash", str(script), str(file), url], capture_output=True, text=True, timeout=60,
                          env={"PATH": path, **env})
    return done.returncode, done.stdout + done.stderr


@pytest.fixture(params=["jq", "python"])
def tools(request, tmp_path):
    """The script's PATH: with jq, or without it (the script then writes its JSON with python)."""
    if request.param == "jq":
        if shutil.which("jq") is None:
            pytest.skip("jq is not installed")
        return "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin"
    folder = tmp_path / "tools_without_jq"
    folder.mkdir()
    for name in ("bash", "curl", "python3", "date"):
        (folder / name).symlink_to(shutil.which(name))
    return str(folder)


def test_every_query_of_the_file_is_run_with_the_session(greycat, tmp_path):
    url, seen = greycat
    queries = tmp_path / "queries.txt"
    queries.write_text('# a comment\n\nSELECT * { ?s <e:p> "a \\"b\\"" }\nASK { ?s ?p ?o }\n')
    code, out = run(queries, url, GC_READER_PASSWORD="good")
    assert code == 0
    assert seen["logins"] == [["reader", "good"]]
    # each query goes as it is, double quotes included, over the union of the graphs, with the session token
    assert seen["queries"] == [['SELECT * { ?s <e:p> "a \\"b\\"" }', True, None, None], ["ASK { ?s ?p ?o }", True, None, None]]
    assert seen["tokens"] == ["session-token"] * 2
    assert seen["paths"] == ["/sparql_api::query"] * 2
    assert out.count("status 200") == 2 and "queries run: 2, failed: 0" in out
    # the password is written nowhere in the output
    assert "good" not in out


def test_a_query_that_fails_does_not_stop_the_others(greycat, tmp_path):
    url, seen = greycat
    queries = tmp_path / "queries.txt"
    queries.write_text("SELECT ERROR\nASK { ?s ?p ?o }")
    code, out = run(queries, url, GC_WARM_UP_ACCOUNT="automate", GC_WARM_UP_PASSWORD="good")
    # a failing query does not stop the next ones, but the exit code reports it
    assert code == 1 and len(seen["queries"]) == 2
    assert seen["logins"] == [["automate", "good"]]
    assert "status 400" in out and "queries run: 2, failed: 1" in out


def test_the_warm_up_reports_failure_through_its_exit_code(greycat, tmp_path):
    """A failed warm-up never looks like a success: the script returns 1 when the login or a query fails, 2 when its
    list or its password is missing. run.sh checks those two before starting, and does not wait for it:
    a start never fails because of it (test_run.py)."""
    url, seen = greycat
    queries = tmp_path / "queries.txt"
    queries.write_text("ASK { ?s ?p ?o }\n")
    # wrong password, no password, no file, GreyCat absent: nothing runs, and the exit code reports it
    assert run(queries, url, GC_READER_PASSWORD="wrong") == (1, "warm-up: login refused for account reader, nothing to do\n")
    assert run(queries, url) == (2, "warm-up: no password for account reader, nothing to do\n")
    code, out = run(tmp_path / "missing.txt", url, GC_READER_PASSWORD="good")
    assert code == 2 and out.startswith("warm-up: no query file")
    assert run(queries, "http://127.0.0.1:9", GC_READER_PASSWORD="good")[0] == 1
    assert seen["queries"] == []
    # everything ran: 0
    assert run(queries, url, GC_READER_PASSWORD="good")[0] == 0 and len(seen["queries"]) == 1


def test_a_password_with_quotes_and_backslashes_still_logs_in(greycat, tmp_path, tools):
    """The account and the password are not pasted as they are into the login JSON: a password containing " or \\
    would break that JSON, the login would be refused, and nothing would run."""
    url, seen = greycat
    queries = tmp_path / "queries.txt"
    queries.write_text('SELECT * { ?s <e:p> "a \\"b\\" \\\\ c" }\n')
    code, out = run(queries, url, tools, GC_WARM_UP_ACCOUNT='the "reader" \\ 2', GC_WARM_UP_PASSWORD=NASTY)
    assert code == 0
    # the fake GreyCat received well-formed JSON, which gives back the account and the password exactly
    assert seen["logins"] == [['the "reader" \\ 2', NASTY]]
    assert seen["queries"] == [['SELECT * { ?s <e:p> "a \\"b\\" \\\\ c" }', True, None, None]]
    assert "queries run: 1, failed: 0" in out
    # neither the password nor any piece of it in the output
    assert "p\"a" not in out and "2nd line" not in out


def test_the_session_is_read_from_the_answer_not_guessed_from_its_text(greycat, tmp_path, tools):
    """The login answer is not read by stripping its double quotes, nor taken for a refusal because it contains the
    word "message". It is read as JSON: a string is a token, anything else is a refusal."""
    url, seen = greycat
    queries = tmp_path / "queries.txt"
    queries.write_text("ASK { ?s ?p ?o }\n")
    code, out = run(queries, url, tools, GC_READER_PASSWORD="message")
    assert code == 0 and seen["tokens"] == ["token-message-1"] and "queries run: 1," in out
    # an answer that is not a string is never sent as a token
    code, out = run(queries, url, tools, GC_READER_PASSWORD="object")
    assert (code, out) == (1, "warm-up: login refused for account reader, nothing to do\n")
    assert run(queries, url, tools, GC_READER_PASSWORD="wrong")[1].startswith("warm-up: login refused")
    assert len(seen["queries"]) == 1


def project_copy(tmp_path, project, name="program"):
    """A copy of the script with the project.sh `project` next to it: the script started on its own reads that one."""
    folder = tmp_path / name
    folder.mkdir(exist_ok=True)
    shutil.copy(SCRIPT, folder / "warmup.sh")
    (folder / "project.sh").write_text(project)
    return folder / "warmup.sh"


def test_the_function_account_and_arguments_come_from_the_project(greycat, tmp_path):
    """Another program declares its function, its account and the setting that holds its password, with no fixed
    arguments: each line goes on its own, as the first argument, to its function."""
    url, seen = greycat
    script = project_copy(tmp_path, 'PROJECT_WARM_UP_FUNCTION="sensors::read"\nPROJECT_WARM_UP_ACCOUNT="standby"\n'
                                    'PROJECT_WARM_UP_PASSWORD="GC_STANDBY_PASSWORD"\n')
    queries = tmp_path / "lines.txt"
    queries.write_text("room-1\nroom-2\n")
    done = subprocess.run(["bash", str(script), str(queries), url], capture_output=True, text=True, timeout=60,
                          env={"PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin", "GC_STANDBY_PASSWORD": "good"})
    assert done.returncode == 0, done.stderr
    assert seen["logins"] == [["standby", "good"]]
    assert seen["paths"] == ["/sensors::read"] * 2 and seen["queries"] == [["room-1"], ["room-2"]]


def test_a_project_without_a_warm_up_runs_nothing(greycat, tmp_path):
    url, seen = greycat
    script = project_copy(tmp_path, "PROJECT_BACKUPS=0\n")
    queries = tmp_path / "lines.txt"
    queries.write_text("room-1\n")
    done = subprocess.run(["bash", str(script), str(queries), url], capture_output=True, text=True, timeout=60,
                          env={"PATH": "/usr/bin:/bin", "GC_WARM_UP_PASSWORD": "good"})
    assert done.returncode == 2 and "declares no warm-up" in done.stderr, done.stderr
    assert seen["logins"] == [] and seen["queries"] == []


def test_the_session_is_never_in_the_arguments_of_curl(greycat, tmp_path):
    """As a curl argument (`-H "Authorization: …"`), the warm-up account's session would be readable by any process on
    the machine (ps) during each query, for up to 120 s. It goes through a descriptor. An intermediate curl records
    its arguments then hands over to the real one: the session is never there, and the fake GreyCat always receives
    it."""
    url, seen = greycat
    folder = tmp_path / "tools"
    folder.mkdir()
    (folder / "curl").write_text(f'#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "{tmp_path}/arguments.txt"\nexec {shutil.which("curl")} "$@"\n')
    (folder / "curl").chmod(0o755)
    queries = tmp_path / "queries.txt"
    queries.write_text("ASK { ?s ?p ?o }\nSELECT * { ?s ?p ?o }\n")
    code, out = run(queries, url, f"{folder}:/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin", GC_READER_PASSWORD="good")
    assert code == 0, out
    assert seen["tokens"] == ["session-token"] * 2
    arguments = (tmp_path / "arguments.txt").read_text()
    # the record did see the queries: the login and two queries
    assert arguments.count("sparql_api::query") == 2 and "-K /dev/fd/3" in arguments
    assert "session-token" not in arguments and "Authorization" not in arguments


def test_the_address_has_no_default_in_the_warm_up(tmp_path):
    """The port is declared once, by run.sh (GC_PORT), which always passes the address. The warm-up has no address
    of its own: without an address, it does nothing and says why."""
    queries = tmp_path / "queries.txt"
    queries.write_text("ASK { ?s ?p ?o }\n")
    code, out = run(queries, "", GC_READER_PASSWORD="good")
    assert (code, out) == (2, "warm-up: no GreyCat address (second argument, such as http://127.0.0.1:8080), nothing to do\n")
