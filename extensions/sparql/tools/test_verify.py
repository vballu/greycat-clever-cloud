import io

import verify
from test_bulk_load import STATS as FULL_STATS


def test_scan_counts_distinct_and_samples():
    triples = [("<a>", "<p>", "<b>"), ("<a>", "<p>", "<c>"), ("<a>", "<p>", "<b>"), ("<d>", "<p>", "<b>")]
    total, distinct, sample = verify.scan(triples, every=2)
    assert (total, distinct) == (4, 3)
    assert sample == [triples[0], triples[2]]


def test_scan_does_not_confuse_term_boundaries():
    assert verify.scan([("<a>", "<b>", '"c"'), ("<a", "><b>", '"c"')])[1] == 2


def test_missing_lists_triples_greycat_does_not_return():
    stored = {("<a>", "<p>", "<b>")}

    def match(graph, s, p, o):
        return {"rows": [{"s": s}] if (s, p, o) in stored else []}

    assert verify.missing([("<a>", "<p>", "<b>"), ("<x>", "<p>", "<b>")], "g", match) == [("<x>", "<p>", "<b>")]


# a complete answer of load_api::stats (`common.GRAPH_STATS`)
STATS = {**FULL_STATS, "triples": 4, "links": 3, "pending": 0, "tidied": 3}


def test_report_is_complete_only_when_every_check_passes():
    ok = (2, [], 0)
    assert verify.report("k", "g", 5, 4, STATS, [1, 2], [], ok)["complete"]
    assert not verify.report("k", "g", 5, 5, STATS, [1], [], ok)["complete"]
    assert not verify.report("k", "g", 5, 4, STATS, [1], [("a", "b", "c")], ok)["complete"]
    assert not verify.report("k", "g", 5, 4, STATS, [1], [], (2, [("a", "b", "<c>")], 0))["complete"]
    assert not verify.report("k", "g", 5, 4, {**STATS, "pending": 1, "tidied": 2}, [1], [], ok)["complete"]
    assert not verify.report("k", "g", 5, 4, {**STATS, "tidied": 2}, [1], [], ok)["complete"]
    assert not verify.report("k", "g", 5, 4, STATS, [1], [], ok, {"consistent": False})["complete"]
    assert verify.report("k", "g", 5, 4, STATS, [1], [], ok, {"consistent": True})["complete"]


def test_scan_can_skip_the_distinct_count():
    total, distinct, sample = verify.scan([("<a>", "<p>", "<b>")] * 3, every=2, distinct=False)
    assert (total, distinct, len(sample)) == (3, None, 2)


def test_incoming_checks_links_only_and_counts_the_skipped():
    answers = {("<a>", "<p>", "<b>"): True, ("<c>", "<p>", "<b>"): False, ("<d>", "<p>", "<hub>"): None}
    sample = [("<a>", "<p>", "<b>"), ("<a>", "<p>", '"text"'), ("<c>", "<p>", "<b>"), ("<d>", "<p>", "<hub>")]
    probed, absent, skipped = verify.incoming(sample, "g", lambda g, s, p, o: answers[(s, p, o)])
    assert (probed, absent, skipped) == (2, [("<c>", "<p>", "<b>")], 1)


def test_load_log_totals_must_account_for_every_triple_of_the_manifest():
    rows = [{"added": "5", "duplicates": "1", "errors": "0", "refusals": "0"},
            {"added": "4", "duplicates": "0", "errors": "0", "refusals": "0"}]
    assert verify.load_log_totals(rows, 10) == {"files": 2, "added": 9, "duplicates": 1, "errors": 0,
                                                  "refused": 0, "manifest_triples": 10, "consistent": True}
    assert not verify.load_log_totals(rows, 11)["consistent"]
    assert not verify.load_log_totals([{**rows[0], "errors": "1"}, rows[1]], 10)["consistent"]


def test_source_triples_use_the_form_stored_by_greycat():
    nt = (b'<http://example.org/s> <http://example.org/p> "chat"@FR .\n'
          b'<http://example.org/s> <http://example.org/p> "x"^^<http://www.w3.org/2001/XMLSchema#string> .\n'
          b'<http://example.org/s> <http://example.org/p> "1"^^<http://www.w3.org/2001/XMLSchema#integer> .\n'
          b'_:b <http://example.org/p> "a\\tb\\u00E9" .\n')
    got = list(verify.source_triples(io.BytesIO(nt)))
    assert [t[2] for t in got] == ['"chat"@fr', '"x"', '"1"^^<http://www.w3.org/2001/XMLSchema#integer>',
                                   '"a\\tbé"']
    assert got[0][0] == "<http://example.org/s>" and got[3][0].startswith("_:")


