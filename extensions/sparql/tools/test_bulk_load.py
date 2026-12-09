import contextlib
import gzip
import hashlib
import io
import json

import pytest

import bulk_load
import common
import bulk_sort


def test_slices_keep_every_line_in_order():
    assert [list(s) for s in bulk_load.slices([b"a", b"b", b"c", b"d", b"e"], 2)] == [[b"a", b"b"], [b"c", b"d"], [b"e"]]
    assert list(bulk_load.slices([], 2)) == []


def run(lines, rows, size=2):
    sent, log = [], []

    def send(index, slice_lines, before):
        slice_lines = list(slice_lines)
        sent.append((index, slice_lines, before))
        return len(slice_lines)

    total = bulk_load.load_pass("links", lines, send, rows, log.append, size=size, clock=lambda: 0)
    return total, sent, log


def test_load_pass_sends_every_slice_and_logs_it():
    total, sent, log = run([b"1", b"2", b"3"], [])
    assert total == 3
    assert sent == [(0, [b"1", b"2"], 0), (1, [b"3"], 2)]
    assert [(r["pass"], r["slice"], r["lines"]) for r in log] == [("links", 0, 2), ("links", 1, 1)]


def test_load_pass_resumes_after_the_logged_slices():
    rows = [{"pass": "terms", "slice": "0", "lines": "9"}, {"pass": "links", "slice": "0", "lines": "2"}]
    total, sent, log = run([b"1", b"2", b"3", b"4", b"5"], rows)
    assert total == 5
    assert sent == [(1, [b"3", b"4"], 2), (2, [b"5"], 4)]
    assert [r["slice"] for r in log] == [1, 2]


def test_load_pass_does_nothing_when_the_pass_is_done():
    rows = [{"pass": "links", "slice": "0", "lines": "2"}, {"pass": "links", "slice": "1", "lines": "1"}]
    assert run([b"1", b"2", b"3"], rows) == (3, [], [])


class FakeGreyCat:
    def __init__(self, written=None):
        self.calls, self.files, self.deleted, self.written = [], {}, [], written

    def put_file(self, path, data, size=None):
        self.files[path] = data.read()
        assert size == len(self.files[path])
        return f"automate/{path}"

    def call_task(self, fn, args, task_class):
        self.calls.append((fn, args, task_class))
        lines = self.files[args[1].removeprefix("automate/")].count(b"\n")
        return {"lines": lines if self.written is None else self.written, "next": 0}

    def delete_file(self, path):
        self.deleted.append(path)


def test_sender_uploads_calls_the_task_and_cleans_up(tmp_path):
    gc = FakeGreyCat()
    send = bulk_load.sender(gc, "g", "terms", "bulk_api::bulk_terms", tmp_path, "large")
    assert send(3, iter([b"<e:a>", b"<e:b>"]), 40) == 2
    assert gc.files == {"import/g_terms": b"<e:a>\n<e:b>\n"}
    assert gc.calls == [("bulk_api::bulk_terms", ["g", "automate/import/g_terms", 40], "large")]
    assert gc.deleted == ["import/g_terms"]
    assert list(tmp_path.iterdir()) == []


def test_sender_tells_every_pass_how_many_lines_are_already_written(tmp_path):
    """Each slice goes with the number of lines already written, for every pass: otherwise two loaders could write
    the incoming links twice."""
    for name, fn in (("links", "bulk_api::bulk_links"), ("incoming", "bulk_api::bulk_incoming"), ("words", "bulk_api::bulk_words")):
        gc = FakeGreyCat()
        bulk_load.sender(gc, "g", name, fn, tmp_path)(0, iter([b"1\t2\t3"]), 7)
        assert gc.calls[0][1] == ["g", f"automate/import/g_{name}", 7]


def test_two_loaders_do_not_share_the_file_they_upload(tmp_path):
    """One loader must never delete the file that another is having GreyCat read."""
    gc = FakeGreyCat()
    bulk_load.sender(gc, "g", "links", "bulk_api::bulk_links", tmp_path, token="aaaa")(0, iter([b"1\t2\t3"]), 0)
    bulk_load.sender(gc, "g", "links", "bulk_api::bulk_links", tmp_path, token="bbbb")(0, iter([b"1\t2\t4"]), 1)
    assert sorted(gc.files) == ["import/g_links_aaaa", "import/g_links_bbbb"]
    assert gc.deleted == ["import/g_links_aaaa", "import/g_links_bbbb"]
    assert list(tmp_path.iterdir()) == []


def held_run(lines, rows, held, size=2):
    sent, log = [], []

    def send(index, slice_lines, before):
        slice_lines = list(slice_lines)
        sent.append((index, slice_lines, before))
        return len(slice_lines)

    total = bulk_load.load_pass("links", lines, send, rows, log.append, size=size, clock=lambda: 0, held=held)
    return total, sent


def test_load_pass_resumes_where_greycat_stands_not_where_the_log_stands():
    lines = [b"1", b"2", b"3", b"4", b"5"]
    one_slice = [{"pass": "links", "slice": "0", "lines": "2"}]
    # the automation was cut before logging the second slice, which GreyCat did finish
    # (the slice number follows what GreyCat holds, two slices of two lines, not the number of lines in the log)
    assert held_run(lines, one_slice, held=4) == (5, [(2, [b"5"], 4)])
    # the storage was restored to a state older than the log: the load restarts from what it holds, slice 0
    assert held_run(lines, one_slice, held=0) == (5, [(0, [b"1", b"2"], 0), (1, [b"3", b"4"], 2), (2, [b"5"], 4)])
    # everything is written: nothing is sent, even with an empty log
    assert held_run(lines, [], held=5) == (5, [])
    # resuming does not depend on the slice size
    assert held_run(lines, [], held=3, size=10) == (5, [(1, [b"4", b"5"], 3)])


def test_plan_follows_what_greycat_says_about_the_graph():
    every = ["terms", "dictionary", "values", "links", "incoming", "predicates", "keys"]
    # a new graph or one under way: every pass, and the words if requested
    assert bulk_load.plan(EMPTY_COUNTS, words=False) == every
    assert bulk_load.plan(said(), words=True) == [*every, "words"]
    # a finished load: no more graph passes, only the words if requested and not yet finished
    assert bulk_load.plan(said(finished=True), words=False) == []
    assert bulk_load.plan(said(finished=True, words_finished=False), words=True) == ["words"]
    assert bulk_load.plan(said(finished=True, words_finished=True), words=True) == []
    # a graph whose load was declared finished once, its value index emptied: that pass alone
    assert bulk_load.plan(said(loaded=True), words=False) == ["keys"]


def test_held_lines_reads_the_count_of_a_pass():
    progress = said(terms=9, incoming=6)
    assert (bulk_load.held_lines(progress, "terms"), bulk_load.held_lines(progress, "incoming"),
            bulk_load.held_lines(progress, "keys")) == (9, 6, 0)
    assert set(bulk_load.PROGRESS) == {name for name, _, _ in (*bulk_load.PASSES, bulk_load.WORDS_PASS, bulk_load.OBJECTS_PASS)}


class Answers:
    """A GreyCat that returns `answer` to every call."""

    def __init__(self, answer):
        self.answer = answer

    def call(self, fn, args=(), timeout=0):
        return self.answer


@pytest.mark.parametrize("field", sorted(bulk_load.PROGRESS_FIELDS))
def test_a_field_missing_from_bulk_progress_stops_the_loader_and_names_it(field):
    """Fail fast. A counter missing from the answer of bulk_api::bulk_progress, which returns them all, would otherwise
    count as 0: the pass would restart from its first line, a proof from its beginning, with nothing in the log to show
    it. Every field of the answer is required on arrival, with its type."""
    assert bulk_load.progress_of(Answers(dict(EMPTY_COUNTS)), "g") == EMPTY_COUNTS
    partial = {k: v for k, v in EMPTY_COUNTS.items() if k != field}
    with pytest.raises(bulk_load.Stop, match=f"field {field} missing from the answer of bulk_api::bulk_progress: check"):
        bulk_load.progress_of(Answers(partial), "g")
    wrong = {**EMPTY_COUNTS, field: "0"}
    with pytest.raises(bulk_load.Stop, match=f"field {field} of the answer of bulk_api::bulk_progress: expected .*, got '0'"):
        bulk_load.progress_of(Answers(wrong), "g")


@pytest.mark.parametrize("field", sorted(common.GRAPH_STATS))
def test_a_field_missing_from_the_stats_stops_the_loader_and_names_it(field):
    """The same check for load_api::stats: read with a default, a missing `edited` would pass for false, a missing
    `resources` for 0. An absent graph returns null: the loader reports it, instead of a Python error."""
    assert bulk_load.stats_of(Answers(dict(STATS)), "g") == STATS
    with pytest.raises(bulk_load.Stop, match=f"field {field} missing from the answer of load_api::stats"):
        bulk_load.stats_of(Answers({k: v for k, v in STATS.items() if k != field}), "g")
    with pytest.raises(bulk_load.Stop, match="load_api::stats returned None instead of its fields: check that the graph exists"):
        bulk_load.stats_of(Answers(None), "g")


def test_sender_leaves_the_file_of_a_task_that_is_still_running(tmp_path):
    """When the timeout is exceeded, the file of a task that is still running is not deleted."""
    class Slow(FakeGreyCat):
        def call_task(self, fn, args, task_class):
            raise common.TaskLate("task 7 still running after 7200 s")

    gc = Slow()
    with pytest.raises(bulk_load.Stop, match="wait for it to finish"):
        bulk_load.sender(gc, "g", "links", "bulk_api::bulk_links", tmp_path)(0, iter([b"1\t2\t3"]), 0)
    assert gc.deleted == []


