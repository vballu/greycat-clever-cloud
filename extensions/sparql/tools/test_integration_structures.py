"""Every structure GreyCat stores for the triple store, filled as badly as its limits allow: the live bytes follow
the bytes written, and the compacted storage stays close to the live data.

GreyCat 8.4.666 rewrites a whole block of 128 nodes, or a leaf of a `nodeIndex`, a `nodeList` or a `nodeTime` (about
a thousand entries), as soon as one of its elements changes. Beyond about 4.7 MB, the copy left behind is never given
back: neither at rest nor after a restart. Any structure whose entries have a size chosen by the client leaks this
way: literal nodes, graph names in their node, a graph table keyed by text (987 graphs with 4,096-byte names, then
10 `CLEAR GRAPH` from another account: from 75 to 110 MB kept). The rule: a persistent table has a numeric key, and
every entry has a bounded size.

Two parts:
- the guard (without GreyCat) finds every persistent structure in the GCL code (a field or module variable of type
  `node<…>`, `nodeIndex<…>`, `nodeList<…>`, `nodeTime<…>`, `nodeGeo<…>`, and every type stored in a `node<…>`), and
  fails when one is missing from `STRUCTURES` or no longer exists; it refuses a text-keyed table outside `TEXT_KEYS`;
- the test (a real GreyCat, restarted on its storage) runs each scenario of `SCENARIOS`, which fills its structures
  through separate writes, each in its own transaction, at the worst of the limits; then it compares the live bytes
  GreyCat counts (`runtime::Runtime::store_stats`) with the bytes written, its largest block with the leak
  threshold, and the size of the zone files after a restart with compaction with the live bytes (`compacted_footprint`).

The readings count bytes, never a duration. The only pause: the bounded wait for the word index queue.
Requirements: GreyCat in ../server/bin (see test_integration_storage_footprint.py).
"""
import gzip
import hashlib
import io
import re
import secrets
import time
from pathlib import Path

import pytest

import bulk_load
import common
import test_integration_loading as loading
import test_integration_storage_footprint as footprint
import bulk_sort

SOURCES = Path(__file__).resolve().parent.parent / "server"

# Every persistent structure, as "Type.field", "var name", or "node<Type>" for a type stored in a node: the
# scenario that fills it at its worst, or None with the reason no client can make it grow.
STRUCTURES = {
    # the graphs
    "var graph_keys": ("graphs", "one graph per name, as many as the writes create"),
    "var graph_twins": ("twins", "a name whose 60-bit hash collides with another's, resolved by its second "
                                 "hash: pairs can be found offline"),
    "var settle_work": ("graphs", "one fixed-size entry per graph that has pending terms"),
    "var file_work": ("graphs", "one fixed-size entry per graph that has queued links"),
    "var words_work": ("resources", "one fixed-size entry per graph that has texts to index"),
    "var loose_keys": (None, "a graph with a non-exact key, created under the `load` permission only"),
    "var work_swept": (None, "a number: the resume key of the slow sweep over the graphs"),
    "node<int?>": (None, "a number"),
    "var creation_budget": (None, "two numbers: what is left of the graph creation rate, and the time of the count"),
    "node<CreationBudget?>": (None, "two numbers"),
    "node<Graph>": ("graphs", "a name at the IRI length limit, 128 nodes per block"),
    "var tidy_settled": ("graphs", "the name of the last graph served, at the IRI length limit"),
    "var tidy_filed": ("graphs", "the name of the last graph served, at the IRI length limit"),
    "var words_indexed_last": ("graphs", "the name of the last graph served, at the IRI length limit"),
    "node<String?>": ("graphs", "the three names above"),
    # the dictionary, the resources, the indexes
    "Graph.terms": ("resources", "one entry of three numbers per resource"),
    "Graph.recent": ("resources", "one entry of three numbers per new resource"),
    "Graph.twins": ("twins", "a term whose 60-bit hash collides with another's, resolved by its second "
                             "hash: three numbers"),
    "Graph.pending": ("resources", "a list of queued links per district"),
    "Graph.by_seq": ("resources", "one reference per resource"),
    "Graph.predicate_index": ("resources", "the subjects of each predicate"),
    "Graph.value_hashes": ("resources", "the subjects of each literal"),
    "Graph.ghost_predicates": ("resources", "the removals"),
    "Graph.ghost_values": ("resources", "the removals"),
    "Graph.words": ("resources", "the subjects of each word"),
    "Graph.word_queue": ("resources", "a queued text literal: text under 256 bytes, noted words under 256 bytes"),
    "Graph.word_listed": ("resources", "a (subject, word) pair"),
    "Graph.objects": ("resources", "one entry of two numbers per predicate, its set in a node of its own"),
    "ObjectSet.members": ("resources", "the distinct objects of a predicate, one reference each, `Graph::OBJECTS_MAX` "
                                       "at most, written once each, then let go for good"),
    "node<ObjectSet>": ("resources", "a state and the reference of its list"),
    "Graph.bulk_progress": ("bulk_load", "the pass names, fixed by the code"),
    "Graph.edits": ("bulk_load", "two numbers per triple changed since the load, 100,000 at most"),
    "Resource.out_list": ("resources", "the outgoing links beyond those held by the resource"),
    "Resource.in_list": ("resources", "the incoming links beyond those held by the resource"),
    "Resource.value_pages": ("resources", "the literal pages, 64 literals and 4,096 bytes each"),
    "Content.pieces": ("resources", "the pieces of a long term or a long literal, 1,024 bytes each"),
    "node<Resource>": ("resources", "an IRI at the length limit, kept in a Content beyond 512 bytes"),
    "node<Content>": ("resources", "a long term or a long literal"),
    "node<Piece>": ("resources", "1,024 bytes"),
    "node<ValuePage>": ("resources", "64 literals and 4,096 bytes"),
    # the revoked tokens
    "var held_ids": ("tokens", "exactly 128 hexadecimal digits per revoked token"),
}