def test_sorted_totals_must_have_read_every_converted_triple():
    sort_manifest = {"read": 10, "triples": 9, "duplicates": 1}
    out = verify.sorted_totals(sort_manifest, 10)
    assert (out["added"], out["duplicates"], out["consistent"]) == (9, 1, True)
    assert not verify.sorted_totals(sort_manifest, 11)["consistent"]
    assert not verify.sorted_totals({**sort_manifest, "duplicates": 0}, 10)["consistent"]


def test_blank_nodes_take_the_mark_the_sort_gave_them(monkeypatch):
    nt = b"_:b1 <e:p> _:b2 .\n<e:s> <e:p> \"x\" .\n"
    assert list(verify.source_triples(io.BytesIO(nt)))[0] == ("_:b1", "<e:p>", "_:b2")
    assert list(verify.source_triples(io.BytesIO(nt), "f1x")) == [("_:f1xb1", "<e:p>", "_:f1xb2"), ("<e:s>", "<e:p>", '"x"')]
    monkeypatch.delenv("SORTED_SET_PREFIX", raising=False)
    assert verify.scope_for("a/b.nt") == ""
    monkeypatch.setenv("SORTED_SET_PREFIX", "sorted/x")
    import bulk_sort
    assert verify.scope_for("a/b.nt") == bulk_sort.scope_of("a/b.nt") != ""


def test_by_value_probes_the_value_index_without_the_subject():
    """The verification tool also probes by value, not only by subject: it sees an incomplete value index."""
    index = {("<p>", '"a"'): ["<s1>"], ("<p>", '"b"'): []}

    def match(graph, s, p, o):
        assert s is None
        return {"rows": [{"s": subject} for subject in index.get((p, o), [])]}

    sample = [("<s1>", "<p>", '"a"'), ("<s2>", "<p>", '"b"'), ("<s3>", "<q>", "<link>")]
    assert verify.by_value(sample, "g", match) == (2, [("<s2>", "<p>", '"b"')], 0)
    # a value carried by too many subjects: the page is full without the subject, no conclusion is drawn
    full = lambda g, s, p, o: {"rows": [{"s": f"<x{i}>"} for i in range(verify.VALUES_MAX)]}
    assert verify.by_value(sample[:1], "g", full) == (0, [], 1)


def test_by_words_looks_for_each_text_by_its_own_words():
    asked = []

    def holds(graph, subject, words, lang):
        assert lang == "fr"
        asked.append((subject, words))
        return {"<s1>": True, "<s2>": False, "<s3>": None}[subject]

    sample = [("<s1>", "<p>", '"Quai de Nantes"@fr'), ("<s2>", "<p>", '"Gare de Brest"@fr'), ("<s3>", "<p>", '"Port"@fr'),
              ("<s4>", "<p>", "<link>"), ("<s5>", "<p>", '"12"^^<http://www.w3.org/2001/XMLSchema#integer>')]
    probed, absent, skipped = verify.by_words(sample, "g", holds)
    assert (probed, absent, skipped) == (2, [("<s2>", "<p>", '"Gare de Brest"@fr')], 1)
    # the stop words of the language are not asked for, links and numbers are not probed
    assert asked[0] == ("<s1>", ["quai", "nantes"]) and [s for s, _ in asked] == ["<s1>", "<s2>", "<s3>"]


def test_a_missing_value_or_word_makes_the_report_incomplete():
    stats = {**FULL_STATS, "triples": 3, "pending": 0, "tidied": 0, "links": 0}
    ok = verify.report("src", "g", 3, 3, stats, [], [], (0, [], 0), None, (2, [], 0), (2, [], 1))
    assert ok["complete"] and ok["values_probed"] == 2 and ok["words_not_probed"] == 1
    assert not verify.report("src", "g", 3, 3, stats, [], [], (0, [], 0), None, (2, [("<s>", "<p>", '"a"')], 0), None)["complete"]
    assert not verify.report("src", "g", 3, 3, stats, [], [], (0, [], 0), None, None, (1, [("<s>", "<p>", '"a"')], 0))["complete"]
    # without these probes, the report is complete
    assert verify.report("src", "g", 3, 3, stats, [], [], (0, [], 0))["complete"]