def test_sender_cleans_up_when_the_task_fails(tmp_path):
    class Broken(FakeGreyCat):
        def call_task(self, fn, args, task_class):
            raise RuntimeError("task in error")

    gc = Broken()
    with pytest.raises(RuntimeError):
        bulk_load.sender(gc, "g", "links", "bulk_api::bulk_links", tmp_path)(0, iter([b"1\t2\t3"]), 0)
    assert gc.deleted == ["import/g_links"]


def test_sender_stops_when_greycat_wrote_another_count(tmp_path):
    send = bulk_load.sender(FakeGreyCat(written=1), "g", "links", "bulk_api::bulk_links", tmp_path)
    with pytest.raises(bulk_load.Stop):
        send(0, iter([b"1\t2\t3", b"1\t2\t4"]), 0)


def test_check_lists_the_differences_from_the_manifest():
    manifest = {"addresses": 10, "triples": 10, "values": 4, "links": 6}
    stats = {**STATS, "resources": 10, "triples": 10, "values": 4, "links": 6, "tidied": 6}
    assert bulk_load.check(stats, manifest) == []
    assert bulk_load.check({**stats, "tidied": 5, "resources": 9}, manifest) == ["resources: 9 instead of 10",
                                                                               "tidied: 5 instead of 6"]
    # more addresses than the set, left by undone writes, are not a difference (the proof accepted them because they
    # carry nothing); one more triple still is
    assert bulk_load.check({**stats, "resources": 11}, manifest) == [] and bulk_load.extra_terms({**stats, "resources": 11}, manifest) == 1
    assert bulk_load.check({**stats, "resources": 11, "triples": 11}, manifest) == ["triples: 11 instead of 10"]
    assert bulk_load.extra_terms(stats, manifest) == 0


def test_check_passes_compares_every_pass_with_the_manifest():
    """The final check also compares the index counts with the manifest."""
    manifest = {"addresses": 10, "values": 4, "links": 6, "predicate_pairs": 8, "keys": 4, "value_key": 1, "words": 5}
    progress = said(terms=10, dictionary=10, values=4, links=6, incoming=6, predicates=8, value_keys=4, finished=True,
                    counted=["dictionary", "values", "links", "incoming", "predicates", "value_keys", "words"])
    assert bulk_load.check_passes(progress, manifest) == []
    # one index written twice, another halfway: the graph counters do not see it, the pass counts do
    assert bulk_load.check_passes({**progress, "incoming": 12, "value_keys": 3}, manifest) == [
        "pass incoming: 12 lines instead of 6", "pass value_keys: 3 lines instead of 4"]
    # the word index is only compared if it is requested
    assert bulk_load.check_passes(progress, manifest, words=True) == ["pass words: 0 lines instead of 5"]
    assert bulk_load.check_passes({**progress, "words": 5}, manifest, words=True) == []
    # a manifest without these counts: nothing to compare for them
    assert bulk_load.check_passes(progress, {"addresses": 10, "values": 4, "links": 6, "value_key": 1}) == []


def test_the_value_key_reset_is_decided_from_greycat_not_from_the_log():
    """The value key reset is decided from what GreyCat holds: an old log that contains the value key pass does not
    prevent it."""
    manifest = {"keys": 100, "value_key": 1}
    # finished graph, complete index made another way than the manifest announces: it is emptied
    assert bulk_load.keys_to_reset(said(value_keys=100, finished=True), manifest)[0]
    # index emptied and half reloaded, loader started again: it resumes, without emptying again
    reset, why = bulk_load.keys_to_reset(said(value_keys=40, finished=False, value_keys_made=1), manifest)
    assert not reset and "40 lines" in why
    # index emptied, nothing written yet: emptying again costs nothing
    assert bulk_load.keys_to_reset(said(value_keys=0, finished=False), manifest)[0]


def test_the_stamp_of_a_sorted_set_follows_its_content():
    """The stamp that binds a graph to its sorted set is computed from the content fingerprint, and from it alone: not
    from the manifest's counts, index counts included."""
    stamp = bulk_load.stamp_of(MANIFEST)
    assert 0 < stamp < 2 ** 62
    # the same set completed by the word index, or with indexes rebuilt with other counts: same stamp
    assert bulk_load.stamp_of({**MANIFEST, "seconds": 99, "words": 12, "word_split": 3}) == stamp
    assert bulk_load.stamp_of({**MANIFEST, "keys": 2, "predicate_pairs": 7, "value_key": 2}) == stamp
    # other data with the same counts: another stamp
    other = {**MANIFEST["hashes"], "values.gz": "0" * 32}
    assert bulk_load.stamp_of({**MANIFEST, "hashes": other, "fingerprint": bulk_sort.data_of(other)}) != stamp


def test_the_word_index_reset_follows_the_same_rule():
    manifest = {"words": 50, "value_key": 1}
    assert bulk_load.words_to_reset(said(words=50, words_finished=True), manifest)[0]
    assert bulk_load.words_to_reset(said(words=0, words_finished=True), manifest)[0]
    reset, why = bulk_load.words_to_reset(said(words=20, words_finished=False), manifest)
    assert not reset and "20 lines" in why
    # the reload under way was started with another word splitting: it is emptied, not resumed
    split = {**manifest, "word_split": 6}
    assert bulk_load.words_to_reset(said(words=20, words_finished=False, words_made=5), split)[0]
    assert not bulk_load.words_to_reset(said(words=20, words_finished=False, words_made=6), split)[0]
    assert bulk_load.words_to_reset(said(words=0, words_finished=False), manifest)[0]


def test_check_wants_both_indexes_declared_complete():
    manifest = {"addresses": 1, "triples": 1, "values": 1, "links": 0}
    stats = {**STATS, "resources": 1, "triples": 1, "values": 1, "links": 0, "tidied": 0, "values_indexed": False}
    assert bulk_load.check(stats, manifest) == ["values_indexed: False instead of True"]


def test_check_wants_the_word_index_only_when_requested():
    manifest = {"addresses": 3, "triples": 4, "values": 2, "links": 2}
    stats = {**STATS, "resources": 3, "triples": 4, "values": 2, "links": 2, "tidied": 2, "words_indexed": False}
    assert bulk_load.check(stats, manifest) == []
    assert bulk_load.check(stats, manifest, words=True) == ["words_indexed: False instead of True"]
    assert bulk_load.WORDS_PASS == ("words", "words.gz", "bulk_api::bulk_words")


def test_plan_sends_everything_to_a_graph_just_created():
    """GreyCat may announce a new, empty graph as "finished": the loader still sends it every pass. The answers below
    are those of bulk_api::bulk_progress."""
    every = ["terms", "dictionary", "values", "links", "incoming", "predicates", "keys"]
    fresh = {**EMPTY_COUNTS, "words_finished": True}
    assert bulk_load.plan(fresh, words=False) == every
    # cut in the middle of the links: every pass stays in the plan, each resumes at its counter
    cut = {**fresh, "terms": 477535, "dictionary": 477535, "values": 1916407, "links": 2314680, "words_finished": False}
    assert bulk_load.plan(cut, words=False) == every
    assert [bulk_load.held_lines(cut, name) for name in every] == [477535, 477535, 1916407, 2314680, 0, 0, 0]
    # a live graph written triple by triple: finished, without counts
    live = {**fresh, "terms": 74704985, "finished": True, "words_finished": True}
    assert bulk_load.plan(live, words=True) == []


# --- check before emptying, proof, pass counts ---------------------------------------------------------------

COUNTS = {"terms": 9, "dictionary": 9, "values": 3, "links": 6, "incoming": 6, "predicates": 8, "keys": 3, "words": 4, "objects": 5}


def file_lines(name, count):
    """The lines of a fake sorted file: `number<TAB>file name`, unique to each file."""
    return b"".join(b"%d\t%s\n" % (i, name.encode()) for i in range(count))


def digests(counts=COUNTS):
    found = {f"{name}.gz": hashlib.sha256(file_lines(name, count)).hexdigest()[:32] for name, count in counts.items()}
    return {"hashes": found, "fingerprint": bulk_sort.data_of(found)}


MANIFEST = {"read": 9, "triples": 9, "duplicates": 0, "addresses": 9, "predicates": 4, "values": 3, "links": 6,
            "predicate_pairs": 8, "keys": 3, "value_key": 1, "words": 4, **digests()}
# The same set, sorted with its object sets: the loader then loads them by default.
MANIFEST_OBJECTS = {**MANIFEST, "objects": 5, "objects_max": bulk_sort.OBJECTS_MAX}
# The whole answer of bulk_api::bulk_progress for a new graph: GreyCat always returns all these fields, and the loader
# stops if one is missing (`progress_of`). The fake GreyCats of the tests start from it.
EMPTY_COUNTS = {"terms": 0, "dictionary": 0, "values": 0, "links": 0, "incoming": 0, "predicates": 0, "value_keys": 0, "words": 0,
                "objects": 0, "finished": False, "words_finished": False, "objects_finished": False, "stamped": False, "counted": [],
                "value_keys_made": 0, "words_made": 0, "adopting": 0, "adopt_terms": 0, "adopt_values": 0, "adopt_links": 0,
                "adopt_incoming": 0, "loaded": False, "sort": 0}
