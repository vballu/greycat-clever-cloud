"""Mechanical check of the SPARQL engine written in GCL: every loop counts its work, or says why it is bounded.

A loop that turns without counting a step never reads the clock, so the query escapes its timeout. This script
reads the engine sources and classifies every `for` or `while` loop:

- counted: on every turn, its body calls (at the top level, outside any condition) the work or memory counter of `SpLimits` (`work`, `toil`, `tick`, `step`,
  `check`, `late`: the ones that lead to the clock; memory counters alone are not enough), the step counter of a
  regular expression, or an engine function that counts on every call (list `COUNTING_CALLS`);
- bounded: a `// bounded: reason` comment precedes it and names the constant that bounds it;
- counted elsewhere: a `// counted: reason` comment precedes it and says who counted its work before it
  (most often: the size of the value it walks, counted by the caller before the call).

A loop that is none of these is a fault: `python engine_loops.py` lists it and exits with an error.
A "bounded" reason must name the constant that holds the bound, between backticks (`SpNum::DIGITS_MAX`).
A count written after a `continue`, or behind `&&` or `||`, does not count every turn: it is a fault.
For `graph.gcl` and `ntriples.gcl`, which belong to loading, only the functions the engine calls to read are
checked, and their reasons are kept here (`MODEL_FUNCTIONS`) rather than in those files.
"""
import re
import sys
from pathlib import Path

SOURCES = Path(__file__).resolve().parent.parent / "server" / "src"
FILES = ["sparql/engine.gcl", "sparql/update.gcl", "sparql/parser.gcl", "sparql/writer.gcl", "sparql/regex.gcl", "sparql/number.gcl", "api/sparql_api.gcl", "model/words.gcl"]

# the `SpLimits` counter, called on an object whose name contains "limits"
COUNTER = re.compile(r"limits\w*(\?\?)?\.(work|toil|tick|step|check|late)\(")
# the engine functions that count on every call: each calls the counter before any other work
COUNTING_CALLS = [
    "SpEngine::grouped(", "SpEngine::value(", "SpEngine::eval(", "SpEngine::nested(", "SpEngine::bgp(", "SpEngine::triples(",
    "SpEngine::read(", "SpEngine::walk_path(", "SpEngine::walk_raw(", "SpEngine::reach(", "SpEngine::solutions(", "SpEngine::passes(",
    "SpEngine::join(", "SpEngine::pair_held(", "SpWriter::count(", "SpWriter::xml_counted(", "SpUpdater::content(",
    # regular expressions: every step of the search is counted
    "this.spent(", "this.clock(", "this.copying(", "this.step(",
    # the graph's word search: the query deadline, read every 64 or 1,024 reads
    "Graph::late(", "Graph::passed(", "c.pass()", "c.weigh(", "c.passes(",
    # parser: every look at the text (`peek`) counts a step, and all these methods look at the text
    "this.peek()", "this.next()", "this.take_punct(", "this.take_word(", "this.is_punct(", "this.is_word(", "this.expect_punct(",
    "this.term()", "this.iri()", "this.node(", "this.triples(", "this.properties(", "this.path(", "this.path_sequence(", "this.path_step(",
    "this.path_primary(", "this.path_iri(", "this.expression(", "this.conjunction(", "this.relation(", "this.sum(", "this.product(",
    "this.unary(", "this.primary(", "this.group(", "this.values(", "this.data(", "this.named(", "this.constraint(", "this.bracketed(",
    "this.operation(", "this.quads(", "this.prologue(", "p.prologue(", "p.operation(", "p.take_punct(", "p.peek()", "this.select(", "this.dataset(",
]
MARK = re.compile(r"//\s*(bounded|counted)\s*:\s*(.+)")

# `graph.gcl` and `ntriples.gcl`: the functions the engine calls to read, and the ones they call.
# Their loops count like the others; the reason for those that do not count is kept here, per function,
# rather than in those files, which belong to loading. `Graph.add` and `Graph.remove` (writes) are not
# read here: they belong to loading.
TERM = "counted: the characters of a term; the query text is counted when it is split (`tokens`), an operand before the computation (`toil`), a list from the caller is capped (`SpLimits::listed`)"
# Known limit: a stored value has no size ceiling: it is reformatted in one go, without reading the clock.
# GreyCat's native timeout bounds this case.
STORED = "counted: the characters of a term; a computed value is counted beforehand (`toil`), but a stored value of several megabytes is reformatted in one go, without the clock"
MODEL_FUNCTIONS = {
    "model/graph.gcl": {
        "search_until": "",
        "candidates": "counted: the words of the question, a value read from the query text (`tokens`) or computed, counted before the call (`toil`); the subject lists read the deadline (`Graph::late`)",
        # the search walks the word's list without sorting it, a known subject is read through its values
        "rarest": "", "narrows": "", "lists_read": "", "listed": "", "subject_holds": "", "values_holding": "", "all_in": "", "still_holds": "",
        "walk": "", "emit_values": "", "emit_out": "",
    },
    "model/ntriples.gcl": {
        "skip_ws": TERM, "iri_text": TERM, "check_absolute": TERM, "bnode": TERM, "literal": TERM, "lang": TERM, "unescape": STORED, "escape": STORED,
        "json_codepoint": TERM, "hex4": TERM,
    },
}


