import io

import pytest

import convert_turtle

GOOD = [
    '<http://example.org/resource/Chat> <http://www.w3.org/2000/01/rdf-schema#label> "Chat"@fr .',
    '<http://example.org/resource/Chat> <http://example.org/ontology/pageID> '
    '"42"^^<http://www.w3.org/2001/XMLSchema#integer> .',
    '<http://example.org/resource/Chat> <http://example.org/ontology/x> <http://example.org/resource/Félin> .',
]
BAD = '<http://example.org/resource/A B> <http://example.org/p> "x" .'
BASE = "http://example.org/"


def run(lines, size=2, base=BASE):
    out = io.BytesIO()
    stats, samples = convert_turtle.convert(lines, out, size, base)
    return stats, samples, out.getvalue().decode().splitlines()


def test_dest_name():
    assert convert_turtle.dest_name("raw/example/en/a_lang=en.ttl.bz2") == "a_lang=en.nt.gz"
    assert convert_turtle.dest_name("x/labels.ttl.gz") == "labels.nt.gz"
    with pytest.raises(ValueError):
        convert_turtle.dest_name("x/readme.txt")


def test_convert_writes_one_valid_triple_per_line():
    stats, samples, lines = run(["# started 2022", *GOOD, ""])
    assert stats == {"lines": 5, "triples": 3, "rejects": 0, "mode": "lines"} and samples == []
    assert lines == GOOD


def test_convert_rejects_only_the_invalid_line_of_a_block():
    stats, samples, lines = run([GOOD[0], BAD, GOOD[1], GOOD[2]])
    assert (stats["lines"], stats["triples"], stats["rejects"]) == (4, 3, 1)
    assert lines == GOOD
    assert len(samples) == 1 and "A B" in samples[0]


def test_convert_normalises_terms():
    _, _, lines = run(['<http://example.org/s> <http://example.org/p> "x"^^<http://www.w3.org/2001/XMLSchema#string> .',
                       '<http://example.org/s> <http://example.org/p> "caf\\u00E9"@FR .'])
    assert lines == ['<http://example.org/s> <http://example.org/p> "x" .',
                     '<http://example.org/s> <http://example.org/p> "café"@fr .']


def test_convert_reads_real_turtle_as_one_document():
    ttl = ["@prefix ex: <http://example.org/> .", "ex:s a ex:C ;", '  ex:p "v" .']
    stats, _, lines = run(ttl, size=2)
    assert stats["mode"] == "document" and stats["triples"] == 2 and stats["lines"] == 3
    assert sorted(lines) == ['<http://example.org/s> <http://example.org/p> "v" .',
                             "<http://example.org/s> <http://www.w3.org/1999/02/22-rdf-syntax-ns#type> "
                             "<http://example.org/C> ."]


def test_convert_empty_input():
    stats, samples, lines = run([])
    assert stats["triples"] == 0 and lines == [] and samples == []


def test_real_turtle_resolves_relative_iris_against_the_base():
    ttl = ["@base <> .", "@prefix g: <http://example.net/> .", "<> g:p 1 .", "<x> g:p 2 ."]
    stats, _, lines = run(ttl)
    assert stats["triples"] == 2
    assert sorted(lines)[0].startswith("<http://example.org/> <http://example.net/p>")
    assert sorted(lines)[1].startswith("<http://example.org/x> <http://example.net/p>")
    # without a base, a statement with a relative IRI is rejected, never written against a made-up base
    stats, samples, lines = run(ttl, base=None)
    assert (stats["triples"], stats["rejects"]) == (0, 2) and lines == [] and len(samples) == 2


def test_unreadable_file_is_reported_not_raised(monkeypatch):
    def boom(key, dest, base):
        raise SyntaxError("broken")

    monkeypatch.setattr(convert_turtle, "convert_file", boom)
    stats, samples = convert_turtle.convert_in_process(("p/a.ttl.bz2", "d/", BASE))
    assert stats["file"] == "a.nt.gz" and "broken" in stats["error"] and samples == []