assert set(EMPTY_COUNTS) == set(bulk_load.PROGRESS_FIELDS)


def said(**fields):
    """A whole answer of bulk_api::bulk_progress: that of a new graph, with `fields` changing what is said."""
    return {**EMPTY_COUNTS, **fields}

FINISHED = {**EMPTY_COUNTS, "terms": 9, "dictionary": 9, "values": 3, "links": 6, "incoming": 6, "predicates": 8, "value_keys": 3,
            "words": 4, "finished": True, "words_finished": True, "stamped": True,
            "counted": ["dictionary", "values", "links", "incoming", "predicates", "value_keys", "words"],
            "value_keys_made": 0, "words_made": 0, "loaded": True}
# The whole answer of load_api::stats for the graph of MANIFEST, fully loaded.
STATS = {"resources": 9, "triples": 9, "values": 3, "links": 6, "tidied": 6, "pending": 0, "predicates_indexed": True,
         "values_indexed": True, "words_indexed": True, "objects_indexed": False, "edited": False, "closed": 0}
assert set(common.GRAPH_STATS) <= set(STATS)


FINISHED["sort"] = bulk_load.stamp_of(MANIFEST)


class Refused(Exception):
    pass


class Target:
    """A GreyCat that records the calls in order. `progress`: what bulk_progress returns.
    `refuse`: the functions it refuses (another sorted set, a false proof)."""

    def __init__(self, progress, refuse=()):
        self.progress, self.refuse, self.calls, self.args, self.files, self.emptied = dict(progress), set(refuse), [], {}, {}, set()

    def _note(self, fn, args):
        # holding and reopening the graph surround every load: recorded apart
        if fn not in ("bulk_api::bulk_hold", "bulk_api::bulk_beat", "bulk_api::bulk_open", "bulk_api::bulk_release"):
            self.calls.append(fn)
        self.args.setdefault(fn, []).append(list(args))
        if fn in self.refuse:
            raise Refused(fn)

    def call(self, fn, args=(), timeout=0):
        self._note(fn, args)
        # how an index is built: forgotten when it is emptied, remembered at the announcement that follows
        for name in ("value_keys", "words"):
            if fn == f"bulk_api::bulk_reset_{name}":
                self.progress[f"{name}_made"] = 0
                self.emptied.add(name)
        if fn == "bulk_api::bulk_expect" and args[2] in self.emptied and args[4]:
            self.progress[f"{args[2]}_made"] = args[4]
        if fn == "bulk_api::bulk_progress":
            return dict(self.progress)
        if fn == "load_api::stats":
            return dict(STATS)
        return True

    def put_file(self, path, data, size=None):
        self.files[path] = data.read()
        return f"automate/{path}"

    def call_task(self, fn, args, task_class):
        if len(args) < 2 or not isinstance(args[1], str):
            # a call made as a task because it may take a while (end of proof, end declarations): not a slice
            return self.call(fn, args)
        self._note(fn, args)
        return {"lines": self.files[args[1].removeprefix("automate/")].count(b"\n"), "next": 0}

    def delete_file(self, path):
        pass


def gz_lines(name, count):
    return gzip.compress(file_lines(name, count))


class S3:
    """The Cellar: the manifest, and one sorted file per pass, with the number of lines the manifest announces."""

    def __init__(self, manifest=MANIFEST):
        self.manifest = manifest

    def download_file(self, bucket, key, target):
        name = key.rsplit("/", 1)[-1].removesuffix(".gz")
        if name not in COUNTS:
            # as with botocore: a missing object is an error with code 404 (common.missing_in_cellar)
            error = FileNotFoundError(key)
            error.response = {"Error": {"Code": "404"}}
            raise error
        with open(target, "wb") as f:
            f.write(gz_lines(name, COUNTS[name]))

    def get_object(self, Bucket, Key):
        return {"Body": io.BytesIO(json.dumps(self.manifest).encode())}

    def upload_file(self, *a):
        pass


def run_main(monkeypatch, tmp_path, gc, manifest=MANIFEST, **env):
    for name in ("LOAD_WORDS", "RELOAD_WORDS", "RELOAD_VALUE_KEYS", "DISTRICT_SIZE", "RESULTS_SUBFOLDER", "LOAD_OBJECTS", "RELOAD_OBJECTS"):
        monkeypatch.delenv(name, raising=False)
    for k, v in {"TARGET_GRAPH": "g", "SORTED_SET_PREFIX": "sort/g", "TARGET_NAME": "c", "WORK_DIR": str(tmp_path), **env}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(common, "s3_client", lambda: S3(manifest))
    monkeypatch.setattr(common, "target", lambda: gc)
    return bulk_load.main()


def test_reload_value_keys_does_not_empty_the_index_of_a_graph_bound_to_another_sorted_set(monkeypatch, tmp_path):
    """The fingerprint check comes before the RELOAD_VALUE_KEYS reset. Otherwise the value index would be emptied, then the
    load refused, and the graph would stay without a value index, closed to writes."""
    gc = Target(FINISHED, refuse={"bulk_api::bulk_stamp"})
    with pytest.raises(Refused):
        run_main(monkeypatch, tmp_path, gc, RELOAD_VALUE_KEYS="1", RELOAD_WORDS="1")
    assert "bulk_api::bulk_reset_value_keys" not in gc.calls and "bulk_api::bulk_reset_words" not in gc.calls
    # nothing else was done either: no announcement, no slice, no end declaration
    assert gc.calls == ["load_api::create_graph", "bulk_api::bulk_progress", "bulk_api::bulk_stamp"]


def test_the_stamp_is_checked_before_anything_is_emptied_and_sent_with_the_reset(monkeypatch, tmp_path):
    """The family: the check comes before the action that cannot be undone, and the action carries it itself: GreyCat
    receives the stamp with the reset request, and refuses to empty for another sorted set."""
    gc = Target(FINISHED)
    run_main(monkeypatch, tmp_path, gc, RELOAD_VALUE_KEYS="1", RELOAD_WORDS="1")
    stamp = bulk_load.stamp_of(MANIFEST)
    assert gc.calls.index("bulk_api::bulk_stamp") < gc.calls.index("bulk_api::bulk_reset_value_keys")
    assert gc.calls.index("bulk_api::bulk_stamp") < gc.calls.index("bulk_api::bulk_reset_words")
    assert gc.args["bulk_api::bulk_stamp"] == [["g", stamp]] and not any("adopt" in fn for fn in gc.calls)
    assert gc.args["bulk_api::bulk_reset_value_keys"] == [["g", stamp]] and gc.args["bulk_api::bulk_reset_words"] == [["g", stamp]]
    # a new graph takes the set's stamp
    fresh = {**EMPTY_COUNTS, "finished": False, "words_finished": False, "stamped": False, "counted": []}
    gc = Target(fresh)
    run_main(monkeypatch, tmp_path, gc)
    assert gc.args["bulk_api::bulk_stamp"] == [["g", stamp]] and not any("adopt" in fn for fn in gc.calls)


def test_a_graph_bound_to_no_sorted_set_is_bound_only_with_a_proof(monkeypatch, tmp_path):
    """A graph already loaded and bound to no sorted set (written triple by triple) does not take the first fingerprint
    that comes along, neither on a sample of addresses nor without its links. The loader sends every address, every
    value and every link: GreyCat compares them with its own before binding the graph. If the proof is refused, nothing
    is emptied."""
    old = {**FINISHED, "stamped": False, "sort": 0, "counted": [], "value_keys": 0, "words": 0}
    gc = Target(old, refuse={"bulk_api::bulk_adopt_links"})
    with pytest.raises(Refused):
        run_main(monkeypatch, tmp_path, gc, RELOAD_VALUE_KEYS="1")
    assert "bulk_api::bulk_stamp" not in gc.calls and "bulk_api::bulk_adopt" not in gc.calls
    assert "bulk_api::bulk_reset_value_keys" not in gc.calls
    # the address proof: the whole of terms.gz, with the number already compared and the sorted set's stamp
    stamp = bulk_load.stamp_of(MANIFEST)
    (graph, path, before, given), = gc.args["bulk_api::bulk_adopt_terms"]
    assert (graph, before, given) == ("g", 0, stamp)
    assert gc.files[path.removeprefix("automate/")] == file_lines("terms", 9)
    # the proof accepted: every value and every link too, then the binding to the set, and only then the reset
    gc = Target(old)
    run_main(monkeypatch, tmp_path, gc, RELOAD_VALUE_KEYS="1")
    assert gc.args["bulk_api::bulk_adopt"] == [["g", 9, 3, 6, 0, stamp]]
    order = [gc.calls.index(fn) for fn in ("bulk_api::bulk_adopt_terms", "bulk_api::bulk_adopt_values", "bulk_api::bulk_adopt_links",
                                           "bulk_api::bulk_adopt", "bulk_api::bulk_reset_value_keys")]
    assert order == sorted(order)
    assert gc.files[gc.args["bulk_api::bulk_adopt_links"][0][1].removeprefix("automate/")] == file_lines("links", 6)
    # an interrupted proof resumes where GreyCat stands: the addresses are all compared, the values halfway
    gc = Target({**old, "adopting": stamp, "adopt_terms": 9, "adopt_values": 2, "adopt_links": 0})
    run_main(monkeypatch, tmp_path, gc)
    assert "bulk_api::bulk_adopt_terms" not in gc.calls
    assert [args[2] for args in gc.args["bulk_api::bulk_adopt_values"]] == [2]
    assert [args[2] for args in gc.args["bulk_api::bulk_adopt_links"]] == [0]
    # a proof begun for another sorted set restarts from the first address
    gc = Target({**old, "adopting": stamp + 1, "adopt_terms": 9, "adopt_values": 2, "adopt_links": 6})
    run_main(monkeypatch, tmp_path, gc)
    assert [gc.args[f"bulk_api::bulk_adopt_{part}"][0][2] for part in ("terms", "values", "links")] == [0, 0, 0]


