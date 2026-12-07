"""End-to-end loads against a real local GreyCat (port 8080): loader runs in any order, with any setting, and edits
between two runs, end with a correct graph and correct indexes.
A value holding a noncharacter is stored the same way by both loads, and the loader checks the files against the
manifest's fingerprint. The manifest is built by bulk_sort.words_into. No real data."""
import io
import json
import random
import time
import urllib.error

import pytest

import bulk_load
import bulk_sort
import common
from test_integration_loading import CutAfter, fresh, greycat, load, opener  # noqa: F401

P = "<e:label>"


def sort(tmp_path_factory, nt, words=True):
    out, work = tmp_path_factory.mktemp("sorted"), tmp_path_factory.mktemp("work")
    manifest = bulk_sort.sort_all(bulk_sort.triples(io.BytesIO(nt)), out, work, log=lambda _: None)
    if words:
        bulk_sort.words_into(manifest, out / "values.gz", out / "words.gz", work)
    return out, manifest


def written(greycat, fn, args):
    """A one-by-one write, made the way an honest client makes it: replayed if GreyCat refuses it as a conflicting
    write with another write to the same graph ("fusion"), background tidying included. GreyCat then refuses the whole
    write: nothing of it is written, and the same write is sent again (`bulk_load.retry_on_conflict`, the bridge's
    replay). Any other error stops the test."""
    return bulk_load.retry_on_conflict(lambda: greycat.call(fn, args))


def rows(greycat, graph, s, p, o):
    page = greycat.call("sparql_api::match", [graph, s, p, o, 0, 1000])
    return sorted((r["s"], r["p"], r["o"]) for r in page["rows"])


def test_a_value_with_a_noncharacter_is_stored_the_same_way_by_both_loads(greycat, tmp_path_factory, tmp_path):
    """Oxigraph writes U+FFFE and U+FFFF escaped (\\uFFFE), GreyCat keeps them raw: the bulk-loaded value must have
    the form GreyCat computes when it is searched for, added or removed."""
    nt = '<e:s> <e:label> "a￾b" .\n<e:s> <e:label> "control" .\n'.encode()
    files = sort(tmp_path_factory, nt, words=False)
    fresh(greycat, "lo_sorted")
    fresh(greycat, "lo_one_by_one")
    stats, _ = load(greycat, "lo_sorted", files, tmp_path)
    assert bulk_load.check(stats, files[1]) == []
    greycat.call("load_api::ingest", ["lo_one_by_one", nt.decode().splitlines()])
    asked = '"a\\uFFFEb"'
    one_by_one = rows(greycat, "lo_one_by_one", None, P, asked)
    sorted_load = rows(greycat, "lo_sorted", None, P, asked)
    by_subject = rows(greycat, "lo_sorted", "<e:s>", P, asked)
    stored = [o for _, _, o in rows(greycat, "lo_sorted", "<e:s>", None, None)]
    print("one by one:", one_by_one, "; bulk loaded, by value:", sorted_load, "; bulk loaded, by subject:", by_subject,
          "; stored:", [o.encode("unicode_escape") for o in stored])
    # the same value added through SPARQL to the bulk-loaded graph: a duplicate if the two forms differ
    added = greycat.call("load_api::ingest", ["lo_sorted", ['<e:s> <e:label> "a￾b" .']])
    print("the same triple added to the bulk-loaded graph:", added)
    assert len(one_by_one) == 1
    assert sorted_load == one_by_one and by_subject == one_by_one
    assert added["added"] == 0


DATA = """<e:Nantes> <e:label> "Nantes la belle"@fr .
<e:Nantes> <e:label> "Naoned"@br .
<e:Nantes> <e:country> <e:France> .
<e:Nantes> <e:type> <e:City> .
<e:Paris> <e:label> "Paris"@fr .
<e:Paris> <e:name> "Paris"@fr .
<e:Paris> <e:country> <e:France> .
<e:Paris> <e:type> <e:City> .
<e:Lyon> <e:label> "Lyon la belle"@fr .
<e:Lyon> <e:country> <e:France> .
<e:Lyon> <e:pop> "522000"^^<http://www.w3.org/2001/XMLSchema#integer> .
<e:France> <e:capital> <e:Paris> .
<e:France> <e:label> "France"@fr .
<e:France> <e:label> "Frankreich"@de .
""".encode()


def expected_triples():
    return sorted(tuple(x.decode() for x in t) for t in bulk_sort.triples(io.BytesIO(DATA)))


