"""Builds and checks word_table.tsv: how GreyCat splits text into words, character by character.

The bulk sort (bulk_sort.py) must split a text into words exactly as GreyCat does (Words::fold, words.gcl), otherwise
a bulk-loaded value is not found by its own words. It therefore does not redo the computation with the Unicode
tables of its Python, which change from one version to the next (3.13 and 3.15 do not give the same words) and are
not GreyCat's. It reads from word_table.tsv what GreyCat returns for each character.

The file is made by this script, never by hand: every Unicode character is sent to GreyCat (bulk_api::bulk_fold),
and its answer is recorded when it is not the character itself.
- `X<TAB>form`: the character X becomes `form`. In `form`, `_` stands for a word separator.
  An empty form: the character is removed (an accent, an invisible sign).
- `XY<TAB>form`: every character from X to Y becomes `form`.
- ASCII characters are not in the file: letters and digits are lowercased, everything else separates.
- A line that starts with `#` is a comment.

Run it again after a change of GreyCat version, against a GreyCat of that version (TARGET_URL):
`uv run python word_table.py`. The integration test test_integration_words.py redoes the comparison over the whole of
Unicode, and a GreyCat test (server/src/model/words_test.gcl) reads the file again.
Changing this file changes the words: word indexes already loaded must be sorted and loaded again.
"""

import sys
import uuid
from pathlib import Path

import common

TABLE = Path(__file__).with_name("word_table.tsv")
HEADER = ("# How GreyCat splits text into words (Words::fold), character by character. Made by word_table.py,\n"
          "# never by hand. X<TAB>form, or XY<TAB>form for every character from X to Y; _ separates two words.\n")


def codepoints():
    """Every non-ASCII Unicode character, assigned or not, without the surrogates (which cannot be written)."""
    return [c for c in range(128, 0x110000) if not 0xD800 <= c <= 0xDFFF]


def fold_lines(gc, lines):
    """What GreyCat returns for each line (Words::fold). A line contains neither a line feed nor a carriage return."""
    name = f"import/words_{uuid.uuid4().hex[:8]}"
    data = "".join(line + "\n" for line in lines).encode()
    path = gc.put_file(name, data)
    try:
        out = gc.call("bulk_api::bulk_fold", [path], 600)
        folded = gc.get_file(out).decode().split("\n")
    finally:
        # bulk_fold writes its answer next to the upload, under the `.folded` suffix that GreyCat chooses
        for remote in (name, name + ".folded"):
            common.forget_file(gc, remote)
    if folded and folded[-1] == "":
        folded.pop()
    if len(folded) != len(lines):
        raise ValueError(f"{len(lines)} lines sent, {len(folded)} returned")
    return folded


def table_text(forms):
    """The text of word_table.tsv. `forms`: for each character of `codepoints()`, what GreyCat returns."""
    out, run = [HEADER], None

    def flush():
        if run is not None:
            first, last, form = run
            key = chr(first) if first == last else chr(first) + chr(last)
            out.append(f"{key}\t{form}\n")

    for c, form in zip(codepoints(), forms):
        if "_" in form or "\t" in form:
            raise ValueError(f"U+{c:04X}: unexpected form {form!r}")
        if form == chr(c):
            flush()
            run = None
            continue
        form = form.replace(" ", "_")
        if run is not None and run[2] == form and run[1] == c - 1 and form in ("", "_"):
            run = (run[0], c, form)
        else:
            flush()
            run = (c, c, form)
    flush()
    return "".join(out)


def main():
    gc = common.target()
    text = table_text(fold_lines(gc, [chr(c) for c in codepoints()]))
    changed = not TABLE.exists() or TABLE.read_text(encoding="utf-8") != text
    TABLE.write_bytes(text.encode())
    print(f"{TABLE.name}: {text.count(chr(10)) - 2} lines, " + ("changed: sort and reload the word indexes" if changed else "unchanged"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
