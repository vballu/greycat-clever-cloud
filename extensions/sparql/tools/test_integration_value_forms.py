"""No value form differs between the bulk sort (Oxigraph) and GreyCat.

A bulk load stores values in the form Oxigraph writes. GreyCat computes its own form when a value is looked up, added
or removed: if the two differ, the loaded value cannot be found by its value, is added a second time, and cannot be
removed. These tests compare the two forms, and the words drawn from them, against a real GreyCat started locally
(bulk_api::bulk_forms): for every Unicode character, for escapes, language tags and datatypes, and for random sequences
of combining marks. Same requirements as test_integration_loading.py.
"""
import io
import random
import uuid

import pytest

import bulk_sort
from test_integration_loading import greycat  # noqa: F401

EVERY = [c for c in range(0, 0x110000) if not 0xD800 <= c <= 0xDFFF]


def written(c):
    """A character as an N-Triples source writes it: raw when the syntax allows it, escaped otherwise."""
    if c in (0x22, 0x5C) or c < 0x20 or c == 0x7F:
        return "\\u%04X" % c
    return chr(c)


def sources():
    out = []
    # every Unicode character, in batches of 16
    for i in range(0, len(EVERY), 16):
        out.append('"' + "".join("a" + written(c) for c in EVERY[i:i + 16]) + '"')
    # short escapes, language tags, datatypes
    out += ['"t\\tb\\bn\\nr\\rf\\fq\\"a\\\'s\\\\"', '"x"@EN-us', '"x"@fr-BE', '"Le chat"@FR', '"The cat"@en-GB',
            '"x"^^<http://www.w3.org/2001/XMLSchema#string>', '"01"^^<http://www.w3.org/2001/XMLSchema#integer>',
            '"the text"^^<http://www.w3.org/1999/02/22-rdf-syntax-ns#langString>',
            '"some html"^^<http://www.w3.org/1999/02/22-rdf-syntax-ns#HTML>',
            '"fake type"^^<http://example.org/XMLSchema#string>',
            '"\\\\u0041 backslash"', '"\\\\\\\\n two backslashes"', '"ends with a backslash\\\\"', '"quote \\" in the middle"@en',
            '"\\u00e9\\U0001F600 \\u0041"', '"a\\u0000b"', '"\\uFFFE \\uffff \\U0001FFFE \\uFDD0"', '"unterminated', '"x"@', '"x"^^<unterminated']
    # sequences of combining marks out of canonical order: Arabic, Hebrew, Greek, Latin, Thai, Tibetan
    rng = random.Random(3)
    marks = [*range(0x591, 0x5C8), *range(0x610, 0x61B), *range(0x64B, 0x660), 0x670, *range(0x6D6, 0x6EE), *range(0x711, 0x74B),
             *range(0x93C, 0x94E), *range(0xE31, 0xE4F), *range(0x1DC0, 0x1E00), *range(0x20D0, 0x20F1), *range(0x300, 0x370),
             0x345, 0x3099, 0x309A, *range(0xFE20, 0xFE30), *range(0x1D165, 0x1D1AE)]
    bases = [0x61, 0x5D0, 0x628, 0x3B1, 0x915, 0xE01, 0x41, 0xC5, 0x1E9B, 0xAC00, 0x212B, 0xFB01, 0x130, 0xDF, 0x3A3]
    for _ in range(20000):
        text = ""
        for _ in range(rng.randint(1, 3)):
            text += chr(rng.choice(bases)) + "".join(chr(rng.choice(marks)) for _ in range(rng.randint(1, 4)))
        out.append('"' + text + '"')
    return out


def oxigraph(source):
    """The form Oxigraph gives a value (the one the bulk sort stores), or None if it refuses it."""
    try:
        (t,) = bulk_sort.triples(io.BytesIO(f"<e:s> <e:p> {source} .\n".encode()))
        return t[2].decode()
    except bulk_sort.SortError:
        return None