def words_found(greycat, graph, words, lang):
    query = f'SELECT ?s {{ GRAPH <urn:graph:{graph}> {{ ?s <urn:greycat:words> "{words}"@{lang} }} }}'
    import json
    answer = json.loads(greycat.call("sparql_api::query", [query, True, None, None]))
    return sorted(b["s"]["value"] for b in answer["results"]["bindings"])


def whole(greycat, graph, files):
    """Everything a loaded graph must return: its triples, each value through its index, each predicate through its
    own, no subject listed twice, and the words."""
    triples = expected_triples()
    problems = []
    if rows(greycat, graph, None, None, None) != triples:
        problems.append("triples")
    for s, p, o in triples:
        if o.startswith('"'):
            want = sorted(t for t in triples if t[1] == p and t[2] == o)
            got = rows(greycat, graph, None, p, o)
            if got != want:
                problems.append(f"value index {p} {o}: {got}")
    for p in sorted({t[1] for t in triples}):
        got = rows(greycat, graph, None, p, None)
        if got != sorted(t for t in triples if t[1] == p):
            problems.append(f"predicate index {p}: {len(got)} rows")
    if words_found(greycat, graph, "belle", "fr") != ["e:Lyon", "e:Nantes"]:
        problems.append(f"words: {words_found(greycat, graph, 'belle', 'fr')}")
    progress = greycat.call("bulk_api::bulk_progress", [graph])
    problems += bulk_load.check_passes(progress, files[1], True)
    problems += bulk_load.check(greycat.call("load_api::stats", [graph]), files[1], True)
    return problems


@pytest.fixture(scope="module")
def files(tmp_path_factory):
    return sort(tmp_path_factory, DATA)


# The two long tests of the module each sit in a class: pytest-xdist (--dist loadscope, scripts/verify.sh) makes each
# class a unit of its own, which may run on another process than the rest of the module, where the GreyCat of the
# module is started again; the two classes may also share a process. Each case loads its own graph. In the module,
# the 40 cases of each take about 86 s and 101 s on GreyCat 8.4.666 and a 16-core Linux x86_64 runner.
class TestRunsInAnyOrder:
    @pytest.mark.parametrize("seed", range(40))
    def test_runs_in_any_order_with_any_setting_end_with_a_correct_graph(self, greycat, files, tmp_path, seed):
        runs_in_any_order(greycat, files, tmp_path, seed)


def runs_in_any_order(greycat, files, tmp_path, seed):
    """Loader runs in a random order: LOAD_WORDS, RELOAD_VALUE_KEYS, RELOAD_WORDS settings, a cut after any number of slices,
    slice size. A last full run, then everything is read back."""
    rng = random.Random(seed)
    graph = f"lo_order_{seed}"
    fresh(greycat, graph)
    log_rows, story = [], []
    for _ in range(rng.randint(1, 5)):
        settings = {"words": rng.random() < 0.4, "redo_keys": rng.random() < 0.4, "redo_words": rng.random() < 0.4,
                    "size": rng.choice([1, 2, 3, 5, 100]), "cut_after": rng.choice([None, 0, 1, 2, 4, 7, 12, 20])}
        story.append(settings)
        try:
            load(greycat, graph, files, tmp_path, rows=log_rows if rng.random() < 0.7 else [], **settings)
        except CutAfter:
            pass
    load(greycat, graph, files, tmp_path, rows=log_rows, words=True)
    problems = whole(greycat, graph, files)
    assert problems == [], story
    # one more run with everything: nothing changes
    load(greycat, graph, files, tmp_path, rows=log_rows, words=True, redo_keys=True, redo_words=True)
    assert whole(greycat, graph, files) == [], story


X_VALUE = '<e:Paris> <e:label> "Paname la belle"@fr .'
X_LINK = "<e:Lyon> <e:type> <e:City> ."
T_VALUE = '<e:Paris> <e:label> "Paris"@fr .'
T_LINK = "<e:Nantes> <e:country> <e:France> ."


class TestEditsBetweenRuns:
    @pytest.mark.parametrize("seed", range(40))
    def test_edits_between_runs_never_leave_a_wrong_index(self, greycat, files, tmp_path, seed):
        edits_between_runs(greycat, files, tmp_path, seed)