# The tables allowed to carry text in their key, and why: every other persistent table takes a numeric key
# (the hash of the text, collisions resolved by a second hash, like `terms` and `twins`). Text carried by the key:
# the key is a `String`, or an inline type that carries a `String`.
TEXT_KEYS = {
    "Graph.bulk_progress": "the pass names of the bulk load, fixed by the code",
    "var held_ids": "exactly 128 hexadecimal digits",
}
# The tables allowed to carry text in values stored inline in the leaf, and why.
TEXT_VALUES = {
    "Graph.word_queue": "text kept under 256 bytes (`Graph::inline_max`), noted words under 256 bytes, an 8-letter language",
}
# The structures of GreyCat's library (lib/) that store a client-chosen text in a key or an inline value: outside
# the program's code, a limit documented in docs/operations.md (the section on how much storage writes take, Explorer tracking).
LIBRARY = {
    "explorer/explorer_index.gcl var errors": "error groups: a key made of the source, the message (500 bytes at "
                                              "most) and the frame; message and five examples inline",
    "explorer/explorer_index.gcl var tasks": "task series, by function name (fixed by the projects' code)",
    "explorer/explorer_index.gcl var routes": "HTTP route series: 200 bytes at most, 1,000 routes at most",
    "explorer/explorer_index.gcl var deployments": "one deployment per start: versions of the program and of GreyCat",
    "explorer/explorer_index.gcl Deployment.tasks": "task buckets of a deployment, by function name",
    "explorer/explorer_index.gcl var worlds": "series of GreyCat worlds, by number: their name inline (no "
                                              "world here)",
}

TABLES = ("nodeIndex", "nodeList", "nodeTime", "nodeGeo")
STORED = re.compile(r"\bnode<([A-Za-z_][A-Za-z_0-9]*\??)>")
TYPE_HEADER = re.compile(r"(?:^|\s)type\s+([A-Za-z_][A-Za-z_0-9]*)")
VARIABLE = re.compile(r"^(?:private\s+)?var\s+([A-Za-z_][A-Za-z_0-9]*)\s*:\s*(.+?)\s*$", re.S)
FIELD = re.compile(r"^((?:(?:private|static|native)\s+)*)([A-Za-z_][A-Za-z_0-9]*)\s*:\s*(.+?)\s*(?:=.*)?$", re.S)
ANNOTATIONS = re.compile(r"^(?:@\w+(?:\([^)]*\))?\s*)+")
PRIMITIVES = {"int", "float", "bool", "char", "time", "duration", "geo", "any", "null", "node", "Date", "t2", "t3", "t4",
              "t2f", "t3f", "t4f", "str"}


def without_comments(text):
    """The GCL text without its comments (`//` to the end of the line, `/* … */`), strings kept as they are."""
    out, i, quote = [], 0, False
    while i < len(text):
        c = text[i]
        if quote:
            out.append(c)
            if c == "\\" and i + 1 < len(text):
                out.append(text[i + 1])
                i += 1
            elif c == '"':
                quote = False
        elif c == '"':
            quote = True
            out.append(c)
        elif text.startswith("//", i):
            while i < len(text) and text[i] != "\n":
                i += 1
            continue
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = len(text) if end < 0 else end + 2
            continue
        else:
            out.append(c)
        i += 1
    return "".join(out)


def blocks(text):
    """The statements of a text at the first brace level: (text before, body between braces or None). A
    statement ends at a `;` or at a `{ … }` block, strings included."""
    out, start, i, quote = [], 0, 0, False
    while i < len(text):
        c = text[i]
        if quote:
            if c == "\\":
                i += 1
            elif c == '"':
                quote = False
        elif c == '"':
            quote = True
        elif c == ";":
            out.append((text[start:i].strip(), None))
            start = i + 1
        elif c == "{":
            depth, j, inner = 1, i + 1, False
            while j < len(text) and depth:
                d = text[j]
                if inner:
                    if d == "\\":
                        j += 1
                    elif d == '"':
                        inner = False
                elif d == '"':
                    inner = True
                elif d == "{":
                    depth += 1
                elif d == "}":
                    depth -= 1
                j += 1
            out.append((text[start:i].strip(), text[i + 1:j - 1]))
            start = i = j
            continue
        i += 1
    if text[start:].strip():
        out.append((text[start:].strip(), None))
    return out


def generic(t):
    """A GCL type as read: (name, [parameters]), without the `?` of an optional type."""
    t = t.strip().rstrip("?").strip()
    if "<" not in t:
        return t, []
    head, inner = t[:t.index("<")].strip(), t[t.index("<") + 1:t.rindex(">")]
    args, depth, start = [], 0, 0
    for i, c in enumerate(inner):
        if c == "<":
            depth += 1
        elif c == ">":
            depth -= 1
        elif c == "," and depth == 0:
            args.append(inner[start:i])
            start = i + 1
    args.append(inner[start:])
    return head, [a.strip() for a in args]


def tables_in(t):
    """Every table (`nodeIndex`…) in a type, however deeply nested: [(name, [parameters])]."""
    head, args = generic(t)
    found = [(head, args)] if head in TABLES else []
    for a in args:
        found += tables_in(a)
    return found