def test_a_graph_bound_to_another_set_goes_through_the_whole_proof(monkeypatch, tmp_path):
    """Moving a graph to this set on the loader's word would move it to a set that holds other data. Bound to another
    set, a graph goes through the proof."""
    stamp = bulk_load.stamp_of(MANIFEST)
    gc = Target({**FINISHED, "sort": stamp + 1}, refuse={"bulk_api::bulk_adopt_values"})
    with pytest.raises(Refused):
        run_main(monkeypatch, tmp_path, gc, RELOAD_VALUE_KEYS="1", RELOAD_WORDS="1")
    assert "bulk_api::bulk_stamp" not in gc.calls and not any("reset" in fn for fn in gc.calls)
    gc = Target({**FINISHED, "sort": stamp + 1})
    run_main(monkeypatch, tmp_path, gc, RELOAD_VALUE_KEYS="1")
    assert gc.args["bulk_api::bulk_adopt"] == [["g", 9, 3, 6, 0, stamp]]
    assert gc.calls.index("bulk_api::bulk_adopt") < gc.calls.index("bulk_api::bulk_reset_value_keys")


def test_a_finished_graph_must_hold_the_whole_set_and_an_unfinished_one_its_start(tmp_path):
    """A finished graph must hold the whole set: otherwise the loader stops before sending the proof.
    A graph whose load was cut holds the start of the set: the proof covers what it holds."""
    @contextlib.contextmanager
    def opener(file):
        path = tmp_path / file
        name = file.removesuffix(".gz")
        path.write_bytes(gz_lines(name, COUNTS[name]))
        yield path

    class Held(Target):
        def __init__(self, progress, values, links):
            super().__init__(progress)
            self.values, self.links = values, links

        def call(self, fn, args=(), timeout=0):
            answer = super().call(fn, args, timeout)
            return {**answer, "values": self.values, "links": self.links} if fn == "load_api::stats" else answer

    old = {**FINISHED, "stamped": False, "sort": 0}
    for values, links in ((2, 6), (3, 7), (4, 6)):
        gc = Held(old, values, links)
        with pytest.raises(bulk_load.Stop, match="does not match this sorted set"):
            bulk_load.load(gc, "g", opener, [], lambda row: None, tmp_path, MANIFEST, log=lambda _: None)
        assert not any("adopt" in fn for fn in gc.calls)
    # one more term than the set (left by a triple added then removed): the proof goes out, GreyCat decides
    gc = Held({**old, "terms": 10}, 3, 6)
    bulk_load.load(gc, "g", opener, [], lambda row: None, tmp_path, MANIFEST, log=lambda _: None)
    assert gc.args["bulk_api::bulk_adopt"] == [["g", 9, 3, 6, 0, bulk_load.stamp_of(MANIFEST)]]
    # cut during the links: every address, every value, the first 2 links
    cut = {**old, "finished": False, "loaded": False, "links": 2, "incoming": 0, "predicates": 0, "value_keys": 0, "words": 0, "words_finished": False}
    gc = Held(cut, 3, 2)
    bulk_load.load(gc, "g", opener, [], lambda row: None, tmp_path, MANIFEST, log=lambda _: None)
    assert gc.args["bulk_api::bulk_adopt"] == [["g", 9, 3, 2, 0, bulk_load.stamp_of(MANIFEST)]]
    assert gc.files[gc.args["bulk_api::bulk_adopt_links"][0][1].removeprefix("automate/")] == file_lines("links", 6)[:len(file_lines("links", 2))]
    # then the link pass resumes after these 2 lines
    assert gc.args["bulk_api::bulk_links"][0][2] == 2 and gc.calls.index("bulk_api::bulk_adopt") < gc.calls.index("bulk_api::bulk_links")


def test_the_proof_sent_to_greycat_tells_two_sorted_sets_apart(tmp_path):
    """The adoption proof covers every address. Drawn on one address in `count / 1000`, it would be the same for a
    sorted set that differs in an address not drawn."""
    mine = [b"<e:%06d>" % n for n in range(5000)]
    other = list(mine)
    other[2] = b"<e:000002x>"   # same rank in the sort order, another address
    assert sorted(other) == other

    def proof(lines):
        sent = []
        bulk_load.load_pass("terms_proof", lines, lambda index, slice_lines, before: sent.append(list(slice_lines)) or len(sent[-1]), [],
                            lambda row: None, size=1000, held=0)
        return sent
    a, b = proof(mine), proof(other)
    assert sum(len(slice_lines) for slice_lines in a) == 5000 and a != b
    assert not hasattr(bulk_load, "terms_sample")


def test_the_values_of_the_proof_are_cut_between_two_subjects():
    """GreyCat refuses a slice of values that starts in the middle of a subject (it could not see a line written twice
    on either side of the cut). The loader therefore cuts between two subjects."""
    lines = [b"%d\t7\tv%d" % (subject, n) for subject, count in ((0, 1), (3, 5), (4, 1), (9, 2), (12, 1)) for n in range(count)]
    cut = [list(slice_lines) for slice_lines in bulk_load.subject_slices(lines, 2)]
    assert [line for slice_lines in cut for line in slice_lines] == lines
    assert [[int(line.split(b"\t")[0]) for line in slice_lines] for slice_lines in cut] == [[0, 3, 3, 3, 3, 3], [4, 9, 9], [12]]
    assert list(bulk_load.subject_slices([], 2)) == []
    assert [list(slice_lines) for slice_lines in bulk_load.subject_slices(lines, 100)] == [lines]


def test_reload_words_without_load_words_does_not_leave_the_index_empty(monkeypatch, tmp_path, capsys):
    """RELOAD_WORDS=1 without LOAD_WORDS=1 does not leave the word index emptied under a "compliant with the manifest":
    RELOAD_WORDS asks for the word pass."""
    gc = Target(FINISHED)
    run_main(monkeypatch, tmp_path, gc, RELOAD_WORDS="1")
    order = [fn for fn in gc.calls if fn in ("bulk_api::bulk_reset_words", "bulk_api::bulk_words", "bulk_api::bulk_words_finish")]
    assert order == ["bulk_api::bulk_reset_words", "bulk_api::bulk_words", "bulk_api::bulk_words_finish"]
    # the pass restarts from zero, and GreyCat knows how many lines it must write before declaring it complete
    assert gc.args["bulk_api::bulk_words"][0][2] == 0
    assert ["g", bulk_load.stamp_of(MANIFEST), "words", 4, 0] in gc.args["bulk_api::bulk_expect"]
    assert gc.calls.index("bulk_api::bulk_expect") < gc.calls.index("bulk_api::bulk_words")
    # the other passes are not sent again, and the end of the load is not declared a second time
    assert "bulk_api::bulk_values" not in gc.calls and "bulk_api::bulk_finish" not in gc.calls
    out = capsys.readouterr().out
    assert "RELOAD_WORDS: word index emptied, to be reloaded" in out and "pass words: 4 lines written, as many as the manifest" in out


def test_reload_value_keys_reloads_the_keys_it_emptied(monkeypatch, tmp_path):
    """The family: what is emptied is reloaded in the same run, for the value index too, even if GreyCat repeats a
    progress from before the reset."""
    gc = Target(FINISHED)
    run_main(monkeypatch, tmp_path, gc, RELOAD_VALUE_KEYS="1")
    order = [fn for fn in gc.calls if fn in ("bulk_api::bulk_reset_value_keys", "bulk_api::bulk_value_keys", "bulk_api::bulk_finish")]
    assert order == ["bulk_api::bulk_reset_value_keys", "bulk_api::bulk_value_keys", "bulk_api::bulk_finish"]
    assert gc.args["bulk_api::bulk_value_keys"][0][2] == 0
    # the passes already fully written are not sent again
    assert "bulk_api::bulk_terms" not in gc.calls and "bulk_api::bulk_links" not in gc.calls


def test_an_index_requested_without_its_count_in_the_manifest_stops_before_anything(monkeypatch, tmp_path):
    """Without a word count in the manifest, nothing would say that the index is complete.
    The loader stops before emptying anything."""
    manifest = {k: v for k, v in MANIFEST.items() if k != "words"}
    gc = Target(FINISHED)
    with pytest.raises(bulk_load.Stop, match="SORT_WORDS_ONLY"):
        run_main(monkeypatch, tmp_path, gc, manifest=manifest, RELOAD_WORDS="1")
    assert gc.calls == []


