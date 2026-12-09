import gzip
import hashlib
import io
import json
import subprocess
from pathlib import Path

import pytest

import bulk_sort

NT = b"""<e:Nantes> <e:label> "Nantes"@FR .
<e:Nantes> <e:label> "Naoned"@br .
<e:Nantes> <e:country> <e:France> .
<e:Nantes> <e:type> <e:City> .
<e:Paris> <e:label> "Paris"@fr .
<e:Paris> <e:country> <e:France> .
<e:Paris> <e:type> <e:City> .
<e:France> <e:capital> <e:Paris> .
<e:France> <e:type> <e:Country> .
<e:Nantes> <e:country> <e:France> .
<e:Paris> <e:note> "a\\tb\\nc \\u00E9" .
"""


def lines(path):
    with gzip.open(path, "rt") as f:
        return f.read().splitlines()


@pytest.fixture
def sorted_dir(tmp_path):
    out, work = tmp_path / "out", tmp_path / "work"
    out.mkdir()
    work.mkdir()
    manifest = bulk_sort.sort_all(bulk_sort.triples(io.BytesIO(NT)), out, work, log=lambda _: None)
    return out, work, manifest


def test_terms_are_sorted_unique_and_exclude_literals(sorted_dir):
    out, _, manifest = sorted_dir
    terms = lines(out / "terms.gz")
    assert terms == ["<e:City>", "<e:Country>", "<e:France>", "<e:Nantes>", "<e:Paris>", "<e:capital>",
                     "<e:country>", "<e:label>", "<e:note>", "<e:type>"]
    assert manifest["addresses"] == 10 and manifest["predicates"] == 5


def test_values_follow_subject_numbers_in_canonical_form(sorted_dir):
    out, _, _ = sorted_dir
    assert lines(out / "values.gz") == ['3\t7\t"Nantes"@fr', '3\t7\t"Naoned"@br', '4\t7\t"Paris"@fr',
                                         '4\t8\t"a\\tb\\nc é"']


def test_links_are_sorted_by_subject_and_incoming_by_object(sorted_dir):
    out, _, _ = sorted_dir
    assert lines(out / "links.gz") == ["2\t5\t4", "2\t9\t1", "3\t6\t2", "3\t9\t0", "4\t6\t2", "4\t9\t0"]
    assert lines(out / "incoming.gz") == ["0\t9\t3", "0\t9\t4", "1\t9\t2", "2\t6\t3", "2\t6\t4", "4\t5\t2"]


def test_manifest_counts_and_duplicates_and_no_leftover(sorted_dir):
    out, work, manifest = sorted_dir
    assert (manifest["read"], manifest["triples"], manifest["duplicates"]) == (11, 10, 1)
    assert (manifest["values"], manifest["links"]) == (4, 6)
    assert json.loads((out / "manifest.json").read_text()) == manifest
    assert list(work.iterdir()) == []


def test_numeric_sort_orders_numbers_not_text(tmp_path):
    with bulk_sort.sorted_gz(tmp_path / "n.gz", tmp_path, bulk_sort.NUMERIC) as f:
        f.write(b"10\t1\t2\n9\t1\t2\n100\t0\t0\n9\t0\t7\n")
    assert lines(tmp_path / "n.gz") == ["9\t0\t7", "9\t1\t2", "10\t1\t2", "100\t0\t0"]


