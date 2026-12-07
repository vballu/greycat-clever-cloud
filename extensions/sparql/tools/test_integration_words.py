"""The bulk sort splits words exactly as GreyCat does, over the whole of Unicode.

The bulk sort reads from word_table.tsv what GreyCat does with each character. These tests compare it with a real
GreyCat started locally, for every Unicode character, assigned or not, on its own and then in the middle of a word,
and for random sequences of characters (a character-by-character table only holds if GreyCat ignores the neighbours).
Same conditions as test_integration_loading.py: GreyCat in ../server/bin, port 8080 free.
"""
import json
import random
from pathlib import Path

import pytest

import word_table
import bulk_sort
from test_integration_loading import greycat  # noqa: F401

# a line feed or a carriage return would end the line of the uploaded file: ASCII, handled by the rule written on both
# sides (Words::in_word, bulk_sort.read_words_table), and checked separately below
EVERY = [c for c in range(1, 0x110000) if not 0xD800 <= c <= 0xDFFF and c not in (10, 13)]
# The two tests over the whole of Unicode have their own timeout, beyond the suite's 30 s per test: the first one also
# counts the start of the module's GreyCat, and on a loaded machine the start, the table and the comparison of every
# character can each take tens of seconds.
WHOLE_UNICODE_TIMEOUT_SECONDS = 120


def differences(greycat, texts):
    folded = word_table.fold_lines(greycat, texts)
    return [(text.encode("unicode_escape").decode(), mine, theirs)
            for text, mine, theirs in zip(texts, map(bulk_sort.fold, texts), folded) if mine != theirs]


@pytest.mark.timeout(WHOLE_UNICODE_TIMEOUT_SECONDS)  # every character, and the start of the module's GreyCat
def test_the_table_is_what_greycat_gives_for_every_character(greycat):
    """The file is exactly the one word_table.py would write from this GreyCat: nothing added by hand, nothing left
    out. If it fails after a change of GreyCat version: run word_table.py again."""
    forms = word_table.fold_lines(greycat, [chr(c) for c in word_table.codepoints()])
    assert word_table.table_text(forms).encode() == word_table.TABLE.read_bytes()


@pytest.mark.timeout(WHOLE_UNICODE_TIMEOUT_SECONDS)  # every character, alone and inside a word
def test_every_unicode_character_is_split_as_greycat_splits_it(greycat):
    alone = differences(greycat, [chr(c) for c in EVERY])
    assert alone == [], f"{len(alone)} characters split differently: {alone[:10]}"
    inside = differences(greycat, ["a" + chr(c) + "b" for c in EVERY])
    assert inside == [], f"{len(inside)} characters split differently inside a word: {inside[:10]}"
    assert len(EVERY) == 1_112_061


def test_line_breaks_separate_words_on_both_sides(greycat):
    """The two characters that the file cannot carry, checked through the query itself."""
    answer = greycat.call("sparql_api::words_hold", ['"one\\ntwo\\rthree"', '"two"'], 60)
    assert answer is True
    assert bulk_sort.split_words("one\ntwo\rthree") == ["one", "two", "three"]
    assert greycat.call("sparql_api::words_hold", ['"one\\ntwo\\rthree"', '"onetwo"'], 60) is False


def test_sequences_of_characters_are_split_as_greycat_splits_them(greycat):
    """GreyCat ignores the neighbours of a character: random sequences mixing characters that the table changes
    (accents, combining marks, Hangul, ligatures), arbitrary characters and ASCII."""
    rng = random.Random(20261115)
    changed = [c for c in word_table.codepoints() if chr(c) != bulk_sort.fold(chr(c))]
    marks = [c for c in changed if bulk_sort.fold(chr(c)) == ""]
    pools = (changed, marks, EVERY, list(range(32, 127)))
    texts = ["".join(chr(rng.choice(rng.choice(pools))) for _ in range(rng.randint(2, 12))) for _ in range(50_000)]
    assert differences(greycat, texts) == []
    reference = json.loads(Path(__file__).with_name("words_reference.json").read_text())
    # "text" is the key of the shared reference file, also read by the bulk sort tests
    assert differences(greycat, [case["text"] for case in reference]) == []