def test_large_real_turtle_is_streamed_block_by_block():
    ttl = ["@prefix ex: <http://example.org/> ."] + [f'ex:s{i} ex:p "v{i}" ;' + f' ex:q ex:o{i} .' for i in range(25)]
    stats, _, lines = run(ttl, size=4)
    assert stats["mode"] == "document" and stats["triples"] == 50 and stats["lines"] == 26
    assert len(lines) == 50 and "interrupted" not in stats


def test_real_turtle_rejects_only_the_invalid_statement():
    ttl = ["# dump", "@prefix ex: <http://example.org/> .", 'ex:a ex:p "1" ,', '\t\t"1b" .',
           "@prefix f: <http://example.net/> .", "ex:c ex:p <http://example.org/bad iri> ,", "\t\tex:ok .",
           'f:d ex:p "4" .']
    for size in (1, 2, 50):
        stats, samples, lines = run(ttl, size=size)
        assert stats["mode"] == "document" and stats["lines"] == 8
        assert (stats["triples"], stats["rejects"]) == (3, 1)
        assert sorted(lines) == ['<http://example.net/d> <http://example.org/p> "4" .',
                                 '<http://example.org/a> <http://example.org/p> "1" .',
                                 '<http://example.org/a> <http://example.org/p> "1b" .']
        assert len(samples) == 1 and "bad iri" in samples[0]


def test_must_convert():
    assert convert_turtle.must_convert(None)
    assert not convert_turtle.must_convert({"triples": 3})
    assert convert_turtle.must_convert({"interrupted": "Parser error at line 3"})
    # the note stored in the manifests already in the Cellar
    assert not convert_turtle.must_convert({"interrupted": "truncated compressed file: x"})


def test_truncated_compressed_file_keeps_what_precedes():
    def lines():
        yield GOOD[0]
        yield GOOD[1]
        raise EOFError("Compressed file ended before the end-of-stream marker was reached")

    stats, _, out = run(lines())
    assert out == GOOD[:2] and stats["triples"] == 2 and "truncated" in stats["interrupted"]


# Fail fast: a badly written setting, an unreadable manifest, failed files.

class Shelf:
    """The conversion's Cellar: two sources, no manifest yet. `cut`: every read fails."""

    def __init__(self, cut=False):
        self.cut, self.put = cut, {}

    def get_object(self, Bucket, Key):
        if self.cut:
            raise ConnectionError("the Cellar does not answer")
        error = Exception(Key)
        error.response = {"Error": {"Code": "NoSuchKey"}}
        raise error

    def get_paginator(self, name):
        class Pages:
            def paginate(self, Bucket, Prefix):
                return [{"Contents": [{"Key": "src/a.ttl.gz", "Size": 1}, {"Key": "src/b.ttl.gz", "Size": 2}]}]
        return Pages()

    def put_object(self, Bucket, Key, Body):
        self.put[Key] = Body


class Here:
    """A process pool that works in this process, for the tests."""

    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def imap_unordered(self, fn, items):
        return map(fn, items)


def conversion_env(monkeypatch, shelf, **env):
    import common
    monkeypatch.setattr(common, "s3_client", lambda: shelf)
    monkeypatch.setattr(convert_turtle, "Pool", Here)
    monkeypatch.delenv("CONVERT_PROCESSES", raising=False)
    for name, value in {"SOURCE_PREFIX": "src/", "DEST_PREFIX": "dst/", "CELLAR_BUCKET": "b", "BASE_IRI": BASE, **env}.items():
        monkeypatch.setenv(name, value)