def edits_between_runs(greycat, files, tmp_path, seed):
    """Between two loader runs, triples are added or removed one by one. The manifest sometimes changes how the
    indexes are built (value_key, word_split), which makes the loader empty and reload them for real.
    At the end, the graph is put back as its sorted files describe it, reloaded and read back; then a value is added:
    it must be found by its value and by its words."""
    rng = random.Random(1000 + seed)
    graph = f"lo_edits_{seed}"
    fresh(greycat, graph)
    out, manifest = files
    load(greycat, graph, files, tmp_path, words=rng.random() < 0.7)
    held = {X_VALUE: False, X_LINK: False, T_VALUE: True, T_LINK: True}
    story = []
    variant = 0
    for _ in range(rng.randint(2, 8)):
        if rng.random() < 0.6:
            line = rng.choice(list(held))
            written(greycat, "load_api::remove_triples" if held[line] else "load_api::ingest", [graph, [line]])
            held[line] = not held[line]
            story.append(("removal" if not held[line] else "addition", line))
        else:
            if rng.random() < 0.5:
                variant += 1
            m = {**manifest, "value_key": 1 + variant, "word_split": manifest["word_split"] + variant}
            settings = {"words": rng.random() < 0.5, "redo_keys": rng.random() < 0.6, "redo_words": rng.random() < 0.6,
                        "cut_after": rng.choice([None, None, 0, 1, 3])}
            story.append((variant, settings))
            try:
                load(greycat, graph, (out, m), tmp_path, **settings)
            except CutAfter:
                story.append("cut")
            except Exception as e:  # noqa: BLE001, emptying refused on an edited graph
                story.append(f"refused: {type(e).__name__}")
    # the graph becomes that of its sorted files again
    for line, start in ((X_VALUE, False), (X_LINK, False), (T_VALUE, True), (T_LINK, True)):
        if held[line] != start:
            written(greycat, "load_api::remove_triples" if held[line] else "load_api::ingest", [graph, [line]])
    written(greycat, "load_api::tidy", [graph])
    m = {**manifest, "value_key": 1 + variant, "word_split": manifest["word_split"] + variant}
    load(greycat, graph, (out, m), tmp_path, words=True, redo_keys=True, redo_words=True)
    problems = whole(greycat, graph, (out, m))
    assert problems == [], story
    written(greycat, "load_api::ingest", [graph, [X_VALUE]])
    found = rows(greycat, graph, None, "<e:label>", '"Paname la belle"@fr')
    assert found == [("<e:Paris>", "<e:label>", '"Paname la belle"@fr')], story
    assert "e:Paris" in words_found(greycat, graph, "paname", "fr"), story
    assert words_found(greycat, graph, "belle", "fr") == ["e:Lyon", "e:Nantes", "e:Paris"], story


def status_of(greycat, task):
    """The status of a background task; fails plainly if GreyCat no longer knows it (`task_states` gives null)."""
    state = greycat.call("load_api::task_states", [[task]])[0]
    assert state is not None, f"task {task} unknown to GreyCat: lost, or GreyCat restarted while it ran"
    return state["status"]


def running(greycat, fn, args, task_class="large", wait=120):
    """Starts `fn` as a background task, as `call_task` does, and returns its number once GreyCat says it is running,
    `wait` seconds at most. Fails if the task ends before it is seen running."""
    task = common.post(f"{greycat.url}/{fn}", json.dumps(args).encode(), greycat.token, 300, {"task": task_class})["task_id"]
    deadline = time.time() + wait
    while (status := status_of(greycat, task)) == "waiting":
        assert time.time() < deadline, f"task {task} ({fn}) still waiting after {wait} s"
        time.sleep(0.01)
    assert status == "running", f"task {task} ({fn}) {status} before it was seen running"
    return task


def ended(greycat, task, wait=120, result_wait=60):
    """The result of a background task once it has ended (`wait` seconds at most), or the message of its refusal. A
    task refused at the end shows "error" a moment before GreyCat writes its result: the result is read again while it
    is missing (404), empty or null, `result_wait` seconds at most."""
    deadline = time.time() + wait
    while (status := status_of(greycat, task)) in ("waiting", "running"):
        assert time.time() < deadline, f"task {task} still {status} after {wait} s"
        time.sleep(0.05)
    deadline = time.time() + result_wait
    while True:
        try:
            result = greycat.get(f"files/{greycat.user}/tasks/{task}/result.gcb?json")
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise
            result = None
        except ValueError:
            # an empty body, not JSON yet
            result = None
        if result is not None or time.time() > deadline:
            break
        time.sleep(0.05)
    return result if status == "ended" else str(result.get("message") if isinstance(result, dict) else result)


