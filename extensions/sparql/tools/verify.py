"""Checks that no triple of the source file is missing from the GreyCat graph.

Runs in the automation application. The checks:
1. the source is read again with Oxigraph (the reference reader): number of triples and, for a single file
   (SOURCE_KEY), number of distinct triples, counted by hash;
2. GreyCat gives the number of triples in the graph: as many as the distinct ones for a single file; for a folder
   (SOURCE_PREFIX), as many as the loader added according to its log, and the log must account for every triple
   of the manifest;
3. one triple in SAMPLE_EVERY is looked up in GreyCat by its subject (sparql_api::match);
4. if it links two resources, it must also be readable from its object (load_api::has_incoming), unless the object
   receives more than INCOMING_LINKS_MAX links: the check would read them all;
5. no incoming link is still waiting to be tidied, and every link is tidied;
6. the graph indexes are declared complete (by predicate, by value, by words). An index emptied and not reloaded
   (loader stopped after emptying it) is not "complete": the report names it, and the tool does not exit with 0.
   NO_WORD_INDEX=1 states that a graph deliberately has no word index: its absence is then not a gap;
7. when the graph keeps object sets (the distinct resource objects of each predicate), the sets of the predicates of
   the sample are compared with the triples (`by_objects`). A graph without them is not a gap: they are optional. An
   object of a set that receives more than INCOMING_LINKS_MAX links is not looked up among the triples: the report
   counts it (`objects_members_not_probed`).
The result goes to results/<TARGET_NAME>/verification_<TARGET_GRAPH>.json in the Cellar.

Every probe is a read: when it fails on a transient fault (outage, timeout, 5xx), it is replayed for
RETRY_PATIENCE_SECONDS seconds (common.patient). No probe error stops the tool without a report.

Exit code:
- 0: nothing is missing from what was probed, and every probe reached a conclusion;
- 4: something is missing (a triple, a link, a value absent from an index, an index not declared complete, a count
  mismatch);
- 5: nothing is missing, but a loader holds the graph closed to writes;
- 6: nothing is missing from what was probed, but some probes ended in error: the tool could not conclude.
"""

import hashlib
import http.client
import json
import os
import re
import sys
import time
import urllib.error

import common
import bulk_sort

SAMPLE_EVERY = common.number(os.environ, "SAMPLE_EVERY", 5000, 1, 1_000_000_000, whole=True)
MAX_INCOMING = common.number(os.environ, "INCOMING_LINKS_MAX", 100000, 1, 1_000_000_000, whole=True)


def canonical(term):
    """The canonical N-Triples form of an Oxigraph term, the one GreyCat stores: an xsd:string literal is written
    without its datatype."""
    text = str(term)
    suffix = "^^<http://www.w3.org/2001/XMLSchema#string>"
    if text.endswith(suffix) and text.startswith('"'):
        return text[: -len(suffix)]
    return text


def scan(triples, every=SAMPLE_EVERY, distinct=True):
    """Walks the canonical (s, p, o) triples. Returns (count, distinct, sample).
    Without `distinct`, the hashes are not kept and the distinct count is None: that is the case for a whole folder,
    too large to hold in memory."""
    seen, sample, n = set(), [], 0
    for t in triples:
        if distinct:
            seen.add(hashlib.blake2b("\x00".join(t).encode(), digest_size=12).digest())
        if n % every == 0:
            sample.append(t)
        n += 1
    return n, (len(seen) if distinct else None), sample


def asked(probe, *args):
    """Runs a probe, which is a read, and replays it on a transient fault. Verifying a large dataset makes more than a
    hundred thousand calls over several hours: without this, a momentary outage would stop it on a traceback, with no
    report. A GreyCat refusal (4xx) is not replayed."""
    return common.patient(lambda: probe(*args))


def missing(sample, graph, match):
    """The sample triples absent from GreyCat, looked up by their subject."""
    return [t for t in sample if not asked(match, graph, *t)["rows"]]