def greycat_forms(greycat, lines):
    name = f"import/forms_{uuid.uuid4().hex[:8]}"
    path = greycat.put_file(name, "".join(line + "\n" for line in lines).encode())
    try:
        out = greycat.get_file(greycat.call("bulk_api::bulk_forms", [path], 600)).decode().split("\n")
    finally:
        # `.forms`: the suffix of the file bulk_forms writes in GreyCat
        for remote in (name, name + ".forms"):
            try:
                greycat.delete_file(remote)
            except OSError:
                pass
    assert len(out) == len(lines) + 1 and out[-1] == ""
    return [(None, "") if line == "ERR" else (line.partition("\t")[0], line.partition("\t")[2].strip()) for line in out[:-1]]


# The first test of the module also counts the start of its GreyCat, which can pass the suite's 30 s on a loaded
# machine.
@pytest.mark.timeout(120)  # the start of the module's GreyCat and every value written both ways
def test_every_value_has_the_same_form_and_the_same_words_on_both_sides(greycat):
    src = sources()
    # (a raw line feed or carriage return is not allowed in a value: they are written escaped)
    assert len(src) > 89_000 and not any("\n" in s or "\r" in s for s in src)
    theirs = greycat_forms(greycat, src)
    forms, refused, words = [], [], []
    for source, (form, cut) in zip(src, theirs):
        mine = oxigraph(source)
        shown = source.encode("unicode_escape")[:80]
        if (mine is None) != (form is None):
            refused.append((shown, mine, form))
        elif mine is not None and mine != form:
            forms.append((shown, mine.encode("unicode_escape")[:80], form.encode("unicode_escape")[:80]))
        elif mine is not None and " ".join(bulk_sort.words_of(mine.encode())) != cut:
            words.append((shown, bulk_sort.words_of(mine.encode()), cut))
    assert forms == [], f"{len(forms)} different forms: {forms[:5]}"
    assert refused == [], f"{len(refused)} values accepted on one side only: {refused[:5]}"
    assert words == [], f"{len(words)} different word splits: {words[:5]}"


@pytest.mark.parametrize("value", ["a￾b", "a￿b ￾", "simple", "\U0001fffe é"])
def test_a_value_with_a_noncharacter_is_found_added_once_and_removed(greycat, tmp_path_factory, tmp_path, value):
    """End to end, through both ways of loading: the value is found by its value, is not added a second time, and can
    be removed."""
    import bulk_load
    from test_integration_loading import fresh, load
    line = f'<e:s> <e:label> "{value}" .'
    out, work = tmp_path_factory.mktemp("forms"), tmp_path_factory.mktemp("forms_work")
    manifest = bulk_sort.sort_all(bulk_sort.triples(io.BytesIO((line + "\n").encode())), out, work, log=lambda _: None)
    canonical = oxigraph(f'"{value}"')
    for graph, bulk in (("forms_bulk", True), ("forms_one_by_one", False)):
        fresh(greycat, graph)
        if bulk:
            assert bulk_load.check(load(greycat, graph, (out, manifest), tmp_path)[0], manifest) == []
        else:
            assert greycat.call("load_api::ingest", [graph, [line]])["added"] == 1
        found = greycat.call("sparql_api::match", [graph, None, "<e:label>", canonical, 0, 10])["rows"]
        assert [(r["s"], r["o"]) for r in found] == [("<e:s>", canonical)], graph
        assert greycat.call("load_api::ingest", [graph, [line]])["added"] == 0, graph
        assert greycat.call("load_api::remove_triples", [graph, [line]])["removed"] == 1, graph
        assert greycat.call("sparql_api::match", [graph, "<e:s>", None, None, 0, 10])["rows"] == [], graph
        fresh(greycat, graph)


# --- language tags and blank node labels ----------------------------------------------------------------------------
#
# GreyCat never stores a term that the embedded Oxigraph architecture cannot read back. That architecture reads back
# each stored term with `oxrdf::Term::from_str`: a language tag through `LanguageTag::parse` (the one behind
# pyoxigraph's `Literal` constructor), a blank node label through the grammar (pyoxigraph's N-Triples reader), and cut
# in addition at two consecutive dots and at any whitespace. These tests compare GreyCat (bulk_api::bulk_forms, the
# reading of a term on input) with pyoxigraph on random labels and on the edge cases of the grammar.

