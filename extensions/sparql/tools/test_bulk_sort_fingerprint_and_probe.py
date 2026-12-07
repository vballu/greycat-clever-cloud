"""Tools without GreyCat: the fingerprint of a sorted set, whether an index is compliant, the refusal of a shared load
balancer address, the verification probes, the alerts and the stamp of a sorted set.
The loader's full proof is checked in test_bulk_load.py. No real data."""
import io
import time
import urllib.error

import bulk_load
import benchmark
import endpoint_probe
import bulk_sort
import verify
from test_bulk_load import EMPTY_COUNTS, STATS as FULL_STATS

NT = b"""<e:a> <e:p> "one" .
<e:a> <e:q> <e:b> .
<e:b> <e:p> "two" .
"""


def test_two_sorts_of_the_same_data_have_the_same_fingerprint(tmp_path):
    """"Two sorts of the same data have the same counts and the same fingerprint" (bulk_load.stamp_of).
    values.gz carries no date in its header: otherwise the fingerprint would change on every sort."""
    stamps = []
    for name in ("one", "two"):
        out, work = tmp_path / name, tmp_path / f"{name}_work"
        out.mkdir()
        work.mkdir()
        manifest = bulk_sort.sort_all(bulk_sort.triples(io.BytesIO(NT)), out, work, log=lambda _: None)
        stamps.append((manifest["fingerprint"], bulk_load.stamp_of(manifest)))
        time.sleep(1.1)
    print("fingerprints and stamps of the two sorts:", stamps)
    assert stamps[0] == stamps[1]


def test_an_index_built_another_way_is_not_reported_as_compliant():
    """The manifest announces a word splitting (or a value key) that the graph's index does not have: the same number
    of lines, built another way. The loader must not compare only the counts and report it as compliant."""
    manifest = {"addresses": 3, "values": 2, "links": 1, "predicate_pairs": 3, "keys": 2, "words": 2,
                "value_key": 2, "word_split": 222}
    progress = {**EMPTY_COUNTS, "terms": 3, "dictionary": 3, "values": 2, "links": 1, "incoming": 1, "predicates": 3, "value_keys": 2,
                "words": 2, "finished": True, "words_finished": True, "stamped": True,
                "counted": ["dictionary", "values", "links", "incoming", "predicates", "value_keys", "words"],
                "value_keys_made": 1, "words_made": 111}
    gaps, compared, skipped = bulk_load.comparison(progress, manifest, True)
    text = bulk_load.final_message(1, compared, skipped, True)
    print(gaps, "|", text)
    assert gaps != [] or "compliant" not in text


def test_a_shared_load_balancer_address_is_always_refused():
    """benchmark.py starts concurrent clients: an address on the shared pool must be refused, however it is
    written."""
    urls = ["http://app.shared.example/sparql", "http://APP.SHARED.EXAMPLE/sparql", "http://app.shared.example./sparql",
            "http://account:password@app.shared.example/sparql", "http://app.shared.example?x=1", "http://app.shared.example#a"]
    verdicts = {url: benchmark.is_public(url) for url in urls}
    print(verdicts)
    assert all(verdicts.values())


def test_a_word_index_that_always_fails_is_not_complete(quick):
    """Any error from the word search (500, expired account, engine error) is counted as "not probed": the report
    must not say complete, and the exit code must not be 0.
    A probe that fails on a transient fault is retried. `quick`: the test does not sleep."""
    class Broken:
        def call(self, fn, args, timeout=0):
            raise urllib.error.HTTPError("http://x", 500, "engine error", None, None)
    sample = [("<e:a>", "<e:p>", '"a text"@en'), ("<e:b>", "<e:p>", '"two texts"@en')]
    words = verify.by_words(sample, "g", lambda g, s, w, lang: verify.holds_words(Broken(), g, s, w, lang))
    stats = {**FULL_STATS, "triples": 2, "pending": 0, "tidied": 0, "links": 0}
    out = verify.report("source", "g", 2, 2, stats, sample, [], (0, [], 0), None, (2, [], 0), words)
    print("words probed, missing, not probed:", words[0], len(words[1]), words[2], "; complete:", out["complete"])
    assert out["complete"] is False


def test_the_probe_reads_the_answer_not_only_the_status():
    """"ok: right answer". A probe that only read the status would call ok an endpoint that answers 200 with `false`
    to `ASK { ?s ?p ?o }` (empty storage), or with an error page."""
    def empty(url, data=None, headers=None, timeout=10):
        return 200, b'{"head":{},"boolean":false}' if data else b"<html>GreyCat maintenance in progress</html>"
    lines = []
    code = endpoint_probe.main({"PROBE_URL": "http://bridge"}, get=empty, out=lines.append)
    print(code, lines)
    assert code != 0


def test_an_alert_the_webhook_refuses_is_reported():
    def get(url, data=None, headers=None, timeout=10):
        return (403, b"refused") if "webhook" in url else (500, b"outage")
    lines = []
    endpoint_probe.main({"PROBE_URL": "http://bridge", "PROBE_WEBHOOK": "http://webhook"}, get=get, out=lines.append)
    print(lines)
    assert any("not sent" in line for line in lines)


def test_the_stamp_of_a_sorted_set_survives_rebuilt_indexes(tmp_path):
    """SORT_INDEXES_ONLY rebuilds keys.gz with the sorter's value key: the sorted set is the same (same addresses,
    values, links, same fingerprint). If the stamp tying the graph changed with the number of keys, RELOAD_VALUE_KEYS,
    made for a value index keyed differently from keys.gz, would be refused ("bound to another sorted set")."""
    out, work = tmp_path / "s", tmp_path / "w"
    out.mkdir()
    work.mkdir()
    manifest = bulk_sort.sort_all(bulk_sort.triples(io.BytesIO(NT)), out, work, log=lambda _: None)
    again = {**manifest, "keys": manifest["keys"] - 1, "value_key": 2}
    print(bulk_load.stamp_of(manifest), bulk_load.stamp_of(again))
    assert bulk_load.stamp_of(manifest) == bulk_load.stamp_of(again)