@pytest.mark.parametrize("value", [None, "", "  "])
def test_a_missing_base_iri_stops_the_conversion_before_the_cellar(monkeypatch, value):
    """No dataset is a default for BASE_IRI: a dump of another dataset would have its relative IRIs resolved against
    it, silently. Without BASE_IRI, the conversion stops, and says what to set."""
    conversion_env(monkeypatch, None)
    if value is None:
        monkeypatch.delenv("BASE_IRI")
    else:
        monkeypatch.setenv("BASE_IRI", value)
    import common
    monkeypatch.setattr(common, "s3_client", lambda: pytest.fail("the Cellar was read before the settings"))
    with pytest.raises(SystemExit, match="BASE_IRI: required"):
        convert_turtle.main()


@pytest.mark.parametrize("value", ["relative/", "not an iri", "http://exa mple/", "http://example.org/<x>"])
def test_a_malformed_base_iri_stops_the_conversion_before_the_cellar(monkeypatch, value):
    """A BASE_IRI that is not an absolute IRI stops the conversion before the Cellar is read. Given to the parser, it
    would reject every statement of a document, and the file would enter the manifest with 0 triples, the conversion
    ending in success and never converting it again."""
    conversion_env(monkeypatch, None, BASE_IRI=value)
    import common
    monkeypatch.setattr(common, "s3_client", lambda: pytest.fail("the Cellar was read before the settings"))
    with pytest.raises(SystemExit, match="BASE_IRI: .* is not an absolute IRI"):
        convert_turtle.main()


def test_the_checked_base_iri_is_the_one_the_files_are_converted_with(monkeypatch):
    """Surrounding spaces are removed, and that checked value reaches the conversion of each file."""
    assert convert_turtle.base_iri({"BASE_IRI": " http://example.org/ \n"}) == BASE
    shelf, seen = Shelf(), []
    conversion_env(monkeypatch, shelf, BASE_IRI="  http://example.org/  ")

    def convert_file(key, dest, base):
        seen.append(base)
        return {"source": key, "file": convert_turtle.dest_name(key), "lines": 1, "triples": 1, "rejects": 0, "bytes": 1,
                "seconds": 0}, []

    monkeypatch.setattr(convert_turtle, "convert_file", convert_file)
    assert convert_turtle.main() == 0
    assert seen == [BASE, BASE]


@pytest.mark.parametrize("value", ["0", "four", "-2"])
def test_a_badly_written_process_count_stops_the_conversion_before_the_cellar(monkeypatch, value):
    """CONVERT_PROCESSES is read as a bounded number: "four" stops the tool naming the setting, and so does "0"."""
    conversion_env(monkeypatch, None, CONVERT_PROCESSES=value)
    import common
    monkeypatch.setattr(common, "s3_client", lambda: pytest.fail("the Cellar was read before the settings"))
    with pytest.raises(SystemExit, match="CONVERT_PROCESSES"):
        convert_turtle.main()


def test_a_manifest_that_cannot_be_read_stops_the_conversion(monkeypatch):
    """An unreadable manifest in the Cellar stops the conversion: taken for a missing one, it would start from scratch
    and replace the manifest of everything already done. Only a missing manifest (NoSuchKey) means a first conversion."""
    conversion_env(monkeypatch, Shelf(cut=True))
    with pytest.raises(ConnectionError):
        convert_turtle.main()


def test_files_that_fail_make_the_conversion_end_in_failure(monkeypatch, capsys):
    """An unreadable file does not stop the others, but the conversion then ends in failure, not with "finished"."""
    shelf = Shelf()
    conversion_env(monkeypatch, shelf)

    def convert_file(key, dest, base):
        assert base == BASE
        if key.endswith("b.ttl.gz"):
            raise SyntaxError("unreadable")
        return {"source": key, "file": convert_turtle.dest_name(key), "lines": 1, "triples": 1, "rejects": 0, "bytes": 1,
                "seconds": 0}, []

    monkeypatch.setattr(convert_turtle, "convert_file", convert_file)
    assert convert_turtle.main() == 1
    out = capsys.readouterr().out
    assert "FAILED" in out and "b.nt.gz" in out
    assert b"a.nt.gz" in shelf.put["dst/manifest.json"]