def read_declarations(files):
    """The declarations of a set of GCL files: (variables {name: type}, types {name: (stored, {field: type})})."""
    variables, types = {}, {}
    for path in files:
        for before, body in blocks(without_comments(path.read_text())):
            bare = ANNOTATIONS.sub("", before).strip()
            if body is None:
                if (m := VARIABLE.match(bare)):
                    variables[m.group(1)] = m.group(2)
                continue
            header = TYPE_HEADER.search(bare)
            if not header or re.search(r"(?:^|\s)(?:fn|enum)\s", bare.split("type")[0] + " "):
                continue
            stored = not re.search(r"@volatile\b", before)
            fields = {}
            for inside, block in blocks(body):
                if block is not None:
                    continue  # a function and its body
                m = FIELD.match(ANNOTATIONS.sub("", inside).strip())
                if m and "static" not in m.group(1).split() and not re.search(r"\bfn\b", inside):
                    fields[m.group(2)] = m.group(3)
            types[header.group(1)] = (stored, fields)
    return variables, types


def carries_text(t, types, seen=()):
    """True when a type stored inline carries text: `String`, or an array, a hash map or one of the program's types that
    carries one. A `node<…>` and a table are references, of fixed size."""
    head, args = generic(t)
    if head == "String":
        return True
    if head in TABLES or head == "node" or head in PRIMITIVES or head in seen:
        return False
    if head in types:
        return any(carries_text(f, types, seen + (head,)) for f in types[head][1].values())
    return any(carries_text(a, types, seen) for a in args)


def analyse(files):
    """The persistent structures of `files`: {name: declared type}, and the tables that carry text in their key or
    in an inline value: {name: ["key" and/or "value"]}. A field of an `@volatile` type is not stored and not
    reported; a `node<T>` inside a function is not a declaration."""
    variables, types = read_declarations(files)
    found, references, text = {}, [], {}
    declarations = [(f"var {n}", t) for n, t in variables.items()]
    for owner, (stored, fields) in types.items():
        if stored:
            declarations += [(f"{owner}.{n}", t) for n, t in fields.items()]
    for name, t in declarations:
        inside = tables_in(t)
        if inside or name.startswith("var ") and generic(t)[0] == "node":
            found[name] = t
        references.append(t)
        for head, args in inside:
            if head == "nodeIndex" and args and carries_text(args[0], types):
                text.setdefault(name, []).append("key")
            value = args[-1] if args else ""
            if args and generic(value)[0] not in TABLES and carries_text(value, types):
                text.setdefault(name, []).append("value")
    for declared in references:
        for kind in STORED.findall(declared):
            found[f"node<{kind}>"] = f"node<{kind}>"
    return found, {name: sorted(set(kinds)) for name, kinds in text.items()}


def gcl_files(sources=SOURCES):
    return sorted(p for p in (sources / "src").rglob("*.gcl") if not p.name.endswith("_test.gcl")) + [sources / "project.gcl"]


def structures(sources=SOURCES):
    """The persistent structures of the GCL code (tests excluded): {name: declared type}."""
    return analyse(gcl_files(sources))[0]


def text_tables(sources=SOURCES):
    """The tables of the GCL code that carry text: {name: ["key", "value"]}."""
    return analyse(gcl_files(sources))[1]


def test_every_persistent_structure_is_listed_and_has_a_scenario():
    """The guard: a structure added to the model without being added here fails the test, with its name; so does a
    structure removed. Every named scenario exists, and every structure without a scenario says why."""
    found = structures()
    assert len(found) > 20, f"the guard no longer sees the structures: {sorted(found)}"
    new = sorted(set(found) - set(STRUCTURES))
    assert not new, ("persistent structures missing from STRUCTURES: " + ", ".join(new)
                     + ". Add them with the scenario that fills them at the worst of their limits (SCENARIOS)")
    gone = sorted(set(STRUCTURES) - set(found))
    assert not gone, "structures in STRUCTURES missing from the code: " + ", ".join(gone)
    for name, (scenario, why) in STRUCTURES.items():
        assert scenario is None or scenario in SCENARIOS, f"{name}: unknown scenario {scenario}"
        assert why.strip(), f"{name}: empty reason"


def test_a_text_keyed_persistent_table_outside_the_list_is_refused():
    """The rule: every persistent table takes a numeric key, collisions included (names with the same hash can be
    found offline: they do not go into a text-keyed table). A leaf holds about a thousand keys and is rewritten
    whole: keyed by text, its size follows the length of the keys the client chooses."""
    text = text_tables()
    keys = sorted(name for name, kinds in text.items() if "key" in kinds)
    for name in ("var graph_keys", "var graph_twins", "Graph.twins", "Graph.terms"):
        assert name not in keys, name
    outside = [name for name in keys if name not in TEXT_KEYS]
    assert not outside, "text-keyed tables outside TEXT_KEYS: " + ", ".join(outside) + ". Give them a numeric key"
    assert sorted(TEXT_KEYS) == keys, f"a listed table is no longer keyed by text: {sorted(set(TEXT_KEYS) - set(keys))}"
    values = sorted(name for name, kinds in text.items() if "value" in kinds)
    assert values == sorted(TEXT_VALUES), f"tables whose inline values carry text: {values}, listed: {sorted(TEXT_VALUES)}"


def test_the_guard_sees_a_new_structure(tmp_path):
    """The guard itself: a new field of a stored type, and a module variable, are reported; a field of an
    `@volatile` type is not."""
    (tmp_path / "src").mkdir()
    (tmp_path / "project.gcl").write_text("var fresh: nodeIndex<String, int>;\n")
    (tmp_path / "src" / "m.gcl").write_text("type T {\n    a: nodeList<node<Thing>>?;\n    r: node<Other>;\n}\n"
                                            "@volatile\ntype V {\n    b: nodeIndex<int, int>;\n    c: node<Passing>;\n}\n")
    assert structures(tmp_path) == {"var fresh": "nodeIndex<String, int>", "T.a": "nodeList<node<Thing>>?", "node<Thing>": "node<Thing>",
                                    "node<Other>": "node<Other>"}