def test_a_term_that_is_a_prefix_of_another_sorts_first(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    nt = b"<e:ab> <e:p> <e:a> .\n<e:a> <e:p> <e:ab> .\n<e:a!> <e:p> <e:a> .\n"
    bulk_sort.sort_all(bulk_sort.triples(io.BytesIO(nt)), out, tmp_path, log=lambda _: None)
    assert lines(out / "terms.gz") == ["<e:a!>", "<e:a>", "<e:ab>", "<e:p>"]
    assert lines(out / "links.gz") == ["0\t3\t1", "1\t3\t2", "2\t3\t1"]


def test_numbered_refuses_a_key_missing_from_the_terms(tmp_path):
    with gzip.open(tmp_path / "t.gz", "wb") as f:
        f.write(b"<e:a>\n<e:c>\n")
    with pytest.raises(bulk_sort.SortError):
        list(bulk_sort.numbered([b"<e:b>\tx"], tmp_path / "t.gz"))


def test_a_failing_sort_is_reported(tmp_path):
    with pytest.raises(bulk_sort.SortError):
        with bulk_sort.sorted_gz(tmp_path / "x.gz", tmp_path, ("--unknown-option",)) as f:
            pass


def test_index_files_list_subjects_by_predicate_and_by_value_key(sorted_dir):
    out, _, manifest = sorted_dir
    # 5 capital, 6 country, 7 label, 8 note, 9 type; 2 France, 3 Nantes, 4 Paris
    assert lines(out / "predicates.gz") == ["5\t2", "6\t3", "6\t4", "7\t3", "7\t4", "8\t4", "9\t2", "9\t3", "9\t4"]
    keys = [f"{bulk_sort.value_hash(p, v.encode())}\t{s}" for p, v, s in (
        (b"<e:label>", '"Nantes"@fr', 3), (b"<e:label>", '"Naoned"@br', 3), (b"<e:label>", '"Paris"@fr', 4), (b"<e:note>", '"a\\tb\\nc é"', 4))]
    assert lines(out / "keys.gz") == sorted(keys, key=lambda k: int(k.split("\t")[0]))
    assert (manifest["predicate_pairs"], manifest["keys"]) == (9, 4)


def test_hashes_give_the_reference_values():
    # GreyCat checks the same values (core_test.gcl): both sides must agree
    assert bulk_sort.text_hashes(b"<e:Nantes>") == (22268399860168101, 582825341854607868)
    assert bulk_sort.value_hash(b"<e:label>", '"Nantes"@fr'.encode()) == 1108648307479266525
    assert bulk_sort.value_hash(b"<e:label>", '"Paris"@fr'.encode()) == 496799526586027277
    assert bulk_sort.value_hash(b"<e:name>", '"Paris"@fr'.encode()) != 496799526586027277
    assert bulk_sort.text_hashes('"aé€😀\ufffdz"'.encode()) == (524506081486105569, 23134726523258768)
    assert bulk_sort.text_hashes(b"")[0] == 1025426827051516353
    long = "x" * 3000
    assert bulk_sort.value_hash(b"<e:p>", f'"{long}1"'.encode()) != bulk_sort.value_hash(b"<e:p>", f'"{long}2"'.encode())


def test_dictionary_lists_every_term_by_hash(sorted_dir):
    out, _, _ = sorted_dir
    terms = lines(out / "terms.gz")
    rows = [tuple(int(x) for x in line.split("\t")) for line in lines(out / "dictionary.gz")]
    assert [r[0] for r in rows] == sorted(r[0] for r in rows)
    assert sorted(r[2] for r in rows) == list(range(len(terms)))
    assert all((h, check) == bulk_sort.text_hashes(terms[number].encode()) for h, check, number in rows)


def test_a_value_is_keyed_once_per_subject_and_predicate(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    nt = b'<e:a> <e:p> "x" .\n<e:a> <e:q> "x" .\n<e:b> <e:p> "x" .\n'
    bulk_sort.sort_all(bulk_sort.triples(io.BytesIO(nt)), out, tmp_path, log=lambda _: None)
    by_p, by_q = bulk_sort.value_hash(b"<e:p>", b'"x"'), bulk_sort.value_hash(b"<e:q>", b'"x"')
    assert sorted(lines(out / "keys.gz")) == sorted([f"{by_p}\t0", f"{by_p}\t1", f"{by_q}\t0"])
    assert lines(out / "predicates.gz") == ["2\t0", "2\t1", "3\t0"]


def test_blank_nodes_take_the_mark_of_their_file():
    nt = b"_:b1 <e:p> _:b2 .\n"
    assert list(bulk_sort.triples(io.BytesIO(nt))) == [(b"_:b1", b"<e:p>", b"_:b2")]
    assert list(bulk_sort.triples(io.BytesIO(nt), "f1x")) == [(b"_:f1xb1", b"<e:p>", b"_:f1xb2")]
    assert bulk_sort.scope_of("a.nt") == bulk_sort.scope_of("a.nt") != bulk_sort.scope_of("b.nt")
    assert bulk_sort.scope_of("a.nt").isalnum()


def test_words_are_split_as_greycat_splits_them():
    """The same cases as words_test.gcl on the GreyCat side: both splittings must agree."""
    assert bulk_sort.split_words("ÉNERGIE, pétrole ; gaz.") == ["energie", "petrole", "gaz"]
    assert bulk_sort.split_words("L'État-providence (1945)") == ["l", "etat", "providence", "1945"]
    assert bulk_sort.split_words("Straße  Ångström\tx") == ["strasse", "angstrom", "x"]
    assert bulk_sort.split_words("gaz Gaz GAZ") == ["gaz"]
    assert bulk_sort.split_words("") == []
    # as GreyCat splits them: ligatures, fractions, full-width forms, Greek, other scripts
    assert bulk_sort.split_words("Éléphant ÇA œuvre Straße ﬁn") == ["elephant", "ca", "œuvre", "strasse", "fin"]
    assert bulk_sort.split_words("ΑΒΓ İstanbul Ångström") == ["αβγ", "istanbul", "angstrom"]
    assert bulk_sort.split_words("½ ① ｆｕｌｌ naïve São") == ["1", "2", "full", "naive", "sao"]
    assert bulk_sort.split_words("Ñandú Ærø Łódź 東京") == ["nandu", "ærø", "łodz", "東京"]
    assert bulk_sort.split_words("l’État d'eau—tiret «guillemets» a_b c·d x²") == [
        "l", "etat", "d", "eau", "tiret", "guillemets", "a", "b", "c", "x2"]


def test_words_of_a_value_follow_its_language_and_its_type():
    assert bulk_sort.words_of('"Le secteur de l\'énergie"@fr'.encode()) == ["secteur", "energie"]
    assert bulk_sort.words_of(b'"the farming sector"@en') == ["farming", "sector"]
    assert bulk_sort.words_of(b'"the vert"@fr-BE') == ["the", "vert"]
    assert bulk_sort.words_of(b'"le the"') == ["le", "the"]
    assert bulk_sort.words_of(b'"12"^^<http://www.w3.org/2001/XMLSchema#integer>') == []
    assert bulk_sort.words_of(b'"x"^^<http://www.w3.org/2001/XMLSchema#string>') == ["x"]
    # N-Triples escapes are undone before splitting
    assert bulk_sort.words_of(b'"un\\ndeux \\u00E9t\\u00E9 \\"cit\\u00E9\\" a\\\\b"') == ["un", "deux", "ete", "cite", "a", "b"]


def test_the_words_file_lists_each_word_once_per_subject(tmp_path):
    values = tmp_path / "values.gz"
    with gzip.open(values, "wb") as f:
        f.write('3\t7\t"Nantes"@fr\n3\t7\t"Naoned"@br\n3\t9\t"ville de Nantes"@fr\n4\t7\t"Paris"@fr\n'
                '4\t8\t"12"^^<http://www.w3.org/2001/XMLSchema#integer>\n'.encode())
    # "de" is a stop word, "nantes" counts only once for subject 3, "12" is not a text
    assert bulk_sort.words_file(values, tmp_path / "words.gz", tmp_path) == 4
    lines = gzip.open(tmp_path / "words.gz").read().decode().splitlines()

    def key(word):
        return bulk_sort.text_hashes(word.encode())[0]
    wanted = [f"{key('nantes')}\t3", f"{key('naoned')}\t3", f"{key('ville')}\t3", f"{key('paris')}\t4"]
    assert lines == sorted(wanted, key=lambda line: int(line.split("\t")[0]))


def test_words_follow_the_reference_shared_with_greycat():
    """The splitting follows GreyCat's, including the hard cases (vocalised Arabic, pointed Hebrew, Japanese, Thai,
    Devanagari, emoji, the Greek iota subscript, some Arabic and Syriac signs, Hangul fillers, characters newer than
    Python's Unicode). The texts and their words are the ones GreyCat returns: the same table is written in
    server/src/model/words_test.gcl and checked by GreyCat's tests."""
    reference = json.loads(Path(__file__).with_name("words_reference.json").read_text())
    assert len(reference) >= 31
    for case in reference:
        assert bulk_sort.split_words(case["text"]) == case["words"], case["text"]


def test_three_edge_cases_are_split_as_greycat_splits_them():
    """Three edge cases, with the words GreyCat returns (words_test.gcl checks them on its side): GreyCat splits the
    queries, so the sort must split the same way."""
    assert bulk_sort.split_words("a\u0345b") == ["ab"]          # the Greek iota subscript is removed like an accent
    assert bulk_sort.split_words("a\u0600b") == ["a\u0600b"]    # the Arabic number sign stays inside the word
    assert bulk_sort.split_words("a\u3164b") == ["ab"]          # the Hangul filler is removed
    # the words.gz line for the value of the GreyCat test test_a_bulk_loaded_value_is_found_by_its_own_words
    assert bulk_sort.words_of('"x\u0345y"'.encode()) == ["xy"]


def test_word_splitting_uses_none_of_pythons_unicode_tables():
    """Python 3.13 and 3.15 have different Unicode tables. The splitting reads only word_table.tsv: the same text
    gives the same words under any Python version.
    The splitting of the whole of Unicode is therefore summed up by a fingerprint, computed under Python 3.13 and
    under 3.15: both must give the same one. uv provides each version, downloading it if missing and checking it
    against the hash it carries: on the platform, verify.sh only leaves uv its managed Pythons, where only 3.15 is
    managed. The test never skips: a skip would be a silent failure."""
    code = ("import hashlib, bulk_sort\n"
            "h = hashlib.sha256()\n"
            "for c in range(0x110000):\n"
            "    if not 0xD800 <= c <= 0xDFFF:\n"
            "        h.update(bulk_sort.fold('a' + chr(c) + 'b').encode() + b'\\n')\n"
            "print(h.hexdigest())\n")
    here = Path(__file__).parent
    digests = {}
    for version in ("3.13", "3.15"):
        # --no-project: bulk_sort.py and common.py only read the standard library; the working folder provides bulk_sort
        done = subprocess.run(["uv", "run", "--no-project", "--python", version, "python", "-c",
                               "import sys; print('.'.join(map(str, sys.version_info[:2])))\n" + code],
                              capture_output=True, text=True, cwd=here)
        assert done.returncode == 0, (version, done.stderr)
        ran, digest = done.stdout.split()
        assert ran == version, (version, ran)
        digests[version] = digest
    assert len(set(digests.values())) == 1, digests
    source = (here / "bulk_sort.py").read_text()
    assert "unicodedata" not in source and ".casefold(" not in source


def test_the_table_reads_ranges_and_separators(tmp_path):
    table = tmp_path / "table.tsv"
    table.write_bytes("# comment\né\te\n\u00a0\u00a9\t_\n\u0300\u036f\t\n½\t1_2\n".encode())
    read = bulk_sort.read_words_table(table)
    assert read[ord("é")] == "e" and read[0xA0] == read[0xA5] == read[0xA9] == " "
    assert read[0x300] == read[0x36F] == "" and read[ord("½")] == "1 2"
    # ASCII: letters and digits in lower case, everything else separates; a missing character stays itself
    assert read[ord("A")] == "a" and read[ord("7")] == "7" and read[ord("_")] == " " and read[0] == " " and read[10] == " "
    assert ord("東") not in read
    table.write_bytes("abc\tx\n".encode())
    with pytest.raises(bulk_sort.SortError):
        bulk_sort.read_words_table(table)


def test_the_manifest_says_how_its_indexes_were_made(sorted_dir):
    """The manifest says how the value index key is computed, so that the loader does not empty, on every run, an
    index already built that way. The word splitting has its own number too."""
    _, _, manifest = sorted_dir
    assert manifest["value_key"] == bulk_sort.VALUE_KEY == 1
    assert bulk_sort.words_cut() == bulk_sort.words_cut() > 0


def test_the_object_sets_list_the_distinct_objects_of_each_predicate(sorted_dir):
    """objects.gz: the distinct objects of each predicate by number, in order; <e:label> and <e:note> (7, 8) have literal
    objects, given as -2. The manifest counts the lines, carries their fingerprint and the ceiling."""
    out, _, manifest = sorted_dir
    assert lines(out / "objects.gz") == ["5\t4", "6\t2", "7\t-2", "8\t-2", "9\t0", "9\t1"]
    assert manifest["objects"] == 6 and manifest["objects_max"] == bulk_sort.OBJECTS_MAX
    assert manifest["hashes"]["objects.gz"] == bulk_sort.gz_digest(out / "objects.gz")[1]


def test_beyond_the_ceiling_a_predicate_is_one_line(tmp_path, monkeypatch):
    """A predicate with more distinct objects than OBJECTS_MAX is one line, -1; a predicate with a literal object is
    -2 whatever its links; an object linked twice counts once. The summary says it, to judge the ceiling."""
    monkeypatch.setattr(bulk_sort, "OBJECTS_MAX", 2)
    with bulk_sort.plain_gz(tmp_path / "values.gz") as values:
        values.write(b'1\t7\t"x"\n')
    with bulk_sort.plain_gz(tmp_path / "links.gz") as links:
        links.write(b"1\t5\t10\n1\t5\t11\n2\t5\t12\n1\t6\t10\n2\t6\t10\n3\t6\t9\n1\t7\t3\n")
    count, sizes = bulk_sort.objects_file(tmp_path / "values.gz", tmp_path / "links.gz", tmp_path / "objects.gz")
    assert lines(tmp_path / "objects.gz") == ["5\t-1", "6\t9", "6\t10", "7\t-2"]
    assert count == 4 and sizes == {5: -1, 6: 2, 7: -2}
    summary = bulk_sort.objects_summary(sizes)
    assert "1 predicates kept" in summary and "1 beyond 2 objects" in summary and "1 with a literal object" in summary


def test_the_ceiling_of_the_object_sets_is_the_one_of_greycat():
    """The sort and GreyCat give up a set at the same size: a larger ceiling in the sort would make GreyCat give it up
    itself, a smaller one would leave out sets GreyCat would keep."""
    import re
    graph = (Path(__file__).resolve().parent.parent / "server" / "src" / "model" / "graph.gcl").read_text()
    assert re.findall(r"static OBJECTS_MAX: int = (\d+);", graph) == [str(bulk_sort.OBJECTS_MAX)]


def test_a_comment_in_the_word_table_never_changes_the_word_splitting_number(tmp_path):
    """The word splitting number is computed over the lines the sort reads, not over the raw bytes: adding, changing or
    removing a comment or a blank line keeps it, so a translated header never makes the loader rebuild a word index.
    Changing a table line changes it."""
    table = tmp_path / "word_table.tsv"
    table.write_bytes("# comment\né\te\n ©\t_\n".encode())
    base = bulk_sort.words_cut(table)
    table.write_bytes("# another comment\n# and a second one\n\né\te\n\n ©\t_\n".encode())
    assert bulk_sort.words_cut(table) == base
    table.write_bytes("é\te\n ©\t_\n".encode())
    assert bulk_sort.words_cut(table) == base
    table.write_bytes("# comment\né\tf\n ©\t_\n".encode())
    assert bulk_sort.words_cut(table) != base
    table.write_bytes("# comment\né\te\n ¨\t_\n".encode())
    assert bulk_sort.words_cut(table) != base


def test_two_sorted_sets_with_the_same_counts_do_not_have_the_same_fingerprint(sorted_dir, tmp_path):
    """The fingerprint of a sorted set is computed over the content, neither over its counts nor over its compressed
    files, which gzip dates: the same data give it again on every sort, other data do not."""
    out, _, manifest = sorted_dir
    again, other = tmp_path / "again", tmp_path / "other"
    again.mkdir()
    other.mkdir()
    same = bulk_sort.sort_all(bulk_sort.triples(io.BytesIO(NT)), again, tmp_path, log=lambda _: None)
    changed = bulk_sort.sort_all(bulk_sort.triples(io.BytesIO(NT.replace(b"Naoned", b"Nantez"))), other, tmp_path, log=lambda _: None)
    counts = ("read", "triples", "addresses", "predicates", "values", "links", "predicate_pairs", "keys")
    assert [same[k] for k in counts] == [manifest[k] for k in counts] == [changed[k] for k in counts]
    assert same["fingerprint"] == manifest["fingerprint"] != changed["fingerprint"]
    assert same["hashes"] == manifest["hashes"] and len(manifest["fingerprint"]) == 32
    # only the files touched by the changed value have another fingerprint
    differ = {name for name in manifest["hashes"] if manifest["hashes"][name] != changed["hashes"][name]}
    assert differ == {"values.gz", "keys.gz"}
    assert bulk_sort.data_digest(out) == manifest["fingerprint"]


def test_the_fingerprint_of_a_file_is_that_of_its_lines_not_of_its_compression(tmp_path):
    """Two sorts of the same data have the same fingerprint, although gzip.open dates its header. The fingerprint is
    that of the decompressed lines; and the files written by the sort are not dated."""
    lines = b"1\ta\n2\tb\n"
    (tmp_path / "a.gz").write_bytes(gzip.compress(lines, compresslevel=1, mtime=1))
    (tmp_path / "b.gz").write_bytes(gzip.compress(lines, compresslevel=9, mtime=2_000_000_000))
    assert (tmp_path / "a.gz").read_bytes() != (tmp_path / "b.gz").read_bytes()
    assert bulk_sort.gz_digest(tmp_path / "a.gz") == bulk_sort.gz_digest(tmp_path / "b.gz") == (2, hashlib.sha256(lines).hexdigest()[:32])
    for name in ("c.gz", "d.gz"):
        with bulk_sort.plain_gz(tmp_path / name) as f:
            f.write(lines)
    assert (tmp_path / "c.gz").read_bytes() == (tmp_path / "d.gz").read_bytes()
    assert (tmp_path / "c.gz").read_bytes()[4:8] == b"\0\0\0\0"


def test_a_file_read_by_a_partial_sort_must_be_the_one_of_the_manifest(sorted_dir, tmp_path):
    """SORT_WORDS_ONLY, SORT_INDEXES_ONLY and SORT_DICTIONARY_ONLY rebuild a file from the files in the Cellar. Each file
    read is compared with its fingerprint before it is used, and a manifest without fingerprints is refused."""
    out, _, manifest = sorted_dir
    assert bulk_sort.checked_input(out / "values.gz", "values.gz", manifest) == out / "values.gz"
    with pytest.raises(bulk_sort.SortError, match="is not the file the manifest describes"):
        bulk_sort.checked_input(out / "links.gz", "values.gz", manifest)
    old = {k: v for k, v in manifest.items() if k not in ("hashes", "fingerprint")}
    with pytest.raises(bulk_sort.SortError, match="is not the file the manifest describes"):
        bulk_sort.checked_input(out / "values.gz", "values.gz", old)


def test_one_partial_mode_at_a_time_and_only_known_values(monkeypatch, tmp_path):
    import common
    monkeypatch.setattr(common, "s3_client", lambda: None)
    monkeypatch.setenv("SORTED_SET_PREFIX", "sort/g")
    monkeypatch.setenv("WORK_DIR", str(tmp_path))
    for name in ("SORT_WORDS_ONLY", "SORT_INDEXES_ONLY", "SORT_DICTIONARY_ONLY", "SORT_OBJECTS_ONLY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SORT_WORDS_ONLY", "1")
    monkeypatch.setenv("SORT_INDEXES_ONLY", "1")
    with pytest.raises(bulk_sort.SortError, match="one partial mode at a time"):
        bulk_sort.main()
    monkeypatch.delenv("SORT_INDEXES_ONLY")
    monkeypatch.setenv("SORT_WORDS_ONLY", "yes")
    with pytest.raises(bulk_sort.SortError, match="unknown value"):
        bulk_sort.main()


def test_the_manifest_is_uploaded_last(monkeypatch, tmp_path):
    """The manifest describes files that must all be uploaded already. If the upload is cut before it, the old
    manifest stays, and its fingerprints no longer match the files: the loader refuses."""
    import common
    uploaded = []

    class S3:
        def upload_file(self, local, bucket, key):
            uploaded.append(key.rsplit("/", 1)[-1])

        def get_object(self, Bucket, Key):
            return {"Body": io.BytesIO(json.dumps(MANIFEST_OF["it"]).encode())}

        def download_file(self, bucket, key, target):
            Path(target).write_bytes((SORTED["out"] / key.rsplit("/", 1)[-1]).read_bytes())

    out, work = tmp_path / "out", tmp_path / "work"
    out.mkdir()
    work.mkdir()
    MANIFEST_OF["it"] = bulk_sort.sort_all(bulk_sort.triples(io.BytesIO(NT)), out, work, log=lambda _: None)
    SORTED["out"] = out
    monkeypatch.setattr(common, "s3_client", lambda: S3())
    monkeypatch.setenv("SORTED_SET_PREFIX", "sort/g")
    monkeypatch.setenv("WORK_DIR", str(tmp_path / "work_dir"))
    for mode in ("SORT_WORDS_ONLY", "SORT_INDEXES_ONLY", "SORT_DICTIONARY_ONLY", "SORT_OBJECTS_ONLY"):
        for other in ("SORT_WORDS_ONLY", "SORT_INDEXES_ONLY", "SORT_DICTIONARY_ONLY", "SORT_OBJECTS_ONLY"):
            monkeypatch.delenv(other, raising=False)
        monkeypatch.setenv(mode, "1")
        uploaded.clear()
        bulk_sort.main()
        assert uploaded[-1] == "manifest.json" and uploaded.count("manifest.json") == 1, mode
    assert bulk_sort.OUTPUTS[-1] == "manifest.json"


MANIFEST_OF, SORTED = {}, {}


def test_a_line_oxigraph_refuses_stops_the_sort_with_one_line_not_a_traceback():
    """`"x"^^rdf:langString` is refused by Oxigraph. The sort does not stop on a traceback: it stops on a SortError,
    which the script writes as a single "STOPPED" line."""
    bad = b'<e:s> <e:p> "the text"^^<http://www.w3.org/1999/02/22-rdf-syntax-ns#langString> .\n'
    with pytest.raises(bulk_sort.SortError, match="source unreadable by Oxigraph"):
        list(bulk_sort.triples(io.BytesIO(b'<e:s> <e:p> "good" .\n' + bad)))
    with pytest.raises(bulk_sort.SortError):
        list(bulk_sort.triples(io.BytesIO(b"not n-triples\n")))
    assert len(list(bulk_sort.triples(io.BytesIO(b'<e:s> <e:p> "good"@FR .\n')))) == 1


RDF12 = [
    (b'<http://example.org/s> <http://example.org/p> "v"@en--ltr .\n', "direction"),
    (b'<http://example.org/s> <http://example.org/p> "v"@ar-eg--rtl .\n', "direction"),
    (b'<http://example.org/s> <http://example.org/p> '
     b'<<( <http://example.org/a> <http://example.org/b> <http://example.org/c> )>> .\n', "triple_term"),
    (b'<http://example.org/s> <http://example.org/p> <<( <http://example.org/a> <http://example.org/b> "x" )>> .\n',
     "triple_term"),
    (b'<http://example.org/s> <http://example.org/p> '
     b'<<( _:x <http://example.org/b> <<( <http://example.org/a> <http://example.org/b> "y"@fr--ltr )>> )>> .\n',
     "triple_term"),
]


def test_rdf_1_2_terms_are_set_aside_counted_and_reported(tmp_path):
    """pyoxigraph reads RDF 1.2: triple terms and literals with a base direction. Stored by GreyCat, they would stop
    the embedded Oxigraph architecture from reading the union back (500 for everyone). Each RDF 1.2 line is set
    aside, counted and reported at the end; the other lines are sorted."""
    good = b'<http://example.org/s> <http://example.org/p> "v"@en .\n'
    for line, kind in RDF12:
        with pytest.raises(bulk_sort.SortError, match="RDF 1.2"):
            list(bulk_sort.triples(io.BytesIO(good + line)))
        rejected = bulk_sort.Rejected()
        kept = list(bulk_sort.triples(io.BytesIO(good + line + good), rejected=rejected))
        assert kept == [(b"<http://example.org/s>", b"<http://example.org/p>", b'"v"@en')] * 2, line
        assert len(rejected) == 1 and getattr(rejected, "triple_terms" if kind == "triple_term" else "directions") == 1, line
    out, work = tmp_path / "out", tmp_path / "work"
    out.mkdir()
    work.mkdir()
    rejected, told = bulk_sort.Rejected(), []
    source = good + b"".join(line for line, _ in RDF12)
    manifest = bulk_sort.sort_all(bulk_sort.triples(io.BytesIO(source), rejected=rejected), out, work, told.append, rejected)
    assert manifest["rejects"] == len(RDF12) and manifest["read"] == 1
    assert any(t.startswith("SET ASIDE: 5 triple(s)") and "3 with a triple term" in t and "2 with a literal" in t for t in told)
    assert lines(out / "terms.gz") == ["<http://example.org/p>", "<http://example.org/s>"]
    assert all("<<" not in v and "--" not in v for v in lines(out / "values.gz"))