# With the start of the module's GreyCat, this test can pass the suite's 30 s per test on a loaded machine, and take
# several times longer when many runs share the processors.
@pytest.mark.timeout(240)  # 60,000 links added, removed, then removed again on the replay
def test_a_removal_in_conflict_with_tidying_is_refused_whole_and_passes_when_replayed(greycat):
    """Removing a link whose incoming side waits in the queue first tidies its neighbourhood's queue, and writes the
    tidying turn number (`Graph.tidy_turn`): a tidying that overlaps this removal is refused, or the removal is
    ("incompatible fusion, field=graph::Graph::tidy_turn"). Background tidying runs every five seconds: under load,
    it can conflict with the removal of a single triple. GreyCat refuses the whole write and says nothing is written:
    a client replays it (`written`, the bridge's
    replay). Here tidying is requested by hand during a long removal, so as not to depend on the clock; the graph is
    being loaded, so that background tidying does not touch it.
    The tidying is sent once GreyCat runs the removal, a background task: the removal first files the whole queue,
    the tidying's own work, then takes the 60,000 links off. Sent as two direct calls at once, the tidying could end
    before the removal begins, and both would pass."""
    graph = "lo_conflicting_removal"
    fresh(greycat, graph)
    greycat.call("load_api::begin_load", [graph])
    links = [f"<e:s{i}> <e:p> <e:o{i}> ." for i in range(60000)]
    assert greycat.call("load_api::ingest", [graph, links], 600)["added"] == len(links)
    outcome = {}
    removal = running(greycat, "load_api::remove_triples", [graph, links])
    try:
        outcome["tidying"] = greycat.call("load_api::tidy", [graph], 600)
    except urllib.error.HTTPError as e:
        outcome["tidying"] = bulk_load.said(e)
    removed = ended(greycat, removal)
    outcome["removal"] = removed["removed"] if isinstance(removed, dict) else removed
    print(outcome)
    refused = [what for what, said in outcome.items() if isinstance(said, str)]
    assert len(refused) == 1 and "incompatible fusion" in outcome[refused[0]] and "tidy_turn" in outcome[refused[0]], \
        f"the tidying and the removal did not overlap, or were refused for another reason: {outcome}"
    # replayed, the refused write passes, and the graph is correct
    if refused == ["removal"]:
        assert written(greycat, "load_api::remove_triples", [graph, links])["removed"] == len(links)
    else:
        written(greycat, "load_api::tidy", [graph])
    greycat.call("load_api::end_load", [graph])
    stats = greycat.call("load_api::stats", [graph])
    fresh(greycat, graph)
    assert stats["links"] == 0 and stats["values"] == 0, stats


def test_the_loader_checks_the_files_against_the_manifests_fingerprint(greycat, tmp_path_factory, tmp_path):
    """A new sort uploaded to the same place and cut short: terms.gz, dictionary.gz and values.gz are the new
    ones, the rest and the manifest are the old ones (the upload order of bulk_sort.main). The manifest carries the
    fingerprint of the old content: if nobody recomputed it, the loader would load the mixture and call it compliant."""
    import shutil
    old = sort(tmp_path_factory, DATA, words=False)
    new = sort(tmp_path_factory, DATA.replace(b'"Paris"@fr', b'"Paname"@fr'), words=False)
    for name in ("terms.gz", "dictionary.gz", "values.gz"):
        shutil.copy(new[0] / name, old[0] / name)
    mixed, manifest = old
    assert bulk_sort.data_digest(mixed) != manifest["fingerprint"]
    fresh(greycat, "lo_mixture")
    refused = False
    try:
        stats, _ = load(greycat, "lo_mixture", (mixed, manifest), tmp_path)
    except Exception as e:  # noqa: BLE001
        refused = True
        print("refused:", e)
    if not refused:
        gaps = bulk_load.check(stats, manifest) + bulk_load.check_passes(greycat.call("bulk_api::bulk_progress", ["lo_mixture"]), manifest)
        by_subject = rows(greycat, "lo_mixture", "<e:Paris>", "<e:label>", None)
        by_value = rows(greycat, "lo_mixture", None, "<e:label>", '"Paname"@fr')
        print("differences seen by the loader:", gaps, "; stored value:", by_subject, "; found by its value:", by_value)
    assert refused