# The declaration shapes the guard must see. Each shape: the GCL text, what must be reported, and the tables that
# carry text in their key or value.
SHAPES = {
    "plain field": ("type T {\n    a: nodeIndex<String, int>;\n}\n", {"T.a"}, {"T.a": ["key"]}),
    "module variable": ("var a: nodeIndex<String, int>;\n", {"var a"}, {"var a": ["key"]}),
    "comment at the end of the line": ("type T {\n    a: nodeIndex<String, int>; // the names\n}\n", {"T.a"}, {"T.a": ["key"]}),
    "camelCase name": ("type T {\n    byName: nodeIndex<String, int>;\n}\n", {"T.byName"}, {"T.byName": ["key"]}),
    "optional variable": ("var a: nodeIndex<String, int>?;\n", {"var a"}, {"var a": ["key"]}),
    "private type": ("private type T {\n    a: nodeIndex<String, int>;\n}\n", {"T.a"}, {"T.a": ["key"]}),
    "private field and annotation": ("@library_only\nabstract type T {\n    private a: nodeIndex<String, int>;\n    static B: int = 3;\n}\n",
                                     {"T.a"}, {"T.a": ["key"]}),
    "two-space indentation": ("type T {\n  a: nodeIndex<String, int>;\n}\n", {"T.a"}, {"T.a": ["key"]}),
    "declaration over two lines": ("type T {\n    a: nodeIndex<String,\n        int>;\n}\n", {"T.a"}, {"T.a": ["key"]}),
    "table in an array": ("type T {\n    a: Array<nodeIndex<String, int>>;\n}\n", {"T.a"}, {"T.a": ["key"]}),
    "table as the value of a table": ("type T {\n    a: nodeIndex<int, nodeIndex<String, int>>;\n}\n", {"T.a"}, {"T.a": ["key"]}),
    "key of a type with text": ("type K {\n    s: String;\n}\ntype T {\n    a: nodeIndex<K, bool>;\n}\n", {"T.a"}, {"T.a": ["key"]}),
    "value of a type with text": ("type V {\n    s: String?;\n}\ntype T {\n    a: nodeIndex<int, V>;\n}\n", {"T.a"}, {"T.a": ["value"]}),
    "list of texts": ("var a: nodeList<Array<String>>;\n", {"var a"}, {"var a": ["value"]}),
    "array of texts in a node": ("type T {\n    s: Array<String>;\n}\nvar n: node<T>;\n", {"var n", "node<T>"}, {}),
    "reference only": ("type K {\n    s: String;\n}\nvar a: nodeIndex<int, node<K>>;\n", {"var a", "node<K>"}, {}),
    "function and quoted text": ('type T {\n    a: nodeIndex<int, int>;\n    fn f(): String {\n        var x = "}; b: nodeIndex<String, int>;";\n'
                                 '        return x;\n    }\n    c: nodeTime<int>;\n}\n', {"T.a", "T.c"}, {}),
}


@pytest.mark.parametrize("shape", sorted(SHAPES))
def test_the_guard_sees_every_declaration_shape(tmp_path, shape):
    text, expected, with_text = SHAPES[shape]
    (tmp_path / "src").mkdir()
    (tmp_path / "project.gcl").write_text("")
    (tmp_path / "src" / "m.gcl").write_text(text)
    found, texts = analyse([tmp_path / "project.gcl", tmp_path / "src" / "m.gcl"])
    assert set(found) == expected, found
    assert texts == with_text, texts


def test_the_library_structures_that_carry_text_are_listed():
    """GreyCat's library also stores structures, started by `main` (the Explorer). Those that carry text in their
    key or value are a documented limit (LIBRARY, docs/operations.md): a new one fails the test."""
    lib = SOURCES / "lib"
    if not (lib / "explorer").is_dir():
        pytest.fail("GreyCat's library is not installed in ../server/lib: a test that does not run is a "
                    "failure. In ../server: ./scripts/install_greycat.sh (on a Mac: GREYCAT_ARCH=arm64-apple "
                    "./scripts/install_greycat.sh)")
    found = set()
    for path in sorted((lib / "explorer").glob("*.gcl")):
        for name in analyse([path])[1]:
            found.add(f"{path.relative_to(lib)} {name}")
    assert found == set(LIBRARY), f"found: {sorted(found)}"
    assert all(why.strip() for why in LIBRARY.values())


# --- the test on a real GreyCat ---------------------------------------------------------------------------------

# Each test starts GreyCat twice and writes more than a thousand times, each write in its own transaction.
TEST_TIMEOUT_SECONDS = 300
# Separate writes: beyond a thousand, an index leaf splits; a text-keyed graph table would leak from about
# 965 names of 4,096 bytes.
WRITES = 1100


def start_with_admin(tmp_path_factory, name, **settings):
    """A test GreyCat (`footprint.start_server`), with the admin account in the administrator role, for the live bytes
    and the revoked tokens. Returns (server, writing client, admin client, admin password)."""
    admin = secrets.token_hex(24)
    server, gc = footprint.start_server(tmp_path_factory, name, GC_ADMIN_PASSWORD=admin, GC_ADMIN_ROLE="full_admin", **settings)
    return server, gc, common.GreyCat(f"http://127.0.0.1:{server.port}", user="admin", password=admin), admin