def test_a_value_is_looked_for_in_its_own_language():
    """"Il"@it is indexed under the word "il" (Italian has no stop word list). Without a language, GreyCat would
    remove from the question the stop words of every language, "il" among them, and the value would wrongly be
    reported absent. The question carries the value's language."""
    assert verify.words_question('"Il"@it') == (["il"], "it")
    assert verify.words_question('"The Who"@de') == (["the", "who"], "de")
    # the language region does not count; in its own language, stop words are removed on both sides
    assert verify.words_question('"Le secteur"@fr-BE') == (["secteur"], "fr")
    assert verify.words_query("g", "<s>", ["il"], "it") == 'ASK { GRAPH <urn:graph:g> { <s> <urn:greycat:words> "il"@it } }'
    assert verify.words_query("<urn:x>", "<s>", ["a", "b"]) == 'ASK { GRAPH <urn:x> { <s> <urn:greycat:words> "a b" } }'
    asked = []

    def holds(graph, subject, words, lang):
        asked.append((subject, words, lang))
        return True

    sample = [("<s1>", "<p>", '"Il"@it'), ("<s2>", "<p>", '"Il nome della rosa"@it')]
    assert verify.by_words(sample, "g", holds) == (2, [], 0)
    assert asked == [("<s1>", ["il"], "it"), ("<s2>", ["il", "nome", "della", "rosa"], "it")]


def test_a_value_without_language_is_asked_without_the_stop_words_of_any_language():
    """The same family: a value without a language is indexed under all its words, but a question without a
    language loses the stop words of every language. Only the other words are asked for; if none is left, the index
    cannot find the value: it counts as not probed, never as absent."""
    assert verify.words_question('"The Who"') == (["who"], "")
    assert verify.words_question('"Il est"') is None
    assert verify.words_question('"12"^^<http://www.w3.org/2001/XMLSchema#integer>') is None
    # in its own language, a value made of stop words is indexed under no word: nothing to probe, nothing to count
    assert verify.words_question('"Il est"@fr') is None
    asked = []

    def holds(graph, subject, words, lang):
        asked.append((subject, words, lang))
        return False

    sample = [("<s1>", "<p>", '"Il est"'), ("<s2>", "<p>", '"Il est"@fr'), ("<s3>", "<p>", '"The Who"')]
    assert verify.by_words(sample, "g", holds) == (1, [("<s3>", "<p>", '"The Who"')], 1)
    assert asked == [("<s3>", ["who"], "")]


def test_a_word_that_would_break_the_query_is_refused():
    """Nothing goes into a query unchecked."""
    import pytest
    for words, lang in ((['a"b'], ""), (["a\\b"], ""), (["a"], 'fr" } } #'), (["a"], "FR")):
        with pytest.raises(ValueError):
            verify.words_query("g", "<s>", words, lang)


def test_the_report_says_what_it_did_not_check():
    """"complete" does not say what was not probed. The report lists it."""
    stats = {**FULL_STATS, "triples": 3, "pending": 0, "tidied": 0, "links": 0}
    # (incoming links without a triple are looked for too, and the report says when they are not)
    whole = verify.report("src", "g", 3, 3, stats, [("<s>", "<p>", '"a"')], [], (1, [], 0), None, (2, [], 0), (2, [], 0), (0, []))
    assert whole["complete"] and whole["unchecked"] == []
    partial = verify.report("src", "g", 3, 3, stats, [], [], (0, [], 4), None, (2, [], 3), None, (0, []))
    assert partial["unchecked"] == ["no source triple was probed", "4 incoming links not probed (objects with too many links)",
                                    "value index: 3 values not probed", "word index not probed"]


class Engine:
    """A GreyCat whose word lookup answers whatever it is told: a text, or an HTTP error with its body."""

    def __init__(self, answer):
        self.answer = answer

    def call(self, fn, args, timeout=0):
        if isinstance(self.answer, tuple):
            import io
            import urllib.error
            status, body = self.answer
            raise urllib.error.HTTPError("http://greycat", status, "error", None, io.BytesIO(body.encode()))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def test_a_failed_word_lookup_is_not_a_value_left_unprobed(quick):
    """A failed word lookup (500, expired account, engine in error) does not count as "not probed": the report does
    not say complete, and the exit code is not 0.
    (A probe that fails on a transient fault is replayed. `quick`: the test does not sleep.)"""
    import pytest
    assert verify.holds_words(Engine('{"head":{},"boolean":true}'), "g", "<s>", ["a"]) is True
    assert verify.holds_words(Engine('{"head":{},"boolean":false}'), "g", "<s>", ["a"]) is False
    # the only refusal that says nothing about the value: too many subjects for these words
    limit = '{"message":"execution: limit exceeded: the word search finds more than 1000 subjects (TRIPLESTORE_WORD_SEARCH_SUBJECTS_MAX). Add a word to the question, or raise the ceiling."}'
    assert verify.holds_words(Engine((400, limit)), "g", "<s>", ["a"]) is None
    # everything else is an error: a status, an answer that is not a boolean, an absent server
    for broken in ((500, '{"message":"engine error"}'), (401, ""), '{"message":"x"}', "not json", '{"boolean":"true"}',
                   ConnectionRefusedError("refused")):
        with pytest.raises(OSError):
            verify.holds_words(Engine(broken), "g", "<s>", ["a"])
    sample = [("<e:a>", "<e:p>", '"un texte"@fr'), ("<e:b>", "<e:p>", '"deux textes"@fr')]
    words = verify.by_words(sample, "g", lambda g, s, w, lang: verify.holds_words(Engine((500, "down")), g, s, w, lang))
    assert tuple(words) == (0, [], 0) and len(words.errors) == 2 and "status 500" in words.errors[0]
    stats = {**FULL_STATS, "triples": 2, "pending": 0, "tidied": 0, "links": 0}
    out = verify.report("source", "g", 2, 2, stats, sample, [], (0, [], 0), None, (2, [], 0), words)
    assert out["complete"] is False and out["words_errors"] == 2 and len(out["words_error_examples"]) == 2
    # without an error, nothing changes
    fine = verify.by_words(sample, "g", lambda g, s, w, lang: True)
    out = verify.report("source", "g", 2, 2, stats, sample, [], (0, [], 0), None, (2, [], 0), fine)
    assert out["complete"] is True and out["words_errors"] == 0