def incoming(sample, graph, has_incoming):
    """Checks the sample links from their object. Returns (probed, absent, not probed)."""
    probed, absent, skipped = 0, [], 0
    for t in sample:
        if t[2].startswith('"'):
            continue
        found = asked(has_incoming, graph, *t)
        if found is None:
            skipped += 1
        else:
            probed += 1
            if not found:
                absent.append(t)
    return probed, absent, skipped


ORPHAN_OBJECTS = 200  # how many sample objects are read again from their incoming side
ORPHAN_PAGE = 20      # how many incoming links of each are checked from their subject


def orphans(sample, graph, match, objects=ORPHAN_OBJECTS, page=ORPHAN_PAGE):
    """Incoming links without a triple. For the first linked objects of the sample, the first links read from the
    object (predicate and object given, subject free) are looked up from their subject. A link read from the object
    that its subject does not hold is a leftover. Adding a link to a very busy subject relies on the incoming side of
    the object: such a leftover would make an addition that is not stored answer "already tidied". Returns (links
    checked, orphans).
    Cost: at most `objects` reads from the object and `objects` times `page` reads from the subject."""
    checked, lost, seen = 0, [], set()
    for s, p, o in sample:
        if o.startswith('"') or (p, o) in seen:
            continue
        if len(seen) >= objects:
            break
        seen.add((p, o))
        for row in asked(match, graph, None, p, o, page)["rows"]:
            checked += 1
            if not asked(match, graph, row["s"], p, o, 1)["rows"]:
                lost.append((row["s"], p, o))
    return checked, lost


VALUES_MAX = 1000  # beyond this many subjects for one value, the value probe cannot conclude


def by_value(sample, graph, match):
    """Checks the value index: each sample triple whose object is a value is looked up by its predicate and value,
    without its subject. Returns (probed, absent, not probed).
    The counters and the subject probe do not see an incomplete value index: this probe does."""
    probed, absent, skipped = 0, [], 0
    for s, p, o in sample:
        if not o.startswith('"'):
            continue
        rows = asked(match, graph, None, p, o)["rows"]
        if any(row["s"] == s for row in rows):
            probed += 1
        elif len(rows) >= VALUES_MAX:
            skipped += 1
        else:
            probed += 1
            absent.append((s, p, o))
    return probed, absent, skipped


OBJECT_PREDICATES = 100  # how many predicates of the sample have their object set compared
OBJECT_MEMBERS = 200     # how many objects of each set are looked for among the triples


def by_objects(sample, graph, objects_of, match, crowded, predicates=OBJECT_PREDICATES, members=OBJECT_MEMBERS):
    """Checks the object sets (`Graph.objects`): what `SELECT DISTINCT ?o WHERE { ?s <p> ?o }` answers without reading
    the triples. For the first predicates of the sample, a set that says it is exact must name the object of every
    sample triple of its predicate, which must not be a literal, and each of its first objects must be the object of
    a triple (looked up by predicate and object). A predicate of the sample without a set is missing one. A set given
    up (beyond the ceiling, a literal object, stale after a removal) is not used by queries: nothing to compare, and
    its triples are neither probed nor counted as not probed.
    `crowded(graph, predicate, object)`: whether the object receives more than INCOMING_LINKS_MAX links. Its lookup by
    predicate and object would read them all, up to the first of the predicate: it is not looked up, and counted.
    Returns (probed, missing, not probed, objects not looked up): sample triples probed, what differs, sample triples
    beyond `predicates`, objects of the sets left out because they receive too many links.
    Cost: `predicates` calls to objects_of, and `members` lookups per exact set at most. Before each lookup, `crowded`
    asks has_incoming, which reads up to INCOMING_LINKS_MAX links of the object when it has no more than that."""
    by_predicate = {}
    for s, p, o in sample:
        by_predicate.setdefault(p, []).append((s, p, o))
    probed, absent, skipped, unread = 0, [], 0, 0
    for at, (p, triples) in enumerate(by_predicate.items()):
        if at >= predicates:
            skipped += len(triples)
            continue
        found = asked(objects_of, graph, p)
        state, held = found["state"], set(found["members"])
        if state == "absent":
            probed += len(triples)
            absent.extend((s, p, o, "no object set for a predicate of the graph") for s, p, o in triples)
            continue
        if state != "exact":
            continue
        probed += len(triples)
        absent.extend((s, p, o, "a literal object in a set said exact") for s, p, o in triples if o.startswith('"'))
        absent.extend((s, p, o, "an object missing from its set") for s, p, o in triples if not o.startswith('"') and o not in held)
        for o in sorted(held)[:members]:
            if asked(crowded, graph, p, o):
                unread += 1
            elif not asked(match, graph, None, p, o)["rows"]:
                absent.append((None, p, o, "an object of the set that no triple has"))
    return probed, absent, skipped, unread