def live_mb(admin):
    """The live bytes of the storage, according to GreyCat, in megabytes. Reads every block: called twice per test."""
    return admin.call("runtime::Runtime::store_stats", [], timeout=120)["live_bytes"] / 1048576


def wait_for(condition, seconds, what):
    """Waits for `condition()` to be true, `seconds` at most; fails clearly at the deadline."""
    deadline = time.time() + seconds
    while not condition():
        if time.time() > deadline:
            pytest.fail(f"{what}: not done within {seconds} s")
        time.sleep(0.5)


def word_queue_empty(gc, names, seconds=120):
    """Waits for the word index queue of every graph in `names` to be empty, `seconds` at most. A graph seen
    empty is not read again: nothing is written to it during the wait."""
    remaining = list(names)

    def empty():
        remaining[:] = [g for g in remaining if gc.call("load_api::stats", [g])["words_waiting"] > 0]
        return not remaining

    wait_for(empty, seconds, f"word index queue ({len(names)} graphs)")


def data_held(gc, names):
    """What GreyCat holds, as a client sees it: the list of graphs, and the triple count of each graph in `names`."""
    return {"graphs": sorted(gc.call("sparql_api::graphs", [])), "triples": {g: gc.call("load_api::count", [g]) for g in names}}


def differences(before, after):
    """What differs between two readings of `data_held`, in a few readable lines."""
    out = []
    lost, new = set(before["graphs"]) - set(after["graphs"]), set(after["graphs"]) - set(before["graphs"])
    if lost or new:
        out.append(f"{len(lost)} graphs lost, {len(new)} new")
    changed = [(g[:60], before["triples"][g], after["triples"][g]) for g in before["triples"] if before["triples"][g] != after["triples"][g]]
    if changed:
        out.append(f"{len(changed)} triple counts changed, including {changed[:3]}")
    return "; ".join(out)


def update(gc, text):
    footprint.update(gc, text)


# The deviations allowed by `compacted_footprint`, the same whether the processors are idle or saturated:
# - live bytes beyond the bytes written: from 0.02 MB (tokens) to 1.0 MB (resources: dictionary and indexes);
# - largest live block: 2.0 MB (128 names of 16,384 bytes in a block of `Graph` nodes);
# - space after compaction beyond the live bytes: from 0.29 to 0.37 MB. The background tidying resumed at start-up
#   would add up to 3.3 MB in the collision pairs test: it is done before the stop (see `tidy_before_stop`).
LIVE_MARGIN_MB = 2.0
LARGEST_BLOCK_MB = 4.0
COMPACTED_MARGIN_MB = 4.0


def tidy_before_stop(server, gc, names):
    """Does the background tidying of every graph in `names` before the stop that precedes compaction: its pending
    terms (`load_api::settle`) and its queued incoming links (`load_api::tidy`, one district per call). Then checks
    that no graph has a pending term or a queued link left.

    Each graph created by a SPARQL update keeps its pending terms (`Graph.recent`) and its incoming link queued
    until the background tidying, which serves the graphs round after round, every 5 s: after 300 creations, nearly
    all of them are still waiting at the stop. Restarted on the compacted storage, GreyCat resumes that tidying as soon
    as it starts, and each graph served rewrites its block of 128 `Graph` nodes, 2 MB with 16,384-byte names, whose old
    copy stays in the zone files until rest. The space read just after the start would count 0, 1 or 2 of these
    copies depending on the rounds already run: the long-names test would measure 5.8, 7.8 or 9.9 MB after compaction
    for 4.80 MB live. With the tidying done before the stop, the restart has nothing to tidy: the space after
    compaction is that of the structures, 5.09 MB here, whatever the moment of the measurement."""
    automate = server.client()
    # The background tidying is still running: a call that tidies the same district at the same time is refused whole
    # by GreyCat ("incompatible fusion, field=graph::Graph::tidy_turn", by design: see `tidy_district`), nothing is
    # written. It is replayed as in the loaders (`bulk_load.retry_on_conflict`, bounded); any other error is raised.
    for g in names:
        left = bulk_load.retry_on_conflict(lambda g=g: automate.call("load_api::settle", [g]))
        assert left == 0, f"{g[:60]}: {left} terms still pending after a tidying"
        # bounded: one district per call, and every graph of the tests fits in a few districts
        for _ in range(100):
            if bulk_load.retry_on_conflict(lambda g=g: automate.call("load_api::tidy", [g])) == 0:
                break
    waiting = []
    for g in names:
        s = gc.call("load_api::stats", [g])
        if s["recent"] > 0 or s["pending"] > 0:
            waiting.append((g[:60], s["recent"], s["pending"]))
    assert not waiting, f"tidying left to do before the stop (graph, terms, links): {len(waiting)}, including {waiting[:3]}"