def test_a_setting_left_on_does_not_empty_an_index_already_built_that_way(monkeypatch, tmp_path, capsys):
    """RELOAD_VALUE_KEYS or RELOAD_WORDS left at 1 do not empty the index at every run. GreyCat keeps how each index was
    built: complete and built that way, it is not emptied."""
    manifest = {**MANIFEST, "value_key": 1, "word_split": 77}
    gc = Target({**FINISHED, "value_keys_made": 1, "words_made": 77})
    run_main(monkeypatch, tmp_path, gc, manifest=manifest, RELOAD_VALUE_KEYS="1", RELOAD_WORDS="1")
    assert "bulk_api::bulk_reset_value_keys" not in gc.calls and "bulk_api::bulk_reset_words" not in gc.calls
    assert capsys.readouterr().out.count("nothing is emptied, the setting can be removed") == 2
    # another word splitting in the manifest: the word index is rebuilt, the value index is not
    gc = Target({**FINISHED, "value_keys_made": 1, "words_made": 76})
    run_main(monkeypatch, tmp_path, gc, manifest=manifest, RELOAD_VALUE_KEYS="1", RELOAD_WORDS="1")
    assert "bulk_api::bulk_reset_words" in gc.calls and "bulk_api::bulk_reset_value_keys" not in gc.calls
    # how the index is built is announced with the count: GreyCat keeps it with the index it reloads
    assert ["g", bulk_load.stamp_of(manifest), "words", 4, 77] in gc.args["bulk_api::bulk_expect"]
    assert ["g", bulk_load.stamp_of(manifest), "value_keys", 3, 1] in gc.args["bulk_api::bulk_expect"]
    # complete but with another count than the manifest: rebuilt
    assert bulk_load.keys_to_reset({**FINISHED, "value_keys": 2, "value_keys_made": 1}, manifest)[0]
    # a manifest that does not state the splitting: nothing says the index is already built that way, so it is rebuilt
    assert bulk_load.words_to_reset({**FINISHED, "words_made": 0}, MANIFEST)[0]


def test_the_word_pass_of_a_graph_without_counts_is_compared_with_the_manifest():
    """A graph written triple by triple keeps no count of its passes: check_passes still compares the word pass and the
    value key pass, whose count GreyCat keeps once they are loaded."""
    progress = said(words=1, value_keys=1, finished=True, words_finished=True, loaded=True, counted=["value_keys", "words"])
    assert bulk_load.check_passes(progress, MANIFEST, words=True) != []
    # what GreyCat answers for such a graph: it says which passes it keeps a count of
    old = {**FINISHED, "dictionary": 0, "values": 0, "links": 0, "incoming": 0, "predicates": 0, "value_keys": 0}
    gaps, compared, skipped = bulk_load.comparison({**old, "counted": ["words"], "words": 3}, MANIFEST, words=True)
    assert gaps == ["pass words: 3 lines instead of 4"] and compared == ["words"]
    assert len(skipped) == 8 and all("GreyCat does not keep its count" in reason for reason in skipped[:6])
    # (and how the two indexes were built, which GreyCat does not know for this graph)
    assert skipped[6:] == ["value index key (GreyCat does not know how this index was built)",
                           "word index splitting (GreyCat does not know how this index was built)"]
    gaps, compared, skipped = bulk_load.comparison({**old, "counted": ["value_keys", "words"], "value_keys": 3}, MANIFEST, words=True)
    assert gaps == [] and compared == ["value_keys", "words"] and len(skipped) == 7


def test_the_loader_calls_compliant_only_what_it_compared(monkeypatch, tmp_path, capsys):
    """The loader does not call "compliant with the manifest" a graph of which it compared no pass. The final message
    says what was compared, and what was not."""
    every = ["dictionary", "values", "links", "incoming", "predicates", "value_keys"]
    whole = bulk_load.final_message(12, [*every, "words"], [], words=True)
    assert whole.startswith("bulk load finished and compliant with the manifest (graph counters, lines of passes dictionary")
    # without the word index: compliant for the rest, and this is said
    assert "compliant with the manifest" in bulk_load.final_message(12, every, [], words=False)
    assert bulk_load.final_message(12, every, [], words=False).endswith("Word index: not requested, not checked. 12 s")
    # one pass not compared: no more unreserved "compliant"
    partial = bulk_load.final_message(12, ["words"], ["pass values (GreyCat does not keep its count for this graph)"], words=True)
    assert "compliant with the manifest" not in partial
    assert "Compared with the manifest, no difference: graph counters, lines of passes words" in partial
    assert "Not compared: pass values (GreyCat does not keep its count for this graph)" in partial
    assert "compliant with the manifest" not in bulk_load.final_message(12, [], [], words=True)
    # end to end, on a graph written triple by triple whose word index alone has just been reloaded
    old = {**FINISHED, "stamped": True, "counted": ["words"], "dictionary": 0, "values": 0, "links": 0,
           "incoming": 0, "predicates": 0, "value_keys": 0}
    run_main(monkeypatch, tmp_path, Target(old), LOAD_WORDS="1")
    out = capsys.readouterr().out
    assert "compliant with the manifest" not in out
    assert "Compared with the manifest, no difference: graph counters, lines of passes words. Not compared: pass dictionary" in out
    # a difference on a compared pass stops the loader
    with pytest.raises(bulk_load.Stop, match="pass words: 3 lines instead of 4"):
        run_main(monkeypatch, tmp_path, Target({**old, "words": 3}), LOAD_WORDS="1")


def test_a_file_that_is_not_the_one_in_the_manifest_stops_before_any_of_it_is_sent(tmp_path):
    """A sort redone in the same place and cut halfway leaves a mix of files with the same counts. Each file is
    compared with the manifest fingerprint before its first slice goes."""
    fresh = {**EMPTY_COUNTS, "finished": False, "words_finished": False, "stamped": False, "counted": []}
    short = {**COUNTS, "predicates": 5}

    @contextlib.contextmanager
    def opener(file):
        path = tmp_path / file
        name = file.removesuffix(".gz")
        path.write_bytes(gz_lines(name, short[name]))
        yield path

    gc = Target(fresh)
    with pytest.raises(bulk_load.Stop, match="predicates.gz is not the file the manifest describes"):
        bulk_load.load(gc, "g", opener, [], lambda row: None, tmp_path, MANIFEST, log=lambda _: None)
    assert "bulk_api::bulk_predicates" not in gc.calls
    assert "bulk_api::bulk_finish" not in gc.calls and "bulk_api::bulk_value_keys" not in gc.calls
    # each pass is announced to GreyCat before the first slice
    announced = {args[2]: args[3] for args in gc.args["bulk_api::bulk_expect"]}
    assert announced == {"dictionary": 9, "values": 3, "links": 6, "incoming": 6, "predicates": 8, "value_keys": 3}
    assert gc.calls.index("bulk_api::bulk_expect") < gc.calls.index("bulk_api::bulk_terms")
    # the same number of lines, other content: refused the same way, before the first slice
    @contextlib.contextmanager
    def other(file):
        path = tmp_path / file
        name = file.removesuffix(".gz")
        path.write_bytes(gz_lines("other" if name == "terms" else name, COUNTS[name]))
        yield path

    gc = Target(fresh)
    with pytest.raises(bulk_load.Stop, match="terms.gz is not the file"):
        bulk_load.load(gc, "g", other, [], lambda row: None, tmp_path, MANIFEST, log=lambda _: None)
    assert "bulk_api::bulk_terms" not in gc.calls


def test_an_index_is_not_emptied_before_its_file_is_checked(tmp_path):
    """The "check before acting" family: the file that reloads an index is compared with the manifest before the index
    is emptied. A words.gz or a keys.gz that is not the one in the manifest empties nothing."""
    @contextlib.contextmanager
    def opener(file):
        path = tmp_path / file
        name = file.removesuffix(".gz")
        path.write_bytes(gz_lines("other" if name in ("words", "keys") else name, COUNTS[name]))
        yield path

    for settings, file in (({"redo_words": True}, "words.gz"), ({"redo_keys": True}, "keys.gz")):
        gc = Target(FINISHED)
        with pytest.raises(bulk_load.Stop, match=f"{file} is not the file"):
            bulk_load.load(gc, "g", opener, [], lambda row: None, tmp_path, MANIFEST, log=lambda _: None, **settings)
        assert not any("reset" in fn for fn in gc.calls)


def test_a_manifest_without_digests_is_refused_before_anything():
    """A manifest without digests says nothing about its files' content: the loader does not use it."""
    old = {k: v for k, v in MANIFEST.items() if k not in ("hashes", "fingerprint")}
    for manifest in (old, {**old, "fingerprint": "aa"}, {**MANIFEST, "fingerprint": "aa"}):
        gc = Target(FINISHED)
        with pytest.raises(bulk_load.Stop, match="must be sorted again"):
            bulk_load.load(gc, "g", None, [], lambda row: None, None, manifest, log=lambda _: None)
        assert gc.calls == []
    # the word index requested: its file must have its digest too
    partial = {**MANIFEST, "hashes": {k: v for k, v in MANIFEST["hashes"].items() if k != "words.gz"}}
    with pytest.raises(bulk_load.Stop, match="words.gz"):
        bulk_load.load(Target(FINISHED), "g", None, [], lambda row: None, None, partial, words=True, log=lambda _: None)


