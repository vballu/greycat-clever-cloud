"""Sorts a set of N-Triples files from the Cellar for the bulk load (the triple store's bulk_api).
Runs in the automation application. The sort happens outside GreyCat, on the automation's disk,
with the system `sort` command: it sorts more than fits in memory, through compressed temporary files.

The sources are the loader's: SOURCE_KEY, or SOURCE_PREFIX and SOURCE_ORDER.
The outputs go to SORTED_SET_PREFIX in the Cellar:
- terms.gz: one address per line, sorted, without duplicates. The number of an address is its rank, from 0.
  An address is a subject, a predicate, or an object that is not a value;
- dictionary.gz: `address hash<TAB>second hash<TAB>number`, in hash order.
  This is the order in which GreyCat stores its address dictionary;
- values.gz: `subject number<TAB>predicate number<TAB>value`, in subject order;
- links.gz: `subject number<TAB>predicate number<TAB>object number`, in subject order;
- incoming.gz: `object number<TAB>predicate number<TAB>subject number`, in object order;
- predicates.gz: `predicate number<TAB>subject number`, one pair per line, in predicate order.
  This is the predicate index: which subjects use which predicate;
- keys.gz: `hash<TAB>subject number`, one pair per line, in hash order.
  This is the value index. The hash is computed over the predicate and the whole value together:
  a given value is carried by far fewer subjects for one predicate;
- objects.gz: `predicate number<TAB>object number`, in predicate then object order: the distinct resource objects
  of each predicate that has OBJECTS_MAX of them at most and no literal object; one line per other predicate, with
  -1 as object beyond OBJECTS_MAX objects, -2 for a predicate with a literal object. GreyCat keeps them apart
  (`Graph.objects`) to answer `SELECT DISTINCT ?o WHERE { ?s <p> ?o }` without reading every triple of the predicate;
- manifest.json: the counts.
Terms are written in Oxigraph's canonical form, the one GreyCat stores.
Duplicate triples are removed by the sort.
An RDF 1.2 triple (triple term `<<( … )>>`, literal with a base direction `"v"@en--ltr`) is set aside: neither GreyCat
nor the embedded Oxigraph architecture reads it. Set-aside triples are counted (`rejects` in the manifest) and reported
at the end of the sort.
A blank node label is only meaningful within its file: each source file adds its own mark to its labels.

With SORT_INDEXES_ONLY=1, only predicates.gz and keys.gz are produced, from terms.gz, values.gz and links.gz already
present in SORTED_SET_PREFIX. When the loader reports "value index key: index built with …", RELOAD_VALUE_KEYS then
loads the value index again from the new keys.gz.
With SORT_DICTIONARY_ONLY=1, only dictionary.gz is produced, from terms.gz.
With SORT_WORDS_ONLY=1, only words.gz is produced, from values.gz: the word index, a separate pass.
With SORT_OBJECTS_ONLY=1, only objects.gz is produced, from values.gz and links.gz: for a set sorted before the object
sets existed. The sort prints how many distinct objects the predicates have, to judge OBJECTS_MAX.
A partial mode reads files of the set back: each one is compared with the manifest's fingerprint before it is used.
Words are split the way GreyCat splits them: the sort reads from word_table.tsv what GreyCat does with each
character (word_table.py), and does not use Python's Unicode tables, which change from one version to the next.
The manifest also says how the indexes were made (`value_key`, `word_split`) and, for a full sort, carries the
hash of each file's content (`hashes`) and the fingerprint of the dataset (`fingerprint`): the loader recomputes the
former before using a file, and binds a graph to its sorted set through the latter.
The manifest is always uploaded last.

The passes:
1. reading the sources: addresses go to one sort, triples to another.
   The sorted addresses are read back to write the dictionary, sorted by hash;
2. the triples sorted by subject are read alongside the sorted addresses: the subject becomes its number.
   Values come out as they are. Links go back to a sort by object;
3. the links sorted by object are read alongside the addresses: the object becomes its number.
   This is the incoming links file. The same lines go back to a sort by subject number;
4. the numbered values and links are read back to derive the two indexes, then the object sets.
"""

import contextlib
import gzip
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import common