def compacted_footprint(server, gc, admin):
    """The live bytes and the largest live block (type, MB) once the writes are done, then the space of the zone
    files after a stop and a restart with `GC_MAINTENANCE=defrag`, in MB. Fails if the data have changed.

    The space kept without compaction does not measure the structures: it depends on the machine's load during the
    writes and on the moment of the stop. With long names (300 graphs with 16,384-byte names), it varies widely from
    one run to the next, and passes the limit when the processors are saturated. Compaction gives that
    space back reproducibly; what it keeps, and the live bytes, are what the structures hold.
    The live bytes cannot be compared from one start to the next: the background tasks keep the name of the last graph
    served (see `names_footprint`). The restart is therefore judged on the data. The live bytes are measured without
    waiting for the word index queue: indexing adds about 20 bytes per literal, 0.03 MB at most for the scenarios,
    and the names kept by the background tasks 0.05 MB at most, well under `LIVE_MARGIN_MB`. The resources scenario
    still waits for its queue, for the word index itself. The background tidying is done before the measurement
    (`tidy_before_stop`): the restart has nothing left to tidy that would write during the measurement."""
    names = gc.call("sparql_api::graphs", [])
    tidy_before_stop(server, gc, names)
    st = admin.call("runtime::Runtime::store_stats", [], timeout=120)
    largest = max(st["types"], key=lambda t: t["max_bytes"])
    before = data_held(gc, names)
    server.stop()
    server.extra["GC_MAINTENANCE"] = "defrag"
    gc = footprint.start(server)
    compacted = footprint.zone_files_mb(server)
    after = data_held(gc, names)
    assert after == before, f"data changed by the restart with compaction: {differences(before, after)}"
    return st["live_bytes"] / 1048576, (str(largest["type"]), largest["max_bytes"] / 1048576), compacted


def judge(name, start, written, measurement):
    """The three checks of `compacted_footprint`, with the compared figures in each failure."""
    live, (largest_type, largest), compacted = measurement
    summary = (f"{name}: {written:.2f} MB written, {live - start:.2f} MB more live ({live:.2f} in all), largest "
               f"block {largest:.2f} MB ({largest_type}), {compacted:.2f} MB after compaction")
    print(summary)
    assert live - start <= written + LIVE_MARGIN_MB, f"live bytes: {summary}"
    assert largest <= LARGEST_BLOCK_MB, f"largest block: {summary}"
    assert compacted <= live + COMPACTED_MARGIN_MB, f"space after compaction: {summary}"


def graphs(server, gc, admin, limit=footprint.IRI_LIMIT, count=WRITES):
    """The graph table and the `Graph` nodes: `count` graphs with names of `limit` bytes, each created by its own
    SPARQL update; then another account creates 10 graphs with short names and clears one of them 10 times.
    With a text-keyed table instead of the numeric key, 987 creations at 4,096 bytes would keep 72 MB at rest, then
    from 75 to 110 MB. Returns the bytes written (the names), in megabytes."""
    for i in range(count):
        update(gc, f'INSERT DATA {{ GRAPH <{footprint.graph_name(i, limit)}> {{ <urn:e:s> <urn:e:p> <urn:e:o> }} }}')
    for j in range(10):
        update(gc, f'INSERT DATA {{ GRAPH <urn:h:short{j}> {{ <urn:e:s> <urn:e:p> <urn:e:o> }} }}')
    for _ in range(10):
        update(gc, "CLEAR GRAPH <urn:h:short0>")
    assert len(gc.call("sparql_api::graphs", [])) >= count + 10
    return count * limit / 1048576


def resources(server, gc, admin):
    """The dictionary, the resources and the indexes of a graph: `WRITES` updates, each a new subject with an IRI
    at the limit (kept in pieces), a 250-byte literal of distinct words (word index queue), and a link; one
    subject in five also gets a literal on a shared subject (literal pages). Then 300 separate removals (ghosts),
    and the word index queue emptied by the background indexing."""
    g = "<urn:e:r>"
    subject = lambda i: f"urn:e:r/{i:05d}/" + "s" * (footprint.IRI_LIMIT - 15)  # noqa: E731
    words = lambda i: " ".join(f"m{i:05d}x{k:02d}" for k in range(25))[:250]  # noqa: E731
    for i in range(WRITES):
        more = f'<urn:e:big> <urn:e:v> "{i} {words(i)}"' if i % 5 == 0 else ""
        update(gc, f'INSERT DATA {{ GRAPH {g} {{ <{subject(i)}> <urn:e:p{i % 50}> "{words(i)}" . '
                   f'<{subject(i)}> <urn:e:link> <urn:e:o{i}> . {more} }} }}')
    for i in range(300):
        update(gc, f'DELETE DATA {{ GRAPH {g} {{ <{subject(i)}> <urn:e:p{i % 50}> "{words(i)}" }} }}')
    wait_for(lambda: gc.call("load_api::stats", [g])["words_waiting"] == 0, 120, "word index queue")
    assert gc.call("load_api::count", [g]) == 2 * WRITES + WRITES // 5 - 300
    return WRITES * (footprint.IRI_LIMIT + 250 + 300) / 1048576


def tokens(server, gc, admin):
    """The revoked tokens: `WRITES` identifiers of 128 digits, each revoked by its own call, then 10 given back."""
    ids = [secrets.token_hex(64) for _ in range(WRITES)]
    for i in ids:
        admin.call("revocation_api::take_back", [i])
    for i in ids[:10]:
        assert admin.call("revocation_api::give_back", [i]) is True
    return WRITES * 128 / 1048576


def bulk_loaded(server, gc, admin):
    """The pass counts of a bulk load (`bulk_progress`) and the edits since that load (`edits`): a sorted set
    loaded through all its passes, then `WRITES` insertions one by one, each in its own transaction.
    The set is loaded without its word pass (without `LOAD_WORDS=1`): the graph has no word index, and its texts written
    one by one do not go into the queue: otherwise they would stay there, and the queue would not be empty
    after 300 s, idle (docs/measurements.md, "The word index")."""
    graph, work = "<urn:e:sorted>", server.root / "sorted"
    out, sort_work = work / "sets", work / "work"
    out.mkdir(parents=True)
    sort_work.mkdir()
    bulk_sort.words_into(bulk_sort.sort_all(bulk_sort.triples(io.BytesIO(loading.NT)), out, sort_work, log=lambda _: None),
                         out / "values.gz", out / "words.gz", sort_work)
    automate = loading.holding(server.client(), graph, 7)
    automate.call("bulk_api::bulk_stamp", [graph, 7], 60)
    for name, file, fn in bulk_load.PASSES:
        bulk_load.load_pass(name, bulk_sort.read_gz(out / file), bulk_load.sender(automate, graph, name, fn, work, extra=(7,)), [], lambda row: None, size=100)
    automate.call("bulk_api::bulk_finish", [graph, 7], 60)
    assert automate.call("bulk_api::bulk_release", [graph, 7, 1]) is True
    for i in range(WRITES):
        update(gc, f'INSERT DATA {{ GRAPH {graph} {{ <e:n{i}> <e:label> "{i}" }} }}')
    stats = gc.call("load_api::stats", [graph])
    assert stats["edited"] is True
    assert (stats["words_indexed"], stats["words_waiting"]) == (False, 0), stats
    return WRITES * 40 / 1048576


