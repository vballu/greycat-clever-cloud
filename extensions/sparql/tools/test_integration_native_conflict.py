"""The form of GreyCat's native write conflict, on a real server.

Two overlapping transactions that write the same field: GreyCat refuses the one that ends second, whole, at its end
("incompatible fusion", "fusion error"). The bridge counts such a refusal as nothing written, replays the write,
then answers 409, only if it has the form of a refusal GreyCat answers before it commits
(`greycat::refused_before_commit`): a 400 with a JSON `message`. This test provokes real conflicts and checks that
form: the status, the content type and the body as GreyCat writes them.

Two ways of provoking the conflict, each bounded in time:
- a removal against the background tidying (`load_api::tidy` in a loop), as in test_integration_concurrent_actions.py;
- SPARQL updates of the same graph from four threads at once.

Conditions: GreyCat installed in ../server/bin. The server listens on a free port, never 8080.
"""
import json
import threading
import time
import urllib.error
import urllib.request

import pytest

import common
from test_integration_loading import fresh

ROUNDS_SECONDS = 20


@pytest.fixture(scope="module")
def greycat(tmp_path_factory):
    from test_integration_loading import running_greycat
    yield from running_greycat(tmp_path_factory, client_class=common.GreyCat)


def raw(client, fn, args):
    """(status, content type, raw body) of a call, exactly as GreyCat answers it; (200, …) when it succeeds."""
    request = urllib.request.Request(f"{client.url}/{fn}", data=json.dumps(args).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "Authorization": client.token})
    try:
        with urllib.request.urlopen(request, timeout=60) as answer:
            return answer.status, answer.headers.get("Content-Type"), answer.read().decode(errors="replace")
    except urllib.error.HTTPError as error:
        return error.code, error.headers.get("Content-Type"), error.read().decode(errors="replace")


def kept(errors, target):
    """`target`, run in a thread: its exception (GreyCat stopped, a call past its 60 s) is kept in `errors` instead of
    ending the thread silently, where the test would only see too few conflicts."""
    def run(*args):
        try:
            target(*args)
        except BaseException as error:  # noqa: BLE001 (raised again by the test, `raised`)
            errors.append(error)
    return run


def raised(errors):
    """Raises the first exception a thread kept, once every thread has ended."""
    if errors:
        raise errors[0]


def conflicts(answers):
    """The refused answers that carry one of GreyCat's two conflict forms, anywhere in their body."""
    return [answer for answer in answers if answer[0] != 200 and common.conflicting(answer[2])]


def held(found):
    """Every conflict has the form of a refusal GreyCat answers before it commits: 400, JSON, and a `message` that
    starts with one of the two forms, with an empty `stack`."""
    for status, kind, body in found:
        assert status == 400, (status, kind, body)
        assert (kind or "").startswith("application/json"), (status, kind, body)
        refused = json.loads(body)
        assert refused["message"].startswith(common.CONFLICT_FORMS), (status, kind, body)
        assert refused.get("stack") == [], (status, kind, body)


def shown(name, answers):
    """The measurement, in the output of the test: each distinct form once, with its count."""
    forms = {}
    for status, kind, body in conflicts(answers):
        key = (status, kind, body[:400])
        forms[key] = forms.get(key, 0) + 1
    others = sorted({(status, body[:120]) for status, _, body in answers
                     if status != 200 and not common.conflicting(body)})
    print(f"{name}: {len(answers)} calls, conflicts {sum(forms.values())}")
    for (status, kind, body), count in forms.items():
        print(f"  {count} x HTTP {status}, Content-Type {kind}: {body}")
    for status, body in others:
        print(f"  other refusal: HTTP {status}: {body}")


# up to ROUNDS_SECONDS (20 s) of writes to meet the conflict, plus the start of the module's GreyCat
@pytest.mark.timeout(120)
def test_a_removal_against_the_tidying_is_refused_as_a_400_with_a_json_message(greycat):
    graph = "nc_tidying"
    fresh(greycat, graph)
    greycat.call("load_api::ingest", [graph, ["<e:Nantes> <e:country> <e:France> ."]])
    stop = threading.Event()

    errors = []

    def tidy():
        while not stop.is_set():
            raw(greycat, "load_api::tidy", [graph])

    thread = threading.Thread(target=kept(errors, tidy))
    thread.start()
    answers = []
    try:
        deadline = time.time() + ROUNDS_SECONDS
        i = 0
        while time.time() < deadline and len(conflicts(answers)) < 5:
            line = f"<e:Lyon{i}> <e:type> <e:City> ."
            answers.append(raw(greycat, "load_api::ingest", [graph, [line]]))
            answers.append(raw(greycat, "load_api::remove_triples", [graph, [line]]))
            i += 1
    finally:
        stop.set()
        thread.join(timeout=60)
    raised(errors)
    shown("removal against the tidying", answers)
    found = conflicts(answers)
    assert found, f"no conflict in {ROUNDS_SECONDS} s: the test proves nothing"
    held(found)


# up to ROUNDS_SECONDS (20 s) of updates from four threads, to meet the conflict
@pytest.mark.timeout(120)
def test_updates_of_one_graph_at_once_are_refused_as_a_400_with_a_json_message(greycat):
    graph = "<urn:nc:updates>"
    answers, lock, errors = [], threading.Lock(), []
    deadline = time.time() + ROUNDS_SECONDS

    def writer(number):
        i = 0
        while time.time() < deadline:
            with lock:
                if len(conflicts(answers)) >= 5:
                    return
            text = f"INSERT DATA {{ GRAPH {graph} {{ <urn:s{number}-{i}> <urn:p> {i} }} }}"
            answer = raw(greycat, "sparql_api::update", [text, False, f"nc{number}x{i}", None, None])
            with lock:
                answers.append(answer)
            i += 1

    threads = [threading.Thread(target=kept(errors, writer), args=(number,)) for number in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=ROUNDS_SECONDS + 60)
    raised(errors)
    shown("updates of one graph at once", answers)
    found = conflicts(answers)
    assert found, f"no conflict in {ROUNDS_SECONDS} s: the test proves nothing"
    held(found)