def language_tags():
    """Several hundred tags: well formed, malformed, at the bounds of each rule of RFC 5646."""
    rng = random.Random(17)
    letters, digits = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ", "0123456789"

    def word(size, alphabet):
        return "".join(rng.choice(alphabet) for _ in range(size))

    out = ["en", "EN-us", "x-a", "i-ami", "I-KLINGON", "en-GB-oed", "zh-min-nan", "sgn-BE-FR", "art-lojban", "i-xyz",
           "en-x", "en-a", "x", "x-", "a", "a-b", "abcdefghi", "en-us-us", "qaa-aaa-aaa-aaa-aaa", "en-a-bb-x-c", "en-123",
           "en-1234", "en-12345", "de-CH-1901", "zh-Hant-TW", "es-419", "sl-rozaj-biske", "en-a-x-b", "en-x-abcdefghi",
           "en-a-bbb-b-ccc", "en-Latn-US-x-twain", "en-1a2b", "en-a1b2c", "en-123a", "en-a-b", "en-aaa-bbb-ccc-ddd"]
    shapes = [(2, letters), (3, letters), (4, letters), (5, letters), (8, letters), (9, letters), (1, letters), (1, digits),
              (2, digits), (3, digits), (4, digits), (4, letters + digits), (5, letters + digits), (8, letters + digits), (9, letters + digits)]
    for _ in range(1200):
        parts = []
        for k in range(rng.randint(1, 6)):
            size, alphabet = rng.choice(shapes)
            if k == 0 and rng.random() < 0.7:
                size, alphabet = rng.choice([(2, letters), (3, letters), (4, letters), (5, letters), (8, letters), (9, letters), (1, "xXi")])
            parts.append(word(size, alphabet))
        tag = "-".join(parts)
        # a tag does not start with a digit here: the line would not be a term at all
        if tag[0] in digits:
            continue
        out.append(tag)
    return sorted(set(out), key=out.index)


def oxigraph_language(tag):
    """The form in which Oxigraph reads and reads back a language tag, or None if it refuses it."""
    import pyoxigraph as ox
    try:
        read_back = ox.Literal("v", language=tag).language
    except ValueError:
        return None
    loaded = oxigraph(f'"v"@{tag}')
    assert loaded == f'"v"@{read_back.lower()}', (tag, loaded, read_back)
    return loaded


def test_every_language_tag_is_read_as_oxigraph_reads_it(greycat):
    tags = language_tags()
    assert len(tags) > 800
    theirs = greycat_forms(greycat, [f'"v"@{tag}' for tag in tags])
    accepted = sum(1 for form, _ in theirs if form is not None)
    differ = [(tag, oxigraph_language(tag), form) for tag, (form, _) in zip(tags, theirs) if oxigraph_language(tag) != form]
    print(f"{len(tags)} language tags, {accepted} accepted by GreyCat")
    # enough on each side for the comparison to mean something
    assert 200 < accepted < len(tags) - 200
    assert differ == [], f"{len(differ)} tags read differently: {differ[:10]}"


# Unicode whitespace (White_Space property), where `Term::from_str` cuts a label
RUST_WHITESPACE = {*range(0x9, 0xE), 0x20, 0x85, 0xA0, 0x1680, *range(0x2000, 0x200B), 0x2028, 0x2029, 0x202F, 0x205F, 0x3000}
# the bounds of the PN_CHARS_BASE and PN_CHARS ranges
PN_BOUNDS = [0xB7, 0xC0, 0xD6, 0xD7, 0xD8, 0xF6, 0xF7, 0xF8, 0x2FF, 0x300, 0x36F, 0x370, 0x37D, 0x37E, 0x37F, 0x1FFF, 0x2000, 0x200B,
             0x200C, 0x200D, 0x200E, 0x203E, 0x203F, 0x2040, 0x2041, 0x206F, 0x2070, 0x218F, 0x2190, 0x2BFF, 0x2C00, 0x2FEF, 0x2FF0, 0x3000,
             0x3001, 0xD7FF, 0xE000, 0xF8FF, 0xF900, 0xFDCF, 0xFDD0, 0xFDEF, 0xFDF0, 0xFFFD, 0xFFFE, 0xFFFF, 0x10000, 0xEFFFF, 0xF0000,
             0x10FFFF, 0x1680, 0xA0, 0x2028, 0x85]