COLLISIONS = Path(__file__).resolve().parent / "hash_collisions"


def collision_pairs(size):
    """Pairs of graph names with the same 60-bit hash (`Graph::name_hash`), found offline: IRIs of `size` bytes,
    (A, B). Each pair is checked again here by GreyCat's computation written in Python."""
    path = COLLISIONS / f"collisions_{size}.tsv"
    text = path.read_text() if path.exists() else gzip.decompress((COLLISIONS / f"collisions_{size}.tsv.gz").read_bytes()).decode()
    out = []
    for line in text.splitlines():
        a, b, h = line.split("\t")
        hashes = [int(hashlib.sha256(x.encode()).hexdigest()[:15], 16) for x in (a, b)]
        assert a != b and hashes == [int(h), int(h)] and len(a) == size + 2, (a[-20:], b[-20:])
        out.append((a, b))
    return out


def twins(server, gc, admin, size=4096, count=None):
    """The collision tables (`graph_twins`, `twins`): real pairs of names with the same hash, each name created
    by its own update, then the same names as subjects of a graph, then 10 `CLEAR GRAPH` of the first second name.
    Keyed by text, the second names would sit in a table rewritten whole: 221 pairs of 16,384 bytes would keep
    118 MB after a restart. Returns the bytes written (the names), in megabytes."""
    pairs = collision_pairs(size)[:count]
    for a, b in pairs:
        update(gc, f'INSERT DATA {{ GRAPH {a} {{ <urn:e:s> <urn:e:p> "a" }} }}')
        update(gc, f'INSERT DATA {{ GRAPH {b} {{ <urn:e:s> <urn:e:p> "b" }} }}')
        update(gc, f'INSERT DATA {{ GRAPH <urn:e:twins> {{ {a} <urn:e:p> "a" . {b} <urn:e:p> "b" }} }}')
    for _ in range(10):
        update(gc, f"CLEAR GRAPH {pairs[0][1]}")
    names = set(gc.call("sparql_api::graphs", []))
    assert all(a in names and b in names for a, b in pairs)
    assert gc.call("load_api::count", ["<urn:e:twins>"]) == 2 * len(pairs)
    return 4 * len(pairs) * (size + 2) / 1048576


SCENARIOS = {"graphs": graphs, "resources": resources, "tokens": tokens, "bulk_load": bulk_loaded, "twins": twins}


# The two long tests of the module each sit in a class: pytest-xdist (--dist loadscope, scripts/verify.sh) makes each
# class a unit of its own, which may run on another process than the rest of the module; the two classes may also
# share a process. Each test starts its own GreyCat servers. In the module, they take about 84 s and 78 s on GreyCat
# 8.4.666 and a 16-core Linux x86_64 runner.
class TestEveryStructureFilled:
    @pytest.mark.timeout(TEST_TIMEOUT_SECONDS)  # two GreyCat starts and more than a thousand separate writes
    @pytest.mark.parametrize("scenario", sorted(SCENARIOS))
    def test_every_structure_filled_at_its_worst_keeps_the_storage_to_the_live_data(self, tmp_path_factory, scenario):
        every_structure_filled(tmp_path_factory, scenario)


def every_structure_filled(tmp_path_factory, scenario):
    """The live bytes follow the bytes written, no block comes near the leak threshold, and the space after
    compaction stays with the live bytes (see `compacted_footprint`)."""
    server, gc, admin, _ = start_with_admin(tmp_path_factory, f"structures_{scenario}")
    try:
        start = live_mb(admin)
        written = SCENARIOS[scenario](server, gc, admin)
        judge(scenario, start, written, compacted_footprint(server, gc, admin))
    finally:
        server.stop()


@pytest.mark.timeout(TEST_TIMEOUT_SECONDS)  # two GreyCat starts and 310 separate writes
def test_at_the_highest_iri_length_limit_graph_names_keep_the_storage_to_the_live_data(tmp_path_factory):
    """At the highest allowed value of `TRIPLESTORE_IRI_MAX_BYTES` (16,384), 300 graphs created one by one.
    Keyed by text, 110 creations at 32,768 would keep 134 MB at rest, and at 16,384, 300 names would make a 4.7 MB
    leaf. The cost of one graph is also measured: linear, the name plus a few kilobytes. Checks of
    `compacted_footprint`: a text-keyed table in place of the names would fail them on the live bytes (4.8 MB more
    than the names) and on the largest block (its 4.7 MB leaf)."""
    server, gc, admin, _ = start_with_admin(tmp_path_factory, "structures_names", TRIPLESTORE_IRI_MAX_BYTES="16384")
    try:
        start = live_mb(admin)
        written = graphs(server, gc, admin, limit=16384, count=300)
        measurement = compacted_footprint(server, gc, admin)
        per_graph = (measurement[0] - start - written) * 1024 / 310
        print(f"Long names: {per_graph:.1f} KB live per graph beyond its name")
        assert per_graph < 64, f"a graph costs {per_graph:.1f} KB live beyond its name"
        judge("Long names", start, written, measurement)
    finally:
        server.stop()