SORT_MEMORY = os.environ.get("SORT_MEMORY", "") or "2G"
if not re.fullmatch(r"[1-9][0-9]{0,6}[KMG]", SORT_MEMORY):
    # passed as is to the sort command: a number followed by K, M or G, nothing else
    raise SystemExit(f"SORT_MEMORY must be a whole number followed by K, M or G (2G by default), got {SORT_MEMORY!r}")
INDEX_OUTPUTS = ("predicates.gz", "keys.gz")
OUTPUTS = ("terms.gz", "dictionary.gz", "values.gz", "links.gz", "incoming.gz", *INDEX_OUTPUTS, "objects.gz", "manifest.json")
# The most distinct resource objects GreyCat keeps for one predicate: the same number as `Graph::OBJECTS_MAX`
# (graph.gcl). A predicate with more is written as -1 in objects.gz.
OBJECTS_MAX = 4096
NUMERIC = ("-t", "\t", "-k1,1n", "-k2,2n", "-k3,3n")
NUMERIC_PAIRS = ("-u", "-t", "\t", "-k1,1n", "-k2,2n")


class SortError(Exception):
    """The sort cannot complete: a failed command, or inconsistent files."""


@contextlib.contextmanager
def sorted_gz(path, work, args=("-u",), memory=None):
    """Opens a sort: whatever is written to the returned stream arrives sorted and compressed in `path`.
    The order is byte order (LC_ALL=C). The sort's temporary files go to `work`, compressed."""
    with open(path, "wb") as out:
        gz = subprocess.Popen(["gzip", "-1"], stdin=subprocess.PIPE, stdout=out)
        srt = subprocess.Popen(["sort", "-T", str(work), "-S", memory or SORT_MEMORY, "--compress-program=gzip", *args],
                               stdin=subprocess.PIPE, stdout=gz.stdin, env={**os.environ, "LC_ALL": "C"})
        gz.stdin.close()
        try:
            yield srt.stdin
        finally:
            srt.stdin.close()
            codes = (srt.wait(), gz.wait())
        if codes != (0, 0):
            raise SortError(f"sort into {path} failed: exit codes {codes}")


def read_gz(path):
    """The lines of a compressed file, as bytes, without their line ending."""
    with gzip.open(path, "rb") as f:
        for line in f:
            yield line[:-1]


def canonical(term, scope=""):
    text = str(term)
    if "\t" in text or "\n" in text:
        raise SortError(f"term with a tab or a line break: {text[:80]}")
    if scope and text.startswith("_:"):
        text = f"_:{scope}{text[2:]}"
    return text.encode()


def scope_of(key):
    """The mark of a source file, added to the labels of its blank nodes: the same on every sort."""
    return f"f{hashlib.sha1(key.encode(), usedforsecurity=False).hexdigest()[:8]}x"


class Rejected:
    """The triples the sort set aside because the rest of the service does not read them: counted, reported at the
    end of the sort and written into the manifest (`rejects`), like the rejects of the line-by-line loader."""

    def __init__(self):
        self.triple_terms = 0
        self.directions = 0
        self.samples = []

    def __len__(self):
        return self.triple_terms + self.directions

    def note(self, kind, triple):
        if kind == "triple_term":
            self.triple_terms += 1
        else:
            self.directions += 1
        if len(self.samples) < 5:
            self.samples.append(str(triple)[:200])

    def __str__(self):
        return (f"{len(self)} triple(s) set aside: {self.triple_terms} with a triple term (<<( … )>>), "
                f"{self.directions} with a literal carrying a base direction (\"v\"@en--ltr). RDF 1.2: neither GreyCat "
                f"nor the embedded Oxigraph architecture reads them. Samples: {' | '.join(self.samples)}")


def rdf12_kind(t):
    """What, in a triple read by pyoxigraph (built with RDF 1.2), is not RDF 1.1: "triple_term" for a triple term,
    "direction" for a literal with a base direction, None otherwise.
    These terms are set aside by the sort: stored by GreyCat, they would stop the embedded Oxigraph architecture,
    which only reads RDF 1.1, from reading the union back. A triple term would even become a bogus address
    `<a> <b> <c>`."""
    import pyoxigraph as ox
    for term in (t.subject, t.object):
        if isinstance(term, ox.Triple):
            return "triple_term"
        if isinstance(term, ox.Literal) and term.direction:
            return "direction"
    return None