def blank_labels():
    rng = random.Random(1703)
    ascii_chars = [chr(c) for c in range(0x21, 0x7F) if chr(c) not in '<>"{}|^`\\#@\'()[];,']
    pool = ascii_chars + [chr(c) for c in PN_BOUNDS]
    out = ["a×", "a÷b", "a b", "a b", "é", "-a", "a..b", "a.b", "a.", ".a", "1a", "_a", "a b", "a·",
           "·a", "à", "̀a", "\U0001f600", "a:b"]
    for code in PN_BOUNDS:
        out += [f"a{chr(code)}", f"{chr(code)}a", f"a{chr(code)}b"]
    for _ in range(1500):
        out.append("".join(rng.choice(pool) for _ in range(rng.randint(1, 5))))
    # no line feed, no ASCII whitespace: the line would no longer be a single term for either side
    return [label for label in sorted(set(out), key=out.index) if not any(c in label for c in " \t\n\r")]


def oxigraph_label(label):
    """The form in which Oxigraph reads and reads back a label, or None if it refuses it: the N-Triples reader, then
    the cuts of `Term::from_str` (two consecutive dots, whitespace)."""
    import pyoxigraph as ox
    try:
        (t,) = list(ox.parse(input=f"_:{label} <e:p> <e:o> .\n".encode(), format=ox.RdfFormat.N_TRIPLES))
    except (SyntaxError, ValueError):
        return None
    if t.subject.value != label or ".." in label or any(ord(c) in RUST_WHITESPACE for c in label):
        return None
    return f"_:{label}"


def test_every_blank_node_label_is_read_as_oxigraph_reads_it(greycat):
    labels = blank_labels()
    assert len(labels) > 1000
    theirs = greycat_forms(greycat, [f"_:{label}" for label in labels])
    accepted = sum(1 for form, _ in theirs if form is not None)
    differ = [(label.encode("unicode_escape"), oxigraph_label(label), form) for label, (form, _) in zip(labels, theirs) if oxigraph_label(label) != form]
    print(f"{len(labels)} blank node labels, {accepted} accepted by GreyCat")
    assert 200 < accepted < len(labels) - 200
    assert differ == [], f"{len(differ)} labels read differently: {differ[:10]}"


# --- bulk input reads every term back ----------------------------------------------------------------------------------
#
# The bulk load does not store as is what pyoxigraph (RDF 1.2) lets through. This test draws random N-Triples lines
# (triple terms, language directions, IRIs, labels and language tags at the bounds), sorts them line by line, loads
# them with the bulk loader, and compares with the line loader (`load_api::ingest`), which reads with the strict
# functions: a line is stored by one exactly when it is stored by the other, in the same form. No RDF 1.2 line passes
# the bulk sort.

def rdf12_and_edge_lines():
    rng = random.Random(1803)
    # most often a term pyoxigraph reads, sometimes an edge case: a line it cannot read tells nothing
    good_iris = ["<http://example.org/a>", "<http://example.org/é#f>", "<urn:x:%3C>", "<e:s>", "<http://example.org/ü?q=>", "<x:a:b>", "<http://example.org:99/x>"]
    edge_iris = ["<http://example.org/\U0010FFFD>", "<http://example.org/%zz>", "<http://[zz/x>", "<http://example.org/\\u0061>", "<http://example.org/a#b#c>", "<http://example.org/a\\u0020b>"]
    good_labels = ["_:a", "_:a.b", "_:é", "_:1a", "_:a·b"]
    edge_labels = ["_:a..b", "_:a×", "_:a b", "_:a b", "_:a\U000E0001"]
    good_tags = ["en", "EN-us", "en--ltr", "ar-EG--rtl", "fr-BE--rtl", "i-klingon", "x-a", "zh-Hant-TW", "sgn-BE-FR", "en-a-bb"]
    edge_tags = ["fr--LTR", "en-x", "abcdefghij", "en--", "en--up", "en-us-us"]
    good_types = ["<http://www.w3.org/2001/XMLSchema#integer>", "<http://www.w3.org/2001/XMLSchema#string>", "<http://example.org/t>"]
    edge_types = ["<http://example.org/%zz>", "<http://www.w3.org/1999/02/22-rdf-syntax-ns#dirLangString>"]
    texts = ['"v"', '"a\\u0001b"', '"\\uFFFE"', '"é😀"', '"t\\tn\\n"', '"x\\"y"']

    def pick(good, edge):
        return rng.choice(edge if rng.random() < 0.12 else good)

    def iri():
        return pick(good_iris, edge_iris)

    def node():
        return iri() if rng.random() < 0.6 else pick(good_labels, edge_labels)

    def literal():
        text = rng.choice(texts)
        kind = rng.random()
        if kind < 0.45:
            return f"{text}@{pick(good_tags, edge_tags)}"
        if kind < 0.6:
            return f"{text}^^{pick(good_types, edge_types)}"
        return text

    def obj(depth=0):
        kind = rng.random()
        if kind < 0.15 and depth < 2:
            return f"<<( {node()} {iri()} {obj(depth + 1)} )>>"
        if kind < 0.6:
            return literal()
        return node()

    out = set()
    while len(out) < 400:
        out.add(f"{node()} {iri()} {obj()} .")
    return sorted(out)