ALL_STOP_WORDS = frozenset().union(*bulk_sort.STOP_WORDS.values())
LANG = re.compile(r"[a-z0-9]{1,8}")


def words_question(literal):
    """The question to ask the word index to find a value by its own words: (words, language), or None when no
    question can find it.
    GreyCat removes from a question the stop words of its language, and those of every language when it has none.
    - A value with a language is therefore looked up in its language: the stop words removed from the question are
      then those removed from the index. Otherwise "Il"@it, indexed under "il", would be looked up by a question
      without a language, from which GreyCat removes "il" (a French stop word): the value would wrongly be reported
      absent.
    - A value without a language is indexed under all its words, but a question without a language loses the stop
      words of every language: only the other words are asked for. If none is left, nothing can find it."""
    text, lang = bulk_sort.literal_text(literal.encode())
    if text is None:
        return None
    words = bulk_sort.split_words(text, lang)
    if lang and not LANG.fullmatch(lang):
        return None
    if not lang:
        words = [w for w in words if w not in ALL_STOP_WORDS]
    return (words[:6], lang) if words else None


class Probes(tuple):
    """The result of a probe run: (probed, absent, not probed), with the failed lookups in `errors`.
    `down`: GreyCat stopped answering, and the following lookups were not asked.
    `limits`: among those not probed, how many lookups the engine refused, per limit (`holds_words`)."""
    errors = ()
    down = False
    limits = {}


def by_words(sample, graph, holds):
    """Checks the word index: each text value of the sample is looked up by its own words, and its subject must be
    found. `holds(graph, subject, words, language)` returns true, false, or None when it cannot conclude (the lookup
    finds too many subjects). Returns (probed, absent, not probed). A value stored in the index that no question can
    find (only stop words, no language) counts as not probed, not as absent.
    A failed lookup is neither: it is kept in the result's `errors`, and the report is not complete."""
    probed, absent, skipped, errors, down = 0, [], 0, [], False
    for s, p, o in sample:
        if not o.startswith('"'):
            continue
        question = words_question(o)
        if question is None:
            if bulk_sort.words_of(o.encode()):
                skipped += 1
            continue
        if down:
            # GreyCat no longer answers and one lookup has already used up its patience: the next ones do not wait
            errors.append(f"{s} {o}: not asked, GreyCat had stopped answering")
            continue
        try:
            found = holds(graph, s, *question)
        except (OSError, http.client.HTTPException) as e:
            # a truncated answer (IncompleteRead) is not an OSError: it would stop the tool
            errors.append(f"{s} {o}: {type(e).__name__}: {e}")
            down = common.passing(e) or isinstance(e, Unanswered)
            continue
        if found is None:
            skipped += 1
        else:
            probed += 1
            if not found:
                absent.append((s, p, o))
    result = Probes((probed, absent, skipped))
    result.errors, result.down = errors, down
    return result


INDEXES = (("predicates_indexed", "predicate index"), ("values_indexed", "value index"), ("words_indexed", "word index"))