def triples(stream, scope="", rejected=None):
    """The triples of an N-Triples stream, each term in its canonical form, as bytes.
    A line Oxigraph refuses stops the sort with a SortError carrying what Oxigraph says, not with a traceback.
    An RDF 1.2 triple (triple term, base direction) is set aside and counted in `rejected`: without a counter,
    it stops the sort like an unreadable line."""
    import pyoxigraph as ox
    parsed = ox.parse(input=stream, format=ox.RdfFormat.N_TRIPLES)
    while True:
        try:
            t = next(parsed)
        except StopIteration:
            return
        except (SyntaxError, ValueError, OSError) as e:
            raise SortError(f"source unreadable by Oxigraph: {e}") from e
        kind = rdf12_kind(t)
        if kind is not None:
            if rejected is None:
                raise SortError(f"RDF 1.2 term ({kind}), which the service does not read: {str(t)[:200]}")
            rejected.note(kind, t)
            continue
        yield canonical(t.subject, scope), canonical(t.predicate), canonical(t.object, scope)


def text_hashes(text):
    """The two hashes of a text, as bytes: the same computation as Graph::hash on the GreyCat side.
    Each is a number below 2^60, read from the text's SHA-256: the first 15 hexadecimal digits,
    then the next 15."""
    digest = hashlib.sha256(text).hexdigest()
    return int(digest[:15], 16), int(digest[15:30], 16)


def value_hash(predicate, literal):
    """The hash of a predicate and a value, their key in the value index (Graph::value_hash):
    the predicate and the value written one after the other, separated by a space."""
    return text_hashes(predicate + b" " + literal)[0]


# Stop words by language: the same lists as Words::stop_words on the GreyCat side.
STOP_WORDS = {
    "fr": frozenset("a au aux avec ce ces d dans de des du elle en et eux il ils j je l la le les leur lui m ma mais me meme mes "
                    "moi mon n ne nos notre nous on ou par pas pour qu que qui s sa se ses son sur t ta te tes toi ton tu un une "
                    "vos votre vous y c est sont ete etre".split()),
    "en": frozenset("a an and are as at be but by for if in into is it no not of on or s such t that the their then there these "
                    "they this to was will with".split()),
}
ESCAPE = re.compile(r"\\(u[0-9A-Fa-f]{4}|U[0-9A-Fa-f]{8}|.)")
ESCAPED = {"t": "\t", "b": "\b", "n": "\n", "r": "\r", "f": "\f"}


def literal_text(literal):
    """The text and language of a value written as in N-Triples, as bytes. The text is None when the value is not
    a text (a number, a date). The language is given without its region."""
    text = literal.decode()
    end = text.rfind('"')
    suffix = text[end + 1:]
    if suffix.startswith("^^") and not suffix.endswith("XMLSchema#string>"):
        return None, ""
    lang = suffix[1:].lower().split("-")[0] if suffix.startswith("@") else ""

    def plain(match):
        code = match.group(1)
        return chr(int(code[1:], 16)) if code[0] in "uU" and len(code) > 1 else ESCAPED.get(code, code)
    return ESCAPE.sub(plain, text[1:end]), lang


WORDS_TABLE = Path(__file__).with_name("word_table.tsv")
_fold_table = None


def read_words_table(path=WORDS_TABLE):
    """Reads word_table.tsv: for each character, what GreyCat does with it (Words::fold). Returns a dictionary from
    the character's code point to its form, where a space separates two words. A missing character stays itself.
    The file is written by word_table.py from GreyCat's answers."""
    table = {}
    # ASCII: the rule of Words::in_word, written here as it is there
    for n in range(128):
        c = chr(n)
        table[n] = c.lower() if ("0" <= c <= "9" or "a" <= c <= "z" or "A" <= c <= "Z") else " "
    # the file is split on line feeds only: it contains characters that Python itself treats as line endings
    # (U+0085, U+2028)
    for line in Path(path).read_bytes().decode("utf-8").split("\n"):
        if not line or line.startswith("#"):
            continue
        key, tab, form = line.partition("\t")
        if not tab or not 1 <= len(key) <= 2:
            raise SortError(f"{Path(path).name}: unreadable line {line!r}")
        form = form.replace("_", " ")
        for n in range(ord(key[0]), ord(key[-1]) + 1):
            table[n] = form
    return table