# 400 random lines, each loaded twice into GreyCat (bulk, then line by line): about 130 s on GreyCat 8.4.666 and a
# 16-core Linux x86_64 runner
@pytest.mark.timeout(300)
def test_the_bulk_load_stores_exactly_what_the_line_loader_stores(greycat, tmp_path):
    from test_integration_loading import fresh, load
    import pyoxigraph as ox
    counts = {"rdf12": 0, "unreadable": 0, "stored": 0, "refused by GreyCat": 0}
    differ = []
    for number, line in enumerate(rdf12_and_edge_lines()):
        rejected = bulk_sort.Rejected()
        try:
            kept = list(bulk_sort.triples(io.BytesIO((line + "\n").encode()), rejected=rejected))
        except bulk_sort.SortError:
            counts["unreadable"] += 1
            continue
        try:
            (parsed,) = list(ox.parse(input=(line + "\n").encode(), format=ox.RdfFormat.N_TRIPLES))
            is_rdf12 = bulk_sort.rdf12_kind(parsed) is not None
        except (SyntaxError, ValueError):
            is_rdf12 = False
        if len(rejected):
            assert is_rdf12 and kept == [], line
            counts["rdf12"] += 1
            continue
        assert not is_rdf12, line
        out, work = tmp_path / f"t{number}", tmp_path / f"w{number}"
        out.mkdir()
        work.mkdir()
        manifest = bulk_sort.sort_all(iter(kept), out, work, log=lambda _: None)
        sorted_graph, line_graph = f"frm_bulk_{number}", f"frm_line_{number}"
        fresh(greycat, sorted_graph)
        fresh(greycat, line_graph)
        try:
            load(greycat, sorted_graph, (out, manifest), tmp_path)
            by_sort = greycat.call("sparql_api::match", [sorted_graph, None, None, None, 0, 10])["rows"]
        except Exception as e:  # noqa: BLE001: the reason is kept for the message
            assert "strict reading" in str(e) or "canonical form" in str(e), (line, str(e)[:300])
            by_sort = None
        added = greycat.call("load_api::ingest", [line_graph, [line]])["added"]
        by_line = greycat.call("sparql_api::match", [line_graph, None, None, None, 0, 10])["rows"] if added else None

        # blank nodes carry the file's mark through the bulk sort, not through the line loader
        def shape(rows):
            return None if rows is None else [tuple("_" if t.startswith("_:") else t for t in (r["s"], r["p"], r["o"])) for r in rows]
        if shape(by_sort) != shape(by_line):
            differ.append((line, by_sort, by_line))
        counts["stored" if by_sort else "refused by GreyCat"] += 1
        fresh(greycat, sorted_graph)
        fresh(greycat, line_graph)
    print(f"random lines: {counts}")
    assert differ == [], f"{len(differ)} lines stored differently: {differ[:5]}"
    # enough of each kind for the comparison to mean something
    assert counts["rdf12"] > 30 and counts["stored"] > 100 and counts["refused by GreyCat"] >= 3, counts