def unfinished(stats, no_words=False):
    """The indexes GreyCat does not declare complete, according to the graph counters. An index emptied to be
    reloaded, with the loader stopped before the end: the word lookup answers "nothing" without an error, the value
    lookup is refused. Without this list, the verification would report "complete", exit code 0.
    `no_words`: the graph deliberately has no word index (NO_WORD_INDEX=1)."""
    return [label for key, label in INDEXES if not stats[key] and not (no_words and key == "words_indexed")]


def report(source, graph, total, expected, stats, sample, absent, incoming_result, load_log=None, values=None, words=None,
           orphan=None, no_words=False, refused=(), failed=(), objects=None):
    """`expected`: the number of triples GreyCat must hold.
    `refused`: the probes GreyCat refused because an index is not complete.
    `failed`: the probes that ended in error, or were not run because GreyCat had stopped answering.
    `objects`: the probe of the object sets (`by_objects`), None when it did not run. A graph without object sets is
    complete: they are optional, and a query then reads the triples.
    The report separates what is missing (`missing`) from what could not be concluded (`inconclusive`): "complete"
    requires both lists to be empty."""
    probed, absent_in, skipped = incoming_result
    stored = stats["triples"]
    pending, tidied, links = stats["pending"], stats["tidied"], stats["links"]
    out = {
        "source": source, "graph": graph, "date": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "source_triples": total, "expected_triples": expected, "stored_triples": stored,
        "difference": expected - stored, "counters": stats,
        "sample_size": len(sample), "sample_missing": len(absent), "missing_examples": absent[:5],
        "incoming_probed": probed, "incoming_missing": len(absent_in), "incoming_not_probed": skipped,
        "incoming_missing_examples": absent_in[:5],
        "pending_links": pending, "tidied_links": tidied,
    }
    if load_log is not None:
        out["load_log"] = load_log
    for name, result in (("values", values), ("words", words), ("objects", objects)):
        if result is not None:
            out[f"{name}_probed"], out[f"{name}_missing"], out[f"{name}_not_probed"] = result[0], len(result[1]), result[2]
            out[f"{name}_missing_examples"] = result[1][:5]
    # what this report did not check: "complete" means no gap was found in what was probed, not that everything was
    # probed
    unchecked = []
    if not sample:
        unchecked.append("no source triple was probed")
    if skipped:
        unchecked.append(f"{skipped} incoming links not probed (objects with too many links)")
    for label, result in (("value index", values), ("word index", words)):
        if result is None:
            unchecked.append(f"{label} not probed")
        elif result[2]:
            limits = {name: count for name, count in (getattr(result, "limits", None) or {}).items() if count}
            detail = "" if not limits else " (" + ", ".join(f"{count} refused by {name}" for name, count in sorted(limits.items())) + ")"
            unchecked.append(f"{label}: {result[2]} values not probed{detail}")
    # A graph a loader killed outright left closed to writes only shows in refused writes. The report carries it,
    # and the verification does not exit with 0.
    out["held_by_loader"] = stats["closed"]
    # incoming links without a triple: `orphan` is (links checked, orphans), or None when not probed
    if orphan is None:
        unchecked.append("incoming links without a triple not looked for")
    else:
        out["incoming_checked_from_subject"], out["orphan_incoming"] = orphan[0], len(orphan[1])
        out["orphan_incoming_examples"] = orphan[1][:5]
    out["object_sets"] = stats["objects_indexed"]
    if stats["objects_indexed"] and objects is None:
        unchecked.append("object sets not probed")
    elif objects is not None:
        if objects[2]:
            unchecked.append(f"object sets: {objects[2]} sample triples not probed (beyond {OBJECT_PREDICATES} predicates)")
        out["objects_members_not_probed"] = objects[3]
        if objects[3]:
            unchecked.append(f"object sets: {objects[3]} objects of the sets not looked up (more than {MAX_INCOMING} incoming links)")
    out["unchecked"] = unchecked
    # a failed lookup is not "not probed": nothing says the value is there
    wrong = list(getattr(words, "errors", ()) or ())
    if words is not None:
        out["words_errors"], out["words_error_examples"] = len(wrong), wrong[:5]
        # A lookup the engine refuses for its size says nothing about the value: not probed, not in error, and counted
        # apart. The memory budget is hit before the subject ceiling: on a large dataset, hundreds of lookups of a
        # common word such as "fr" would count as errors, and the report would say "complete: false" when nothing is missing.
        limits = getattr(words, "limits", None) or {}
        out["words_refused_by_budget"], out["words_refused_by_ceiling"] = int(limits.get(BUDGET_NAME, 0)), int(limits.get(CEILING_NAME, 0))
    out["incomplete_indexes"] = unfinished(stats, no_words)
    out["refused_probes"] = list(refused)[:5]
    out["failed_probes"] = list(failed)[:5]
    # what is missing, and what could not be concluded: two lists, two exit codes
    lacks = []
    if expected != stored:
        lacks.append(f"{expected} triples expected, {stored} stored")
    if absent:
        lacks.append(f"{len(absent)} sample triples missing")
    if absent_in:
        lacks.append(f"{len(absent_in)} links missing from their object's side")
    if pending != 0:
        lacks.append(f"{pending} incoming links waiting to be tidied")
    if tidied != links:
        lacks.append(f"{tidied} of {links} links tidied")
    if out["incomplete_indexes"]:
        lacks.append("indexes not declared complete: " + ", ".join(out["incomplete_indexes"]))
    if refused:
        lacks.append(f"{len(refused)} probes refused by GreyCat on an incomplete index")
    for label, result in (("values missing from the value index", values), ("values missing from the word index", words)):
        if result and result[1]:
            lacks.append(f"{len(result[1])} {label}")
    if orphan and orphan[1]:
        lacks.append(f"{len(orphan[1])} incoming links without a triple")
    if objects and objects[1]:
        lacks.append(f"{len(objects[1])} differences between the object sets and the triples")
    if load_log is not None and not load_log["consistent"]:
        lacks.append("the load log does not account for every triple of the manifest")
    unsure = []
    if wrong:
        unsure.append(f"{len(wrong)} word lookups in error")
    if failed:
        unsure.append(f"{len(failed)} probes in error or not run")
    out["missing"], out["inconclusive"] = lacks, unsure
    out["complete"] = not lacks and not unsure
    return out