def test_an_index_built_another_way_is_not_called_compliant():
    """The manifest announces a word splitting (or a value key) that the graph's index does not have: same number of
    lines, another way of building them. Counts alone would say "compliant": the loader also compares the way."""
    manifest = {**MANIFEST, "value_key": 2, "word_split": 222}
    progress = {**FINISHED, "value_keys_made": 1, "words_made": 111}
    gaps, compared, skipped = bulk_load.comparison(progress, manifest, True)
    assert gaps == ["value index key: index built with 1, the manifest announces 2 (RELOAD_VALUE_KEYS=1 rebuilds it)",
                    "word index splitting: index built with 111, the manifest announces 222 (RELOAD_WORDS=1 rebuilds it)"]
    # built as the manifest says: compared, and said
    gaps, compared, skipped = bulk_load.comparison({**progress, "value_keys_made": 2, "words_made": 222}, manifest, True)
    assert (gaps, skipped) == ([], []) and compared[-2:] == ["value_keys (value index key)", "words (word index splitting)"]
    assert "compliant with the manifest" in bulk_load.final_message(1, compared, skipped, True)
    # GreyCat does not know how the index was built (an index written triple by triple): no difference, and no "compliant" either
    gaps, compared, skipped = bulk_load.comparison({**progress, "value_keys_made": 0, "words_made": 0}, manifest, True)
    assert gaps == [] and len(skipped) == 2 and "compliant with the manifest" not in bulk_load.final_message(1, compared, skipped, True)
    # without the word index, its splitting is not compared
    assert bulk_load.comparison({**progress, "value_keys_made": 2}, manifest, False)[0] == []


def test_a_call_greycat_refuses_ends_on_one_line_not_on_a_traceback():
    """A refused reset is raised as an HTTPError: the loader catches it and stops on one line."""
    import urllib.error

    def refused():
        body = io.BytesIO(json.dumps({"message": "graph g is bound to another sorted set", "stack": "at bulk_api.gcl:1"}).encode())
        raise urllib.error.HTTPError("http://greycat/bulk_api::bulk_reset_words", 400, "Bad Request", None, body)

    lines = []
    assert bulk_load.cli(refused, lines.append) == 1
    assert lines == ["STOPPED: GreyCat refused a call (status 400): graph g is bound to another sorted set"]

    def stopped():
        raise bulk_load.Stop("differences from the manifest")
    assert bulk_load.cli(stopped, lines.append) == 1 and lines[-1] == "STOPPED: differences from the manifest"

    def unreachable():
        raise ConnectionRefusedError("refused")
    assert bulk_load.cli(unreachable, lines.append) == 1 and lines[-1].startswith("STOPPED: GreyCat or the Cellar is not answering")
    assert bulk_load.cli(lambda: None, lines.append) == 0 and len(lines) == 3


# --- adoption proof and recovery ------------------------------------------------------------------------------

def proof_opener(tmp_path):
    @contextlib.contextmanager
    def opener(file):
        path = tmp_path / file
        name = file.removesuffix(".gz")
        path.write_bytes(gz_lines(name, COUNTS[name]))
        yield path
    return opener


def test_every_pass_and_every_end_declaration_carries_the_stamp_of_the_sorted_set(tmp_path):
    """Each slice and each end declaration goes with the set's stamp: an old loader still running does not write into a
    graph bound to another set."""
    fresh = {**EMPTY_COUNTS, "finished": False, "words_finished": False, "stamped": False, "counted": []}
    gc = Target(fresh)
    bulk_load.load(gc, "g", proof_opener(tmp_path), [], lambda row: None, tmp_path, MANIFEST, words=True, log=lambda _: None)
    stamp = bulk_load.stamp_of(MANIFEST)
    for _, _, fn in (*bulk_load.PASSES, bulk_load.WORDS_PASS):
        assert gc.args[fn] and all(args[0] == "g" and args[-1] == stamp and len(args) == 4 for args in gc.args[fn]), fn
    assert gc.args["bulk_api::bulk_finish"] == [["g", stamp]] and gc.args["bulk_api::bulk_words_finish"] == [["g", stamp]]


def test_the_loader_reads_the_graph_progress_again_after_a_proof(tmp_path):
    """Resuming a cut load from a set that shares its start: the proof passes, and the loader does not resume the
    dictionary and the incoming links at the line where the old set left them. The incoming links already written are
    part of the proof, and the loader reads the progress again after it: GreyCat has reset the dictionary and the
    indexes to their first line."""
    cut = {**FINISHED, "sort": 77, "finished": False, "loaded": False, "incoming": 4, "predicates": 2, "value_keys": 0,
           "words": 0, "words_finished": False}

    class Proved(Target):
        def call(self, fn, args=(), timeout=0):
            answer = super().call(fn, args, timeout)
            if fn == "bulk_api::bulk_adopt":
                # what GreyCat does when binding a load that is not finished
                self.progress.update(sort=args[-1], dictionary=0, predicates=0, value_keys=0)
            return answer

    gc = Proved(cut)
    bulk_load.load(gc, "g", proof_opener(tmp_path), [], lambda row: None, tmp_path, MANIFEST, log=lambda _: None)
    stamp = bulk_load.stamp_of(MANIFEST)
    # the 4 incoming links the graph holds are compared with the first 4 lines of incoming.gz
    (graph, path, before, given), = gc.args["bulk_api::bulk_adopt_incoming"]
    assert (before, given) == (0, stamp) and gc.files[path.removeprefix("automate/")] == b"".join(file_lines("incoming", 6).splitlines(True)[:4])
    assert gc.args["bulk_api::bulk_adopt"] == [["g", 9, 3, 6, 4, stamp]]
    # then the derived passes restart from where GreyCat reset them, not from where the old set had left them
    assert gc.args["bulk_api::bulk_dictionary"][0][2] == 0 and gc.args["bulk_api::bulk_predicates"][0][2] == 0
    assert gc.args["bulk_api::bulk_incoming"][0][2] == 4
    assert "bulk_api::bulk_terms" not in gc.calls and "bulk_api::bulk_values" not in gc.calls


def test_a_proof_cancelled_by_a_write_starts_again_then_gives_up(tmp_path):
    """Loader side. A write whose transaction overlaps the proof makes GreyCat refuse a slice. The proof restarts from
    the first address, three times at most, then the loader stops and says why. Nothing is emptied until the proof has
    succeeded."""
    old = {**FINISHED, "stamped": False, "sort": 0}

    class Conflicting(Target):
        def __init__(self, progress, times):
            super().__init__(progress)
            self.times = times

        def call_task(self, fn, args, task_class):
            if fn == "bulk_api::bulk_adopt_values" and self.times > 0:
                self.times -= 1
                self._note(fn, args)
                raise common.TaskError('task 7 error: {"message": "a triple was added to graph g or removed from it since '
                                       'the proof began: what was compared is no longer what the graph holds, the proof starts again"}')
            return super().call_task(fn, args, task_class)

    logs = []
    gc = Conflicting(old, 2)
    bulk_load.load(gc, "g", proof_opener(tmp_path), [], lambda row: None, tmp_path, MANIFEST, log=logs.append, redo_words=True)
    assert [args[2] for args in gc.args["bulk_api::bulk_adopt_terms"]] == [0, 0, 0]
    assert sum("proof cancelled" in line for line in logs) == 2
    assert gc.calls.index("bulk_api::bulk_adopt") < gc.calls.index("bulk_api::bulk_reset_words")
    gc = Conflicting(old, 5)
    with pytest.raises(bulk_load.Stop, match="cancelled three times by writes"):
        bulk_load.load(gc, "g", proof_opener(tmp_path), [], lambda row: None, tmp_path, MANIFEST, log=lambda _: None, redo_words=True)
    assert not any("reset" in fn for fn in gc.calls) and "bulk_api::bulk_adopt" not in gc.calls


def test_a_slice_in_conflict_with_a_write_is_sent_again(tmp_path):
    """The word pass: GreyCat refuses a whole slice as a conflicting write ("fusion"). Nothing is written: the slice
    is sent again, a few times, before the loader stops."""
    class Conflicting(FakeGreyCat):
        def __init__(self, times):
            super().__init__()
            self.times = times

        def call_task(self, fn, args, task_class):
            if self.times > 0:
                self.times -= 1
                self.calls.append((fn, args, task_class))
                raise common.TaskError('task 9 error: {"message": "incompatible fusion, field=graph::Graph::guard"}')
            return super().call_task(fn, args, task_class)

    waited = []
    gc = Conflicting(3)
    send = bulk_load.sender(gc, "g", "words", "bulk_api::bulk_words", tmp_path, extra=(5,), wait=waited.append)
    assert send(0, iter([b"1\t2"]), 0) == 1
    assert len(gc.calls) == 4 and waited == [1, 2, 3] and all(call[1] == ["g", "automate/import/g_words", 0, 5] for call in gc.calls)
    gc = Conflicting(bulk_load.CONFLICT_RETRIES)
    with pytest.raises(common.TaskError, match="fusion"):
        bulk_load.sender(gc, "g", "words", "bulk_api::bulk_words", tmp_path, wait=lambda attempt: None)(0, iter([b"1\t2"]), 0)
    assert len(gc.calls) == bulk_load.CONFLICT_RETRIES and gc.deleted == ["import/g_words"]
    # any other error is not sent again
    class Broken(FakeGreyCat):
        def call_task(self, fn, args, task_class):
            self.calls.append(fn)
            raise common.TaskError("task 3 error: pass words: this slice comes after 0 lines")
    gc = Broken()
    with pytest.raises(common.TaskError):
        bulk_load.sender(gc, "g", "words", "bulk_api::bulk_words", tmp_path, wait=lambda attempt: None)(0, iter([b"1\t2"]), 0)
    assert len(gc.calls) == 1


# --- reloading an index, graph closed to writes ----------------------------------------------------------------