def ordinary(pairs):
    """The same names, the second of each pair changed in its last digit: same length, another hash."""
    return [(a, b[:-2] + ("0" if b[-2] != "0" else "1") + ">") for a, b in pairs]


# The deviations allowed between the pairs and the ordinary names: 19.18 MB live, to within 0.01 MB, pairs and
# ordinary names alike; after compaction, about 19.6 MB, and up to 22.5 MB, either way: what GreyCat writes at
# start-up (one more write, then a restart: 4.1 MB more). That surplus is the background tidying (terms, links),
# resumed at start-up unless it is done before the stop (see `tidy_before_stop`). The 0.1 MB also covers the names of
# the last graphs served by the background tasks, three at most, of 16,384 bytes each (see `names_footprint`).
PAIRS_LIVE_MARGIN_MB = 0.1
PAIRS_COMPACTED_MARGIN_MB = 4.0


def names_footprint(tmp_path_factory, name, pairs):
    """A GreyCat at the highest IRI length limit: each name of `pairs` created by its own update, then as subjects
    of a graph, then 10 `CLEAR GRAPH` of the first second name. Then a stop and a restart with
    `GC_MAINTENANCE=defrag`. Returns (live bytes, space after compaction), in MB.

    The space kept without compaction cannot be compared from one GreyCat to another: it depends on the machine's
    load during the writes, not on the names. For the same 910 writes, it varies several times over, pairs and
    ordinary names alike, and goes on falling long after the writes. Compaction gives back all that space,
    reproducibly; what it keeps is what the structures really hold."""
    server, gc, admin, _ = start_with_admin(tmp_path_factory, name, TRIPLESTORE_IRI_MAX_BYTES="16384")
    try:
        for a, b in pairs:
            update(gc, f'INSERT DATA {{ GRAPH {a} {{ <urn:e:s> <urn:e:p> "a" }} }}')
            update(gc, f'INSERT DATA {{ GRAPH {b} {{ <urn:e:s> <urn:e:p> "b" }} }}')
            update(gc, f'INSERT DATA {{ GRAPH <urn:e:twins> {{ {a} <urn:e:p> "a" . {b} <urn:e:p> "b" }} }}')
        for _ in range(10):
            update(gc, f"CLEAR GRAPH {pairs[0][1]}")
        assert gc.call("load_api::count", ["<urn:e:twins>"]) == 2 * len(pairs)
        # The live bytes are measured with the word index queue empty: every literal written waits there, and the
        # background indexing, which writes the index, moves at the pace the machine's load allows.
        names = [g for a, b in pairs for g in (a, b)] + ["<urn:e:twins>"]
        word_queue_empty(gc, names)
        # the restart has nothing left to tidy that would rewrite blocks of `Graph` nodes during the measurement
        tidy_before_stop(server, gc, gc.call("sparql_api::graphs", []))
        live = live_mb(admin)
        before = data_held(gc, names)
        server.stop()
        server.extra["GC_MAINTENANCE"] = "defrag"
        gc = footprint.start(server)
        compacted = footprint.zone_files_mb(server)
        # Compaction changes nothing in the data. The live bytes would not show it: each background task keeps the
        # name of the last graph it served (`tidy_settled`, `tidy_filed`, `words_indexed_last`), up to 16,384
        # bytes here. The same data, one literal in a graph with a long name and one in a graph with a short name,
        # count the long name in their live bytes only if the word index serves it last: the live bytes after
        # compaction can differ from those before for the same data.
        after = data_held(gc, names)
        assert after == before, f"{name}: data changed by the compaction: {differences(before, after)}"
        return live, compacted
    finally:
        server.stop()


class TestThreeHundredPairs:
    @pytest.mark.timeout(TEST_TIMEOUT_SECONDS * 2)  # four GreyCat starts and twice 910 separate writes
    def test_three_hundred_pairs_with_the_same_hash_keep_no_more_than_ordinary_names(self, tmp_path_factory):
        three_hundred_pairs(tmp_path_factory)


def three_hundred_pairs(tmp_path_factory):
    """At the highest IRI length limit (16,384), 300 real pairs of names with the same hash. Keyed by text, the
    second name of each pair would cost, at 210 pairs, 91.6 MB at rest, 118 MB after a restart for 7.2 MB of names,
    against 12.4 MB for ordinary names; at 300 pairs, 28.55 MB live and 28.95 MB after
    compaction, against 19.18 and 19.59 for the ordinary names: the same names, without a collision. The pairs hold
    no more than the ordinary names, in live bytes and in space after compaction (see `names_footprint`)."""
    pairs = collision_pairs(16384)[:300]
    pairs_live, pairs_compacted = names_footprint(tmp_path_factory, "structures_collisions", pairs)
    plain_live, plain_compacted = names_footprint(tmp_path_factory, "structures_collisions_ordinary", ordinary(pairs))
    summary = (f"Same hash: pairs {pairs_live:.4f} MB live, {pairs_compacted:.2f} MB after compaction; ordinary names "
               f"{plain_live:.4f}, {plain_compacted:.2f}")
    print(summary)
    assert pairs_live <= plain_live + PAIRS_LIVE_MARGIN_MB, f"live bytes: {summary}"
    assert pairs_compacted <= plain_compacted + PAIRS_COMPACTED_MARGIN_MB, f"space after compaction: {summary}"