def strip(line):
    """A line without its strings or trailing comment, for counting braces."""
    out, i, quote = [], 0, None
    while i < len(line):
        c = line[i]
        if quote:
            if c == "\\":
                i += 2
                continue
            if c == quote:
                quote = None
        elif c in "\"'":
            # a character between single quotes (`'{'`) or a string
            quote = c
        elif line.startswith("//", i):
            break
        else:
            out.append(c)
        i += 1
    return "".join(out)


def loops(path):
    """Every loop of a file: (line, function, header, body, agreed comment or None)."""
    lines = path.read_text().split("\n")
    found, function = [], "?"
    for number, line in enumerate(lines):
        declared = re.match(r"\s*(?:static\s+)?(?:native\s+)?fn\s+(\w+)\s*\(", line)
        if declared:
            function = declared.group(1)
        if not re.match(r"\s*(for|while)\s*\(", line):
            continue
        # the body: from the brace that opens the loop to the one that closes it
        depth, body, started, at = 0, [], False, number
        while at < len(lines):
            bare = strip(lines[at])
            for c in bare:
                if c == "{":
                    depth += 1
                    started = True
                elif c == "}":
                    depth -= 1
            body.append(lines[at])
            if started and depth == 0:
                break
            at += 1
        # the reason: in the comments placed just above the loop, with no line of code between them and the loop
        mark, before = None, number - 1
        while before >= 0 and lines[before].strip().startswith("//") and mark is None:
            found_mark = MARK.search(lines[before])
            if found_mark:
                mark = (found_mark.group(1), found_mark.group(2).strip())
            before -= 1
        found.append((number + 1, function, line.strip(), "\n".join(body), mark))
    return found


def top_level(body):
    """The body of a loop without what sits under a condition or in an inner loop.

    A count placed under an `if` does not count every turn: the names of a SELECT could be read again for
    every solution without a single step. Only what is written at the top level of the body is kept.
    """
    out, depth = [], 0
    for line in body.split("\n"):
        kept = []
        for c in strip(line):
            if c == "{":
                depth += 1
                continue
            if c == "}":
                depth -= 1
                continue
            if depth == 1:
                kept.append(c)
        out.append("".join(kept))
    return "\n".join(out)


def counts(line):
    """True when a top-level line is sure to count: the count is not behind `&&` or `||`.

    `if (passes && SpEngine::grouped(…))` computes nothing, and so counts nothing, as soon as `passes` is
    false: the HAVING conditions would then be walked without a single step.
    """
    places = [m.start() for m in COUNTER.finditer(line)] + [line.find(call) for call in COUNTING_CALLS if call in line]
    if not places:
        return False
    before = line[:min(places)]
    return "&&" not in before and "||" not in before


CONSTANT = re.compile(r"`(?:\w+::)?([A-Z][A-Z0-9_]{2,})`")
KNOWN = None


def named_constant(reason):
    """True when the reason cites a constant that exists: `static NAME` in the sources, or a `TRIPLESTORE_…` setting."""
    global KNOWN
    if KNOWN is None:
        KNOWN = set()
        for path in SOURCES.rglob("*.gcl"):
            KNOWN.update(re.findall(r"static\s+([A-Z][A-Z0-9_]{2,})\s*:", path.read_text()))
    return any(name in KNOWN or name.startswith("TRIPLESTORE_") for name in CONSTANT.findall(reason))


def classify(body, mark):
    first = top_level(body).split("\n")
    whole = [strip(line) for line in body.split("\n")]
    for at, line in enumerate(first):
        if counts(line):
            # A `continue` written before the count, at any level, makes turns that do not count: the count must
            # come before it.
            if any(re.search(r"\bcontinue\b", earlier) for earlier in whole[:at]):
                break
            return "counted"
    if mark:
        if mark[0] == "bounded":
            # a bound has a name: the reason cites the constant that holds it, between backticks
            return "bounded" if named_constant(mark[1]) else "fault"
        return "counted elsewhere"
    return "fault"


def inventory():
    """Every loop of the engine, classified: (file, line, function, header, class, reason)."""
    rows = []
    for name in FILES:
        for number, function, head, body, mark in loops(SOURCES / name):
            kind = classify(body, mark)
            rows.append((name, number, function, head, kind, mark[1] if mark and kind != "counted" else ""))
    for name, functions in MODEL_FUNCTIONS.items():
        for number, function, head, body, mark in loops(SOURCES / name):
            if function not in functions:
                continue
            kind = classify(body, mark)
            reason = mark[1] if mark and kind != "counted" else ""
            if kind == "fault" and functions[function]:
                kept = MARK.search("// " + functions[function])
                kind = classify(body, (kept.group(1), kept.group(2)))
                reason = kept.group(2)
            rows.append((name, number, function, head, kind, reason))
    return rows


def main():
    rows = inventory()
    totals = {}
    for row in rows:
        totals[row[4]] = totals.get(row[4], 0) + 1
    print(f"{len(rows)} loops: " + ", ".join(f"{n} {kind}" for kind, n in sorted(totals.items())))
    if "--reasons" in sys.argv:
        for name, number, function, head, kind, reason in rows:
            if reason:
                print(f"  {name}:{number} {function} [{kind}] {reason}")
    faults = [row for row in rows if row[4] == "fault"]
    for name, number, function, head, kind, reason in faults:
        print(f"FAULT {name}:{number} in {function}: {head}")
    return 1 if faults else 0


if __name__ == "__main__":
    sys.exit(main())