def test_reload_value_keys_on_a_loaded_graph_sends_the_keys_and_nothing_else(tmp_path):
    """RELOAD_VALUE_KEYS on a finished graph, loaded with its counts, which keeps an address from an undone write. Resuming
    every pass would find "pass terms: 10 lines written, the manifest announces 9", and no new run would ever finish. A
    graph whose load was declared finished only resumes the value index."""
    stamp = bulk_load.stamp_of(MANIFEST)
    kept = {**FINISHED, "loaded": True, "terms": 10}

    class Emptied(Target):
        def call(self, fn, args=(), timeout=0):
            answer = super().call(fn, args, timeout)
            if fn == "bulk_api::bulk_reset_value_keys":
                self.progress.update(finished=False, value_keys=0)
            return answer

    gc = Emptied(kept)
    bulk_load.load(gc, "g", proof_opener(tmp_path), [], lambda row: None, tmp_path, {**MANIFEST, "value_key": 2}, log=lambda _: None, redo_keys=True)
    sent = [fn for fn in gc.calls if fn in [fn for _, _, fn in bulk_load.PASSES]]
    assert sent == ["bulk_api::bulk_value_keys"] and gc.args["bulk_api::bulk_finish"] == [["g", stamp]]
    # restarting a loader cut just after the reset: the same pass, and it alone
    gc = Target({**kept, "finished": False, "value_keys": 0})
    bulk_load.load(gc, "g", proof_opener(tmp_path), [], lambda row: None, tmp_path, {**MANIFEST, "value_key": 2}, log=lambda _: None)
    assert [fn for fn in gc.calls if fn in [fn for _, _, fn in bulk_load.PASSES]] == ["bulk_api::bulk_value_keys"]
    assert bulk_load.plan(said(loaded=True), False) == ["keys"]
    assert bulk_load.plan(said(), False) == [name for name, _, _ in bulk_load.PASSES]


def test_nothing_is_emptied_in_a_graph_that_holds_nothing(tmp_path):
    """Loader side, the "every reset has a new run that succeeds" family: RELOAD_WORDS or RELOAD_VALUE_KEYS run on a new
    graph (or a wrong graph name) empty nothing: there is nothing to empty."""
    fresh = {**EMPTY_COUNTS, "finished": False, "words_finished": False, "stamped": False, "counted": []}
    gc = Target(fresh)
    logs = []
    bulk_load.load(gc, "g", proof_opener(tmp_path), [], lambda row: None, tmp_path, MANIFEST, log=logs.append, redo_keys=True, redo_words=True)
    assert not any("reset" in fn for fn in gc.calls)
    assert sum("nothing to empty" in line for line in logs) == 2
    assert "bulk_api::bulk_terms" in gc.calls and "bulk_api::bulk_words" in gc.calls


def test_every_switch_of_every_tool_goes_through_one_reader():
    """The family: a switch is read by a single function, which refuses what it does not know. No tool compares a
    setting with "1" on its own."""
    import re
    from pathlib import Path
    assert common.switch({}, "X") is False and common.switch({"X": ""}, "X") is False and common.switch({"X": "0"}, "X") is False
    assert common.switch({"X": "1"}, "X") is True
    for value in ("yes", "true", "01", " 1", "1 ", "2", "no"):
        with pytest.raises(SystemExit, match="X is a switch"):
            common.switch({"X": value}, "X")
    here = Path(__file__).parent
    for tool in sorted(here.glob("*.py")):
        if tool.name.startswith("test_"):
            continue
        source = tool.read_text()
        found = re.findall(r"""(?:environ|env)(?:\.get\(|\[)[^\n]*?[=!]= ?["']1["']""", source)
        assert found == [], (tool.name, found)


def brisk(done, every):
    """The wait between two heartbeats in the tests (`Hold(pause=…)`): a hundredth of a second instead of a quarter of a
    lease. The heartbeats follow one another, and the test waits for facts, not for real time."""
    return done.wait(0.01)


class Doors(Target):
    """A GreyCat that also records, in order, holding and reopening the graph."""

    def __init__(self, progress, refuse=()):
        super().__init__(progress, refuse)
        self.order = []

    def _note(self, fn, args):
        self.order.append(fn)
        super()._note(fn, args)


def test_the_loader_holds_the_graph_before_anything_and_reopens_it_at_the_end(tmp_path):
    """The "reload under writes" family. The loader itself closes the graph to single writes: before reading how far
    it has got, hence before any proof, any reset and any pass. It reopens it after the last end declaration."""
    gc = Doors(FINISHED)
    stamp = bulk_load.stamp_of(MANIFEST)
    bulk_load.load(gc, "g", proof_opener(tmp_path), [], lambda row: None, tmp_path, MANIFEST, log=lambda _: None, redo_keys=True, redo_words=True)
    # (the hold is taken with a lease, `bulk_hold`)
    assert gc.order[:3] == ["load_api::create_graph", "bulk_api::bulk_hold", "bulk_api::bulk_progress"]
    # (the counters are read before reopening, and the hold carries the launch's mark)
    assert gc.order[-3:] == ["bulk_api::bulk_words_finish", "load_api::stats", "bulk_api::bulk_release"]
    (graph, closed, mark, lease, force), = gc.args["bulk_api::bulk_hold"]
    assert (graph, closed, lease, force) == ("g", stamp, bulk_load.LEASE, False) and isinstance(mark, int) and mark > 0
    assert gc.args["bulk_api::bulk_release"] == [["g", stamp, mark]] and "bulk_api::bulk_open" not in gc.order
    assert gc.order.count("bulk_api::bulk_hold") == 1 and gc.order.count("bulk_api::bulk_release") == 1


@pytest.mark.parametrize("refused", ["bulk_api::bulk_stamp", "bulk_api::bulk_reset_words", "bulk_api::bulk_words_finish"])
def test_the_loader_reopens_the_graph_when_it_stops(tmp_path, refused):
    """A loader that stops, wherever it stops, reopens the graph: a refused sorted set must not leave a live graph
    closed to writes. Only a loader killed outright leaves it held."""
    gc = Doors(FINISHED, refuse={refused})
    logs = []
    with pytest.raises(Refused):
        bulk_load.load(gc, "g", proof_opener(tmp_path), [], lambda row: None, tmp_path, MANIFEST, log=logs.append, redo_words=True)
    assert gc.order[-1] == "bulk_api::bulk_release" and gc.order.index("bulk_api::bulk_hold") < gc.order.index(refused)
    assert any("reopened" in line for line in logs)


def test_a_graph_that_cannot_be_reopened_is_reported_and_the_first_error_is_kept(tmp_path):
    """Reopening fails (GreyCat is no longer answering): the original error is raised, and the loader says that the graph
    stays closed, with how to reopen it."""
    gc = Doors(FINISHED, refuse={"bulk_api::bulk_stamp", "bulk_api::bulk_release"})
    logs = []
    with pytest.raises(Refused, match="bulk_stamp"):
        bulk_load.load(gc, "g", proof_opener(tmp_path), [], lambda row: None, tmp_path, MANIFEST, log=logs.append)
    assert any("stays closed" in line and "RELEASE_HOLD=1" in line for line in logs)