def verdict(out):
    """The exit code of a report: 4 when something is missing, 6 when nothing is missing but some probes could not
    conclude, 5 when everything is there but the graph is closed to writes, 0 otherwise."""
    if out["missing"]:
        return 4
    if out["inconclusive"]:
        return 6
    return 5 if out["held_by_loader"] else 0


def load_log_totals(rows, manifest_triples):
    """Totals of the log of loaded files, compared with the conversion manifest. The rows keep the log's own
    column names (`added`, `duplicates`, `errors`, `refusals`), as load_triples.py writes them."""
    added = sum(int(r["added"]) for r in rows)
    duplicates = sum(int(r["duplicates"]) for r in rows)
    errors = sum(int(r["errors"]) for r in rows)
    refused = sum(int(r["refusals"]) for r in rows)
    return {"files": len(rows), "added": added, "duplicates": duplicates, "errors": errors, "refused": refused,
            "manifest_triples": manifest_triples,
            "consistent": added + duplicates == manifest_triples and errors == 0 and refused == 0}


def sorted_totals(sorted_manifest, manifest_triples):
    """Totals of a bulk load, from the bulk sort manifest, compared with the conversion manifest.
    The sort removed the duplicates: it must have read every converted triple."""
    read, kept, duplicates = sorted_manifest["read"], sorted_manifest["triples"], sorted_manifest["duplicates"]
    return {"files": None, "added": kept, "duplicates": duplicates, "errors": 0, "refused": 0,
            "manifest_triples": manifest_triples,
            "consistent": read == manifest_triples and kept + duplicates == read}