def fold(text):
    """A text as the word index reads it, like Words::fold on the GreyCat side: case and accents removed, a space in
    place of each character that separates two words. Nothing is computed with Python's Unicode tables, which change
    from one version to the next: everything comes from word_table.tsv."""
    global _fold_table
    if _fold_table is None:
        _fold_table = read_words_table()
    return text.translate(_fold_table)


def words_cut(path=WORDS_TABLE):
    """A number that identifies this way of splitting into words: the table and the stop words. Written into the
    manifest next to words.gz, and kept by GreyCat with the index (bulk_api::bulk_expect): the loader thus knows
    whether a graph's index was built with this splitting or with another. Only the lines that read_words_table
    reads count: a comment or a blank line never changes the number."""
    digest = hashlib.sha256()
    for line in Path(path).read_bytes().decode("utf-8").split("\n"):
        if line and not line.startswith("#"):
            digest.update(f"{line}\n".encode())
    for lang in sorted(STOP_WORDS):
        digest.update(f"{lang} {' '.join(sorted(STOP_WORDS[lang]))}\n".encode())
    return int(digest.hexdigest()[:15], 16)


# How the value index key is computed (value_hash). Increase it if this computation changes: the loader then knows
# that the index of an already loaded graph must be rebuilt. 1: the key of a manifest that says nothing.
VALUE_KEY = 1


def split_words(text, lang=""):
    """The words of a text, each once, without the language's stop words: like Words::split on the GreyCat side.
    Case and accents are removed; anything that is neither a letter nor a digit separates two words."""
    stop = STOP_WORDS.get(lang, ())
    words, seen = [], set()
    for w in fold(text).split(" "):
        if w and w not in seen and w not in stop:
            seen.add(w)
            words.append(w)
    return words


def words_of(literal):
    """The words under which a value is filed in the word index (Words::of)."""
    text, lang = literal_text(literal)
    return [] if text is None else split_words(text, lang)


def words_file(values_path, out_path, work, memory=None):
    """The word index: for each word of a text value, the word's hash and the subject number, sorted by hash,
    without duplicates. Returns the number of lines."""
    with sorted_gz(out_path, work, NUMERIC_PAIRS, memory) as pairs:
        for line in read_gz(values_path):
            sid, _, literal = line.split(b"\t", 2)
            for word in words_of(literal):
                pairs.write(b"%d\t%s\n" % (text_hashes(word.encode())[0], sid))
    return sum(1 for _ in read_gz(out_path))


def predicate_terms(terms_path, values_path):
    """The text of each predicate that carries a value, by its number: two reads, keeping nothing else."""
    wanted = {line.split(b"\t", 2)[1] for line in read_gz(values_path)}
    return {b"%d" % number: term for number, term in enumerate(read_gz(terms_path)) if b"%d" % number in wanted}


def dictionary_file(terms_path, out_path, work, memory=None):
    """Writes the dictionary: for each address, its two hashes and its number, sorted by hash."""
    with sorted_gz(out_path, work, NUMERIC, memory) as entries:
        for number, term in enumerate(read_gz(terms_path)):
            entries.write(b"%d\t%d\t%d\n" % (*text_hashes(term), number))


def index_files(terms_path, values_path, links_path, out, work, memory=None):
    """Pass 4. Derives the two indexes from the numbered values and links. Returns (predicate and subject pairs, keys)."""
    out = Path(out)
    predicate_of = predicate_terms(terms_path, values_path)
    with sorted_gz(out / "predicates.gz", work, NUMERIC_PAIRS, memory) as predicates, \
            sorted_gz(out / "keys.gz", work, NUMERIC_PAIRS, memory) as keys:
        last = None
        for line in read_gz(values_path):
            sid, pid, literal = line.split(b"\t", 2)
            if (sid, pid) != last:
                predicates.write(b"%s\t%s\n" % (pid, sid))
                last = (sid, pid)
            keys.write(b"%d\t%s\n" % (value_hash(predicate_of[pid], literal), sid))
        last = None
        for line in read_gz(links_path):
            sid, pid, _ = line.split(b"\t", 2)
            if (sid, pid) != last:
                predicates.write(b"%s\t%s\n" % (pid, sid))
                last = (sid, pid)
    return sum(1 for _ in read_gz(out / "predicates.gz")), sum(1 for _ in read_gz(out / "keys.gz"))