def test_release_hold_reopens_the_graph_and_does_nothing_else(monkeypatch, tmp_path, capsys):
    """RELEASE_HOLD=1: the way out for a loader killed outright. The graph is reopened, nothing is read or loaded."""
    gc = Doors(FINISHED)
    monkeypatch.setattr(common, "s3_client", lambda: pytest.fail("the Cellar does not need to be read"))
    for k, v in {"TARGET_GRAPH": "g", "SORTED_SET_PREFIX": "sort/g", "TARGET_NAME": "c", "WORK_DIR": str(tmp_path), "RELEASE_HOLD": "1"}.items():
        monkeypatch.setenv(k, v)
    for name in ("LOAD_WORDS", "RELOAD_WORDS", "RELOAD_VALUE_KEYS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(common, "target", lambda: gc)
    bulk_load.main()
    assert gc.order == ["bulk_api::bulk_open"] and "reopened to writes" in capsys.readouterr().out
    monkeypatch.setenv("RELEASE_HOLD", "yes")
    with pytest.raises(SystemExit, match="RELEASE_HOLD"):
        bulk_load.main()


def test_the_counts_of_a_graph_written_to_since_it_was_bound_are_not_a_difference():
    """A write accepted after the reset: the index is reloaded, correct and complete, but the counters differ
    ("triples: 19 instead of 18"). GreyCat says that the graph has gained triples one by one (`edited`): its counters
    are not compared, and the final message states it. The state of the indexes is still checked."""
    stats = {**STATS, "resources": 10, "triples": 10, "values": 4, "links": 6, "tidied": 6}
    assert bulk_load.check(stats, MANIFEST, True) == ["triples: 10 instead of 9", "values: 4 instead of 3"]
    assert bulk_load.check({**stats, "edited": True}, MANIFEST, True) == []
    assert bulk_load.check({**stats, "edited": True, "words_indexed": False}, MANIFEST, True) == ["words_indexed: False instead of True"]
    assert bulk_load.check({**stats, "edited": True, "pending": 2}, MANIFEST) == []     # links queued, graph written to one by one
    assert bulk_load.check({**stats, "triples": 9, "values": 3, "pending": 2}, MANIFEST) == ["pending: 2 instead of 0"]
    text = bulk_load.final_message(3, ["dictionary"], [], True, edited=True)
    assert "compliant" not in text and "Not compared: the graph counters" in text and "one by one" in text
    assert bulk_load.final_message(3, ["dictionary"], [], True) == ("bulk load finished and compliant with the manifest "
                                                                    "(graph counters, lines of passes dictionary). 3 s")


def test_a_conflicting_write_is_reported_in_plain_words():
    """Two overlapping writes in a graph: GreyCat refuses the second one with a message from the engine ("incompatible
    fusion, field=graph::Graph::guard"). The refusal comes after the server function has ended, so the server cannot
    translate it: the tools do, and keep the original message."""
    import io
    import urllib.error
    for said in ("incompatible fusion, field=graph::Graph::guard,current=12,previous=7",
                 "fusion error, concurrent modification of the same key in core::nodeIndex"):
        assert common.conflicting(said)
        error = urllib.error.HTTPError("http://x", 500, "error", {}, io.BytesIO(json.dumps({"message": said}).encode()))
        text = bulk_load.refusal(error)
        assert text.startswith(common.CONFLICTING_TEXT)
        assert said in text and "fusion" in text
    assert not common.conflicting("graph g is closed to writes") and common.plain("another refusal") == "another refusal"


# Stop at the first error: unknown setting, unreadable log, graph left held after a finished load.

def bulk_loader_settings(**env):
    """The bulk loader's settings read by another process: a refusal there is an exit with a message."""
    import os
    import subprocess
    import sys
    clean = {k: v for k, v in os.environ.items() if k != "TASK_CLASS"}
    return subprocess.run([sys.executable, "-c", "import bulk_load; print(bulk_load.TASK_CLASS)"], capture_output=True,
                          text=True, env={**clean, **env}, cwd=os.path.dirname(os.path.abspath(__file__)), timeout=120)


def test_an_unknown_task_class_stops_the_bulk_loader_at_once():
    """An unknown TASK_CLASS (here "grande") stops the loader when the settings are read, rather than going to GreyCat
    with every slice. Empty: large."""
    assert bulk_loader_settings().stdout.strip() == "large"
    assert bulk_loader_settings(TASK_CLASS="small").stdout.strip() == "small"
    done = bulk_loader_settings(TASK_CLASS="grande")
    assert done.returncode != 0 and "TASK_CLASS takes one of these values: small, medium, large" in done.stderr


def test_a_badly_written_district_size_stops_the_loader_before_the_cellar_and_greycat(monkeypatch, tmp_path):
    """DISTRICT_SIZE is read with the other settings, before any call: before downloading the log and the manifest
    and before opening GreyCat."""
    monkeypatch.setattr(common, "s3_client", lambda: pytest.fail("the Cellar was read before the settings"))
    monkeypatch.setattr(common, "target", lambda: pytest.fail("GreyCat was opened before the settings were read"))
    for name in ("LOAD_WORDS", "RELOAD_WORDS", "RELOAD_VALUE_KEYS", "RELEASE_HOLD", "TAKE_OVER_HOLD"):
        monkeypatch.delenv(name, raising=False)
    for k, v in {"TARGET_GRAPH": "g", "SORTED_SET_PREFIX": "sort/g", "TARGET_NAME": "c", "WORK_DIR": str(tmp_path), "DISTRICT_SIZE": "thousand"}.items():
        monkeypatch.setenv(k, v)
    with pytest.raises(SystemExit, match="DISTRICT_SIZE"):
        bulk_load.main()


def test_an_unreadable_log_stops_the_bulk_loader_before_greycat(monkeypatch, tmp_path):
    """A Cellar log that cannot be read stops the loader. Taken for absent, it would be replaced in the Cellar by a new
    log, and the history of the load would be lost. Only absence (404) means a first load."""
    class Cut(S3):
        def download_file(self, bucket, key, target):
            raise ConnectionError("the Cellar is not answering")

    monkeypatch.setattr(common, "s3_client", lambda: Cut())
    monkeypatch.setattr(common, "target", lambda: pytest.fail("GreyCat opened despite an unreadable log"))
    for name in ("LOAD_WORDS", "RELOAD_WORDS", "RELOAD_VALUE_KEYS", "DISTRICT_SIZE", "RESULTS_SUBFOLDER", "RELEASE_HOLD", "TAKE_OVER_HOLD"):
        monkeypatch.delenv(name, raising=False)
    for k, v in {"TARGET_GRAPH": "g", "SORTED_SET_PREFIX": "sort/g", "TARGET_NAME": "c", "WORK_DIR": str(tmp_path)}.items():
        monkeypatch.setenv(k, v)
    with pytest.raises(ConnectionError):
        bulk_load.main()


def test_a_finished_load_that_leaves_the_graph_held_is_a_failure(tmp_path):
    """The load goes through, then reopening fails: the graph stays closed to single writes. Ending on "compliant with
    the manifest", exit code 0, would hide it. It is a stop, with RELEASE_HOLD=1 to reopen it."""
    gc = Doors(FINISHED, refuse={"bulk_api::bulk_release"})
    logs = []
    with pytest.raises(bulk_load.Stop, match="RELEASE_HOLD=1"):
        bulk_load.load(gc, "g", proof_opener(tmp_path), [], lambda row: None, tmp_path, MANIFEST, log=logs.append)
    assert any("stays closed" in line for line in logs)


def test_the_object_sets_are_loaded_when_the_sorted_set_has_them_unless_told_otherwise(tmp_path):
    """LOAD_OBJECTS not set: loaded when the manifest counts them, left out otherwise, and said. LOAD_OBJECTS=0 leaves
    them out, =1 asks for them; RELOAD_OBJECTS asks for them whatever LOAD_OBJECTS says."""
    assert bulk_load.objects_requested(None, False, MANIFEST_OBJECTS)[0] is True
    absent, why = bulk_load.objects_requested(None, False, MANIFEST)
    assert absent is False and "SORT_OBJECTS_ONLY=1" in why
    assert bulk_load.objects_requested(False, False, MANIFEST_OBJECTS)[0] is False
    assert bulk_load.objects_requested(True, False, MANIFEST)[0] is True
    assert bulk_load.objects_requested(False, True, MANIFEST_OBJECTS)[0] is True
    # asked for on a sorted set without them: the loader stops before GreyCat, and says how to sort them
    gc = Target(EMPTY_COUNTS)
    with pytest.raises(bulk_load.Stop, match="SORT_OBJECTS_ONLY=1"):
        bulk_load.load(gc, "g", proof_opener(tmp_path), [], lambda row: None, tmp_path, MANIFEST, objects=True, log=lambda _: None)
    assert gc.calls == []


def test_the_object_sets_come_after_the_load_under_the_stamp_and_are_declared_complete(tmp_path):
    """A new graph: the passes, the end of the load, then the object sets, every slice and the end declaration with the
    stamp of the sorted set, their count announced first."""
    gc = Target(EMPTY_COUNTS)
    bulk_load.load(gc, "g", proof_opener(tmp_path), [], lambda row: None, tmp_path, MANIFEST_OBJECTS, objects=True, log=lambda _: None)
    stamp = bulk_load.stamp_of(MANIFEST_OBJECTS)
    assert gc.args["bulk_api::bulk_objects"] and all(args[-1] == stamp for args in gc.args["bulk_api::bulk_objects"])
    assert gc.args["bulk_api::bulk_objects_finish"] == [["g", stamp]]
    # with the ceiling it was sorted with, which GreyCat compares with its own
    assert ["g", stamp, "objects", 5, bulk_sort.OBJECTS_MAX] in gc.args["bulk_api::bulk_expect"]
    order = [fn for fn in gc.calls if fn in ("bulk_api::bulk_finish", "bulk_api::bulk_objects", "bulk_api::bulk_objects_finish")]
    assert order[0] == "bulk_api::bulk_finish" and order[-1] == "bulk_api::bulk_objects_finish"
    # complete already: nothing is sent again
    done = Target({**FINISHED, "objects": 5, "objects_finished": True})
    bulk_load.load(done, "g", proof_opener(tmp_path), [], lambda row: None, tmp_path, MANIFEST_OBJECTS, objects=True, log=lambda _: None)
    assert "bulk_api::bulk_objects" not in done.calls and "bulk_api::bulk_objects_finish" not in done.calls


def test_reloading_the_object_sets_empties_them_unless_their_reload_is_under_way(tmp_path):
    """RELOAD_OBJECTS: complete sets may be stale after removals, they are emptied and loaded again; a reload under way
    is carried on, not emptied a second time."""
    assert bulk_load.objects_to_reset(said(objects=5, objects_finished=True), MANIFEST_OBJECTS)[0] is True
    assert bulk_load.objects_to_reset(said(objects=2, objects_finished=False), MANIFEST_OBJECTS)[0] is False
    gc = Target({**FINISHED, "objects": 5, "objects_finished": True})
    bulk_load.load(gc, "g", proof_opener(tmp_path), [], lambda row: None, tmp_path, MANIFEST_OBJECTS, redo_objects=True,
                   log=lambda _: None)
    assert gc.calls.index("bulk_api::bulk_reset_objects") < gc.calls.index("bulk_api::bulk_objects")
    assert gc.args["bulk_api::bulk_objects"][0][2] == 0
    assert "bulk_api::bulk_objects_finish" in gc.calls


def test_the_object_sets_must_be_complete_at_the_end_when_they_were_asked_for():
    """The end of the load compares the counters: object sets asked for and not declared complete are a difference;
    not asked for, their absence is none."""
    stats = {**STATS, "objects_indexed": False}
    assert bulk_load.check(stats, MANIFEST_OBJECTS, True, True) == ["objects_indexed: False instead of True"]
    assert bulk_load.check(stats, MANIFEST_OBJECTS, True) == []
    progress = {**FINISHED, "objects": 4, "counted": [*FINISHED["counted"], "objects"]}
    assert bulk_load.check_passes(progress, MANIFEST_OBJECTS, True, True) == ["pass objects: 4 lines instead of 5"]