def scoped(text, scope):
    """A blank node carries the mark of its source file, as the sort gives it."""
    return f"_:{scope}{text[2:]}" if scope and text.startswith("_:") else text


def source_triples(stream, scope=""):
    """The triples of a source file in canonical form. `scope`: the mark the sort adds to the blank node labels of
    this file; empty for a load without sorting."""
    from pyoxigraph import RdfFormat, parse
    for t in parse(input=stream, format=RdfFormat.N_TRIPLES):
        yield scoped(canonical(t.subject), scope), canonical(t.predicate), scoped(canonical(t.object), scope)


def scope_for(key):
    """The blank node mark of a file: the sort's mark if the graph was bulk loaded (SORTED_SET_PREFIX)."""
    if not os.environ.get("SORTED_SET_PREFIX"):
        return ""
    import bulk_sort
    return bulk_sort.scope_of(key)


def words_query(graph, subject, words, lang=""):
    """The query that asks whether this subject carries these words, in this language if one is given.
    The words come from the word splitter: they contain neither a quote nor a backslash (ASCII separators). A word
    that did would break the query: it is refused rather than written as it is."""
    name = graph if graph.startswith("<") else f"<urn:graph:{graph}>"
    if any('"' in w or "\\" in w or "\n" in w or "\r" in w for w in words) or (lang and not LANG.fullmatch(lang)):
        raise ValueError(f"unexpected words or language: {words!r} {lang!r}")
    tag = f"@{lang}" if lang else ""
    return f'ASK {{ GRAPH {name} {{ {subject} <urn:greycat:words> "{" ".join(words)}"{tag} }} }}'


class Unanswered(OSError):
    """GreyCat, or whatever stands in front of it, did not answer a probe (5xx) once its patience ran out."""


TOO_MANY = "TRIPLESTORE_WORD_SEARCH_SUBJECTS_MAX"
# The memory budget of a query, which the engine counts before searching: it is hit before the subject ceiling.
TOO_LARGE = "TRIPLESTORE_QUERY_MEMORY_MAX_MIB"
CEILING_NAME, BUDGET_NAME = "the subject ceiling", "the memory budget"


def holds_words(gc, graph, subject, words, lang="", limits=None):
    """True or false depending on whether the word lookup finds this subject for these words. None when the engine
    refuses the lookup for its size, which says nothing about the value: these words match too many subjects (the
    TRIPLESTORE_WORD_SEARCH_SUBJECTS_MAX ceiling), or their table exceeds the memory budget of a query (TRIPLESTORE_QUERY_MEMORY_MAX_MIB).
    `limits`, if given, counts these refusals per limit.
    Any other error is raised: an engine in error, an expired account or a server that does not answer are not
    "not probed". An answer that is not a boolean is an error too. A transient fault is replayed."""
    try:
        answer = common.patient(lambda: gc.call("sparql_api::query", [words_query(graph, subject, words, lang), True, None, None], 600))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace") if e.fp is not None else ""
        for mark, name in ((TOO_MANY, CEILING_NAME), (TOO_LARGE, BUDGET_NAME)):
            if mark in body:
                if limits is not None:
                    limits[name] = limits.get(name, 0) + 1
                return None
        raise (Unanswered if e.code >= 500 else OSError)(f"status {e.code}: {body[:300] or e.reason}") from e
    try:
        boolean = json.loads(answer)["boolean"] if isinstance(answer, str) else answer["boolean"]
    except (ValueError, KeyError, TypeError) as e:
        raise OSError(f"unexpected answer: {str(answer)[:200]}") from e
    if not isinstance(boolean, bool):
        raise OSError(f"unexpected answer: {str(answer)[:200]}")
    return boolean