# the files of a sorted set whose fingerprint the manifest carries, and the manifest count that gives their lines
DIGESTED = {"terms.gz": "addresses", "dictionary.gz": "addresses", "values.gz": "values", "links.gz": "links",
            "incoming.gz": "links", "predicates.gz": "predicate_pairs", "keys.gz": "keys", "words.gz": "words",
            "objects.gz": "objects"}
# those that make up the dataset: the indexes are rebuilt from them without changing the dataset
DATA_FILES = ("terms.gz", "values.gz", "links.gz")


def plain_gz(path):
    """Opens for writing a compressed file whose header carries neither name nor date: the same lines give the same
    bytes. (gzip.open dates its header.)"""
    return gzip.GzipFile(filename="", fileobj=open(path, "wb"), mode="wb", compresslevel=1, mtime=0)


def gz_digest(path):
    """(number of lines, fingerprint) of a compressed file's content. The fingerprint is that of the decompressed
    lines: it depends neither on the date nor on the compression setting."""
    digest, lines = hashlib.sha256(), 0
    with gzip.open(path, "rb") as f:
        while True:
            block = f.read(1 << 20)
            if not block:
                break
            digest.update(block)
            lines += block.count(b"\n")
    return lines, digest.hexdigest()[:32]


def data_of(digests):
    """The fingerprint of a dataset, from those of its addresses, values and links.
    Two sorts of the same data give the same one; two sets with the same counts and different contents do not.
    The indexes and the object sets are not part of it: rebuilt (SORT_INDEXES_ONLY, SORT_WORDS_ONLY, SORT_OBJECTS_ONLY),
    they leave the dataset as it is."""
    return hashlib.sha256(" ".join(digests[name] for name in DATA_FILES).encode()).hexdigest()[:32]


def data_digest(out):
    """The dataset fingerprint of a folder of sorted files, recomputed from the files themselves."""
    return data_of({name: gz_digest(Path(out) / name)[1] for name in DATA_FILES})


def note_digest(manifest, name, path):
    """Writes into the manifest the fingerprint of the file `name`, read from `path`. Refuses a file that does not
    have the number of lines the manifest announces for it. Returns the number of lines."""
    lines, digest = gz_digest(path)
    wanted = manifest.get(DIGESTED[name])
    if wanted is not None and wanted != lines:
        raise SortError(f"{name}: {lines} lines, the manifest announces {wanted} ({DIGESTED[name]})")
    manifest.setdefault("hashes", {})[name] = digest
    return lines


def words_into(manifest, values_path, out_path, work, memory=None):
    """Builds words.gz and describes it in the manifest: its count, its fingerprint, and the splitting that built it."""
    manifest["words"] = words_file(values_path, out_path, work, memory)
    manifest["word_split"] = words_cut()
    note_digest(manifest, "words.gz", out_path)
    return manifest


def objects_file(values_path, links_path, out_path):
    """The object sets, objects.gz: for each predicate, its distinct resource objects when it has OBJECTS_MAX of them at
    most and no literal object; otherwise one line, `predicate<TAB>-1` beyond OBJECTS_MAX objects, `predicate<TAB>-2`
    for a predicate with a literal object. In predicate then object order, as numbers. One reading of each file.
    Memory: OBJECTS_MAX + 1 objects held per predicate at most, so predicates x 4,097 entries in the worst case: several
    GB for tens of thousands of predicates with resource objects only. Time: one more Python reading of the links and
    the values, about 15 to 20 minutes on French DBpedia (266 million links) [estimate]. Returns (lines, sizes): for
    each predicate, its number of objects, or -1, or -2."""
    mixed = {line.split(b"\t", 2)[1] for line in read_gz(values_path)}
    kept, over = {}, set()
    for line in read_gz(links_path):
        _, pid, oid = line.split(b"\t", 2)
        if pid in mixed or pid in over:
            continue
        objects = kept.setdefault(pid, set())
        objects.add(oid)
        if len(objects) > OBJECTS_MAX:
            del kept[pid]
            over.add(pid)
    sizes = {**{int(p): -2 for p in mixed}, **{int(p): -1 for p in over}, **{int(p): len(o) for p, o in kept.items()}}
    lines = 0
    with plain_gz(out_path) as out:
        for p in sorted(sizes):
            if sizes[p] < 0:
                out.write(b"%d\t%d\n" % (p, sizes[p]))
                lines += 1
                continue
            for o in sorted(int(o) for o in kept[b"%d" % p]):
                out.write(b"%d\t%d\n" % (p, o))
            lines += sizes[p]
    return lines, sizes