def test_a_verification_without_a_source_stops_before_the_cellar_and_greycat(monkeypatch):
    """Without SOURCE_KEY or SOURCE_PREFIX, the verification stops before opening the Cellar and GreyCat, naming both
    settings, rather than ending on a traceback (None + "manifest.json")."""
    import pytest

    import common
    monkeypatch.setattr(common, "s3_client", lambda: pytest.fail("Cellar opened without a source"))
    monkeypatch.setattr(common, "target", lambda: pytest.fail("GreyCat opened without a source"))
    for name in ("SOURCE_KEY", "SOURCE_PREFIX", "NO_WORD_INDEX"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TARGET_GRAPH", "g")
    with pytest.raises(SystemExit, match="SOURCE_KEY or SOURCE_PREFIX"):
        verify.main()


def test_the_object_sets_are_compared_with_the_triples_of_the_sample():
    """An exact set must name the object of every sample triple of its predicate, and every object it names must be the
    object of a triple; a predicate of the graph needs a set. A set given up says nothing: not compared."""
    stored = {("<a>", "<type>", "<C>"), ("<b>", "<type>", "<D>"), ("<a>", "<many>", "<x>"), ("<a>", "<name>", '"n"')}
    sets = {"<type>": {"state": "exact", "members": ["<C>", "<D>"]}, "<many>": {"state": "overflow", "members": []},
            "<name>": {"state": "mixed", "members": []}}

    def objects_of(graph, p):
        return sets.get(p, {"state": "absent", "members": []})

    def match(graph, s, p, o):
        return {"rows": [{"s": t[0]} for t in stored if t[1:] == (p, o) and s in (None, t[0])]}

    def calm(graph, p, o):
        return False

    sample = sorted(stored)
    assert verify.by_objects(sample, "g", objects_of, match, calm) == (2, [], 0, 0)
    # an object missing from its set, an object no triple has, a predicate without a set
    sets["<type>"] = {"state": "exact", "members": ["<C>", "<Ghost>"]}
    probed, wrong, skipped, unread = verify.by_objects([*sample, ("<c>", "<other>", "<y>")], "g", objects_of, match, calm)
    assert (probed, skipped, unread) == (3, 0, 0)
    assert sorted(w[3] for w in wrong) == ["an object missing from its set", "an object of the set that no triple has",
                                          "no object set for a predicate of the graph"]
    # an object with too many links is not looked up, and is counted: the one no triple has goes unseen
    assert verify.by_objects(sample, "g", objects_of, match, lambda g, p, o: o == "<Ghost>")[1:] == (
        [("<b>", "<type>", "<D>", "an object missing from its set")], 0, 1)
    # beyond the predicates compared: not probed, and the report says so
    assert verify.by_objects(sample, "g", objects_of, match, calm, predicates=1)[2] == 3
    out = verify.report("k", "g", 4, 4, {**STATS, "objects_indexed": True}, sample, [], (2, [], 0), objects=(3, wrong, 1, 2))
    assert not out["complete"] and "object sets: 1 sample triples not probed (beyond 100 predicates)" in out["unchecked"]
    assert out["objects_members_not_probed"] == 2
    assert f"object sets: 2 objects of the sets not looked up (more than {verify.MAX_INCOMING} incoming links)" in out["unchecked"]
    # a graph without object sets is complete: they are optional
    assert verify.report("k", "g", 4, 4, STATS, sample, [], (2, [], 0))["object_sets"] is False