def main():
    graph = os.environ["TARGET_GRAPH"]
    # the switches are read before anything else: an error on NO_WORD_INDEX must not wait for the source to be read
    # again, tens of minutes on a large dataset
    no_words = common.switch(os.environ, "NO_WORD_INDEX")
    key, prefix = os.environ.get("SOURCE_KEY"), os.environ.get("SOURCE_PREFIX")
    if not key and not prefix:
        # without a source, the tool would open the Cellar and GreyCat, then exit on a traceback
        raise SystemExit("SOURCE_KEY or SOURCE_PREFIX is required: the file, or the converted folder, the graph received")
    s3 = common.s3_client()
    gc = common.target()
    t0 = time.time()
    load_log = None
    if key:
        source = key
        with common.local_copy(s3, key) as local, common.open_local(local, key) as src:
            total, distinct, sample = scan(source_triples(src, scope_for(key)))
        expected = distinct
    else:
        import csv
        import io
        source = prefix
        manifest = json.loads(s3.get_object(Bucket=common.BUCKET, Key=prefix + "manifest.json")["Body"].read())
        if os.environ.get("SORTED_SET_PREFIX"):  # bulk load: the sort manifest stands in for the load log
            sort_key = os.environ["SORTED_SET_PREFIX"].rstrip("/") + "/manifest.json"
            sorted_manifest = json.loads(s3.get_object(Bucket=common.BUCKET, Key=sort_key)["Body"].read())
            load_log = sorted_totals(sorted_manifest, manifest["total"]["triples"])
        else:
            body = s3.get_object(Bucket=common.BUCKET,
                                 Key=f"{common.results_prefix()}/load_{common.file_name(graph)}_files.csv")
            rows = list(csv.DictReader(io.StringIO(body["Body"].read().decode())))
            load_log = load_log_totals(rows, manifest["total"]["triples"])
        total, sample = 0, []
        for name in sorted(manifest["files"]):
            with common.local_copy(s3, prefix + name) as local, common.open_local(local, name) as src:
                n, _, part = scan(source_triples(src, scope_for(prefix + name)), distinct=False)
            total += n
            sample += part
            print(f"{name}: {n} triples read again", flush=True)
        expected = load_log["added"]
    print(f"source: {total} triples, {expected} expected in GreyCat, read in {time.time() - t0:.0f} s", flush=True)
    # a read: replayed like the probes, so that a momentary outage does not throw away the source already read
    # Fail fast: a missing field does not pass for "index complete", "nothing pending" or "open".
    stats = common.fields(common.patient(lambda: gc.call("load_api::stats", [graph], timeout=600)), common.GRAPH_STATS,
                          "load_api::stats")
    print(f"GreyCat: {stats['triples']} triples, {stats['pending']} links pending", flush=True)
    incomplete, refused, failed, down = unfinished(stats, no_words), [], [], []

    def probe(what, run, empty):
        """One probe. On a graph with an incomplete index, GreyCat refuses some lookups ("is being loaded"): the tool
        does not stop on a traceback, with no report. The refused probe is noted, the report is written, and it says
        "incomplete".
        Any other error is noted likewise: the report is written, and it says the probe could not conclude. A GreyCat
        outage that lasted longer than the replay patience: the following probes are not run, each would wait just as
        long."""
        if down:
            failed.append(f"{what}: not run, GreyCat had stopped answering")
            return empty
        try:
            return run()
        except (OSError, http.client.HTTPException) as e:
            text = f"{type(e).__name__}: {e}"
            if isinstance(e, urllib.error.HTTPError):
                body = e.read().decode("utf-8", "replace") if e.fp is not None else ""
                text = f"status {e.code}: {body[:200] or e.reason}"
                if incomplete and e.code < 500:
                    refused.append(f"{what}: {text}")
                    return empty
            failed.append(f"{what}: {text}")
            if common.passing(e):
                down.append(what)
            return empty

    absent = probe("triples looked up by subject", lambda: missing(sample, graph, lambda g, s, p, o: gc.call("sparql_api::match", [g, s, p, o, 0, 1], 600)), [])
    checked = probe("incoming links", lambda: incoming(sample, graph,
                    lambda g, s, p, o: gc.call("load_api::has_incoming", [g, s, p, o, MAX_INCOMING], 600)), (0, [], 0))
    values = probe("value index", lambda: by_value(sample, graph, lambda g, s, p, o: gc.call("sparql_api::match", [g, s, p, o, 0, VALUES_MAX], 600)), None)
    words = None
    if stats["words_indexed"] and not down:
        limits = {}
        words = by_words(sample, graph, lambda g, s, w, lang: holds_words(gc, g, s, w, lang, limits))
        words.limits = limits
        if words.down:
            down.append("word index")
    elif stats["words_indexed"]:
        failed.append("word index: not probed, GreyCat had stopped answering")
    lost = probe("incoming links without a triple", lambda: orphans(sample, graph, lambda g, s, p, o, limit: gc.call("sparql_api::match", [g, s, p, o, 0, limit], 600)), None)
    objects = None
    if stats["objects_indexed"]:
        # has_incoming answers null when the object receives more than MAX_INCOMING links, whichever subject is asked
        objects = probe("object sets", lambda: by_objects(sample, graph, lambda g, p: gc.call("load_api::objects_of", [g, p], 600),
                                                          lambda g, s, p, o: gc.call("sparql_api::match", [g, s, p, o, 0, 1], 600),
                                                          lambda g, p, o: gc.call("load_api::has_incoming", [g, o, p, o, MAX_INCOMING], 600) is None),
                         None)
    else:
        print(f"object sets: graph {graph} keeps none (loaded without them, or stored by version 1.2.0 or earlier): SELECT "
              "DISTINCT ?o WHERE { ?s <p> ?o } reads every triple of the predicate. Not a gap", flush=True)
    out = report(source, graph, total, expected, stats, sample, absent, checked, load_log, values, words, lost, no_words, refused, failed,
                 objects)
    code = verdict(out)
    out["exit_code"] = code
    try:
        s3.put_object(Bucket=common.BUCKET, Key=f"{common.results_prefix()}/verification_{common.file_name(graph)}.json",
                      Body=json.dumps(out, ensure_ascii=False, indent=1).encode())
    except Exception as e:  # noqa: BLE001, the Cellar does not answer: the report is printed below, and this is said
        print(f"WARNING: the report could not be uploaded to the Cellar ({type(e).__name__}: {e}); it is printed below", flush=True)
    print(json.dumps(out, ensure_ascii=False), flush=True)
    if out["unchecked"]:
        print("not checked: " + "; ".join(out["unchecked"]), flush=True)
    if out["missing"]:
        print("MISSING: " + "; ".join(out["missing"]), flush=True)
    if out["inconclusive"]:
        print("INCONCLUSIVE: " + "; ".join(out["inconclusive"]) + ". Nothing shows that something is missing, nothing shows that "
              "everything is there: run the verification again. Examples: "
              + "; ".join((out.get("words_error_examples") or [])[:2] + out["failed_probes"][:2]), flush=True)
    if out["incomplete_indexes"]:
        print(f"WARNING: graph {graph} is not complete: " + ", ".join(out["incomplete_indexes"]) + " not declared complete "
              "(emptied and not reloaded, or never loaded). Run the loader again (bulk_load, with LOAD_WORDS=1 for the word index)"
              + ("; probes refused by GreyCat: " + "; ".join(out["refused_probes"]) if out["refused_probes"] else ""), flush=True)
    if out["held_by_loader"]:
        print(f"WARNING: graph {graph} is held closed to writes by a loader (sorted set {out['held_by_loader']}). "
              "If no loader is running, it was killed: run the loader again with the same settings (it takes the hold "
              "back and carries on), or reopen the graph by hand with RELEASE_HOLD=1 (bulk_load)", flush=True)
    print(f"verdict: code {code} (0: complete; 4: something is missing; 5: complete, graph held closed to writes; "
          "6: nothing is missing from what was probed, but some probes could not conclude)", flush=True)
    return code


if __name__ == "__main__":
    sys.exit(main())