def objects_summary(sizes):
    """What the object sets keep, in one line: how many predicates by number of distinct objects, how many beyond
    OBJECTS_MAX or with a literal object, and the largest sets kept. To judge OBJECTS_MAX on a dataset."""
    kept = sorted((n, p) for p, n in sizes.items() if n >= 0)
    bounds = [16, 256, 1024, OBJECTS_MAX]
    spread = ", ".join(f"up to {b}: {sum(1 for n, _ in kept if (bounds[i - 1] if i else 0) < n <= b)}" for i, b in enumerate(bounds))
    largest = ", ".join(f"predicate {p}: {n}" for n, p in reversed(kept[-5:]))
    over = sum(1 for n in sizes.values() if n == -1)
    mixed = sum(1 for n in sizes.values() if n == -2)
    return (f"object sets: {len(kept)} predicates kept ({spread}), {over} beyond {OBJECTS_MAX} objects, {mixed} with a literal "
            f"object; largest kept: {largest or 'none'}")


def objects_into(manifest, values_path, links_path, out_path, log=print):
    """Builds objects.gz and describes it in the manifest: its count, its fingerprint, and the ceiling that built it."""
    manifest["objects"], sizes = objects_file(values_path, links_path, out_path)
    manifest["objects_max"] = OBJECTS_MAX
    note_digest(manifest, "objects.gz", out_path)
    log(objects_summary(sizes))
    return manifest


def collect(items, terms, spo):
    """Pass 1. Writes the addresses to `terms` and the triples to `spo`. Returns (triples read, predicates).
    An address written just before is not written again: subjects arrive grouped, so the sort has less to do."""
    read, predicates, last = 0, set(), None
    for s, p, o in items:
        read += 1
        if s != last:
            terms.write(s + b"\n")
            last = s
        if p not in predicates:
            predicates.add(p)
            terms.write(p + b"\n")
        if not o.startswith(b'"'):
            terms.write(o + b"\n")
        spo.write(b"%s\t%s\t%s\n" % (s, p, o))
    return read, predicates


def predicate_numbers(terms_path, predicates):
    """The number of each predicate, and the total number of addresses, from one read of the address file."""
    numbers, count = {}, 0
    for count, term in enumerate(read_gz(terms_path), 1):
        if term in predicates:
            numbers[term] = b"%d" % (count - 1)
    if len(numbers) != len(predicates):
        raise SortError("some predicates are missing from the address file")
    return numbers, count


def numbered(lines, terms_path):
    """Replaces the first field of sorted lines with the address number: yields (number, rest).
    Both files are in the same order: they are read side by side, once."""
    terms = enumerate(read_gz(terms_path))
    number, term = -1, None
    for line in lines:
        key, _, rest = line.partition(b"\t")
        while term != key:
            number, term = next(terms, (None, None))
            if number is None:
                raise SortError(f"address missing from the address file: {key[:80]!r}")
        yield b"%d" % number, rest


def number_subjects(spo_path, terms_path, numbers, values, by_object):
    """Pass 2. Returns (values, links)."""
    n_values = n_links = 0
    for sid, rest in numbered(read_gz(spo_path), terms_path):
        p, _, o = rest.partition(b"\t")
        if o.startswith(b'"'):
            values.write(b"%s\t%s\t%s\n" % (sid, numbers[p], o))
            n_values += 1
        else:
            by_object.write(b"%s\t%s\t%s\n" % (o, numbers[p], sid))
            n_links += 1
    return n_values, n_links


def number_objects(by_object_path, terms_path, incoming, links):
    """Pass 3. Writes the incoming links in object order, and sends the links back to the sort by subject."""
    for oid, rest in numbered(read_gz(by_object_path), terms_path):
        pid, _, sid = rest.partition(b"\t")
        incoming.write(b"%s\t%s\t%s\n" % (oid, pid, sid))
        links.write(b"%s\t%s\t%s\n" % (sid, pid, oid))


def sort_all(items, out, work, log=print, rejected=None):
    """All the passes. `items` yields the triples; the outputs go to the folder `out`. Returns the manifest.
    `rejected`: the triples that reading the sources set aside (`Rejected`), counted in the manifest and reported
    at the end."""
    out, work = Path(out), Path(work)
    t0 = time.time()
    spo, by_object = work / "spo.gz", work / "by_object.gz"
    with sorted_gz(out / "terms.gz", work) as terms, sorted_gz(spo, work) as triples_out:
        read, predicates = collect(items, terms, triples_out)
    numbers, n_terms = predicate_numbers(out / "terms.gz", predicates)
    dictionary_file(out / "terms.gz", out / "dictionary.gz", work)
    log(f"pass 1: {read} triples read, {n_terms} addresses, {len(predicates)} predicates, {time.time() - t0:.0f} s")
    with plain_gz(out / "values.gz") as values, sorted_gz(by_object, work, ()) as objects:
        n_values, n_links = number_subjects(spo, out / "terms.gz", numbers, values, objects)
    spo.unlink()
    log(f"pass 2: {n_values} values, {n_links} links, {time.time() - t0:.0f} s")
    with plain_gz(out / "incoming.gz") as incoming, \
            sorted_gz(out / "links.gz", work, NUMERIC) as links:
        number_objects(by_object, out / "terms.gz", incoming, links)
    by_object.unlink()
    log(f"pass 3: links sorted, {time.time() - t0:.0f} s")
    n_pairs, n_keys = index_files(out / "terms.gz", out / "values.gz", out / "links.gz", out, work)
    n_objects, sizes = objects_file(out / "values.gz", out / "links.gz", out / "objects.gz")
    manifest = {"read": read, "triples": n_values + n_links, "duplicates": read - n_values - n_links,
                "addresses": n_terms, "predicates": len(predicates), "values": n_values, "links": n_links,
                "predicate_pairs": n_pairs, "keys": n_keys, "value_key": VALUE_KEY, "objects": n_objects,
                "objects_max": OBJECTS_MAX}
    if rejected is not None:
        manifest["rejects"] = len(rejected)
    # the content fingerprint of each file, which the loader recomputes before using it, and that of the dataset
    for name in OUTPUTS[:-1]:
        note_digest(manifest, name, out / name)
    manifest["fingerprint"] = data_of(manifest["hashes"])
    manifest["seconds"] = round(time.time() - t0)
    (out / "manifest.json").write_text(json.dumps(manifest, indent=1))
    log(f"pass 4: {n_pairs} predicate and subject pairs, {n_keys} value hashes, {n_objects} lines of object sets; sort "
        f"finished in {manifest['seconds']} s")
    log(objects_summary(sizes))
    if rejected:
        log(f"SET ASIDE: {rejected}")
    return manifest


def incoming_file(links_path, out_path, work, memory=None):
    """incoming.gz rebuilt from links.gz: the same links, ordered by object. The order is that of the full sort:
    the object number, then the predicate and the subject compared as text."""
    with sorted_gz(out_path, work, ("-t", "\t", "-k1,1n", "-k2,2", "-k3,3"), memory) as incoming:
        for line in read_gz(links_path):
            sid, pid, oid = line.split(b"\t", 2)
            incoming.write(b"%s\t%s\t%s\n" % (oid, pid, sid))


def checked_input(path, name, manifest):
    """A file the sort will READ to rebuild another one: its content must be the one the manifest describes.
    Otherwise an index rebuilt from a values.gz that is no longer the manifest's would receive its fingerprint, and
    the loader, which only checks the file it loads, would accept it."""
    held = (manifest.get("hashes") or {}).get(name)
    lines, digest = gz_digest(path)
    if digest != held:
        raise SortError(f"{name} is not the file the manifest describes ({lines} lines, fingerprint {digest}, the "
                        f"manifest carries {held}): nothing is rebuilt from it")
    return path


def source_triples(s3, keys, log=print, rejected=None):
    for key in keys:
        log(f"reading {key}")
        with common.local_copy(s3, key) as path, common.open_local(path, key) as stream:
            yield from triples(stream, scope_of(key), rejected)


def main():
    import load_triples
    prefix = os.environ["SORTED_SET_PREFIX"].rstrip("/")
    work = common.work_dir() / "sort"
    out = work / "outputs"
    out.mkdir(parents=True, exist_ok=True)
    s3 = common.s3_client()

    def log(text):
        print(text, flush=True)

    names = OUTPUTS
    # Each mode is read before it is counted: a mode set to 0 or left empty is not requested.
    modes = []
    for mode in ("SORT_DICTIONARY_ONLY", "SORT_WORDS_ONLY", "SORT_INDEXES_ONLY", "SORT_OBJECTS_ONLY"):
        try:
            if common.switch(os.environ, mode):
                modes.append(mode)
        except SystemExit as e:
            raise SortError(f"{mode}={os.environ[mode]}: unknown value (1 to request this mode). {e}") from e
    if len(modes) > 1:
        raise SortError(f"one partial mode at a time: {', '.join(modes)}")

    def stored_manifest():
        return json.loads(s3.get_object(Bucket=common.BUCKET, Key=f"{prefix}/manifest.json")["Body"].read())

    @contextlib.contextmanager
    def read(name, manifest):
        """A file of the sorted set that this mode reads back: downloaded, then compared with the manifest's fingerprint."""
        with common.local_copy(s3, f"{prefix}/{name}") as path:
            yield checked_input(path, name, manifest)

    if "SORT_DICTIONARY_ONLY" in modes:
        manifest = stored_manifest()
        with read("terms.gz", manifest) as terms:
            dictionary_file(terms, out / "dictionary.gz", work)
        note_digest(manifest, "dictionary.gz", out / "dictionary.gz")
        (out / "manifest.json").write_text(json.dumps(manifest, indent=1))
        names = ("dictionary.gz", "manifest.json")
    elif "SORT_WORDS_ONLY" in modes:
        t0 = time.time()
        manifest = stored_manifest()
        with read("values.gz", manifest) as values:
            words_into(manifest, values, out / "words.gz", work)
        manifest["words_seconds"] = round(time.time() - t0)
        (out / "manifest.json").write_text(json.dumps(manifest, indent=1))
        log(f"words: {manifest['words']} word and subject pairs, {manifest['words_seconds']} s")
        names = ("words.gz", "manifest.json")
    elif "SORT_OBJECTS_ONLY" in modes:
        t0 = time.time()
        manifest = stored_manifest()
        with read("values.gz", manifest) as values, read("links.gz", manifest) as links:
            objects_into(manifest, values, links, out / "objects.gz", log)
        manifest["objects_seconds"] = round(time.time() - t0)
        (out / "manifest.json").write_text(json.dumps(manifest, indent=1))
        log(f"object sets: {manifest['objects']} lines, {manifest['objects_seconds']} s")
        names = ("objects.gz", "manifest.json")
    elif "SORT_INDEXES_ONLY" in modes:
        t0 = time.time()
        manifest = stored_manifest()
        with read("terms.gz", manifest) as terms, read("values.gz", manifest) as values, read("links.gz", manifest) as links:
            manifest["predicate_pairs"], manifest["keys"] = index_files(terms, values, links, out, work)
        manifest["value_key"] = VALUE_KEY
        for name in INDEX_OUTPUTS:
            note_digest(manifest, name, out / name)
        manifest["index_seconds"] = round(time.time() - t0)
        (out / "manifest.json").write_text(json.dumps(manifest, indent=1))
        log(f"indexes: {manifest['predicate_pairs']} predicate and subject pairs, {manifest['keys']} value hashes, "
            f"{manifest['index_seconds']} s")
        names = (*INDEX_OUTPUTS, "manifest.json")
    else:
        rejected = Rejected()
        manifest = sort_all(source_triples(s3, load_triples.sources(s3), log, rejected), out, work, log, rejected)
    # the manifest goes last: it describes files that are all already uploaded. If the upload is cut before it, the
    # old manifest stays, and its fingerprints no longer match the files: the loader refuses.
    if "manifest.json" in names and names[-1] != "manifest.json":
        raise SortError("the manifest must be uploaded last")
    for name in names:
        s3.upload_file(str(out / name), common.BUCKET, f"{prefix}/{name}")
        log(f"uploaded: {prefix}/{name}, {(out / name).stat().st_size} bytes")
        (out / name).unlink()
    log(f"sort finished: {json.dumps(manifest, ensure_ascii=False)}")


if __name__ == "__main__":
    try:
        main()
    except SortError as e:
        print(f"STOPPED: {e}", flush=True)
        sys.exit(1)
